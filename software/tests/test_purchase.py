"""Purchase machine against the simulated carousel (real firmware logic) and simulated payments."""

import logging
import random
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import _paths  # noqa: F401

from vending import config as config_mod
from vending.core.journal import Journal
from vending.core.motion_service import MotionService
from vending.core.purchase import PurchaseMachine
from vending.hal.esp32 import Esp32Carousel
from vending.hal.interfaces import HalError
from vending.hal.sim import FakeMechanics, SimClock, SimTransport
from vending.payment import PaymentError
from vending.payment.sim import SimPayment

TODAY = date(2026, 12, 2)
CFG = config_mod.load()
N = CFG.sectors_per_level


def setUpModule():
    logging.disable(logging.WARNING)
    unittest.addModuleCleanup(logging.disable, logging.NOTSET)


# safety rule 3: the state that must be on disk before the action runs
JOURNAL_FIRST = {"create_order": "RESERVED", "goto": "APPROVED", "capture": "POSITIONED",
                 "unlock": "UNLOCKED", "refund": "REFUND"}


class PowerCut(BaseException):
    """Not an Exception: no error handling may swallow it."""


class Rig:
    """Machine that survives power cuts: mechanics, payment provider and database file stay."""

    def __init__(self, path, stock=None):
        self.path = path
        self.clock = SimClock()
        self.mech = FakeMechanics(CFG.steps_per_rev, N, CFG.levels, CFG.home_offset_steps, clock=self.clock)
        self.pay = SimPayment()
        self.alerts = []
        self.today = TODAY
        self.clock_ok = True
        self.egg_lock = None
        self.cut_in = None                       # power cut at the n-th I/O from now on
        self.journal = Journal(path)
        for pos, (product, laid_on) in (stock or {}).items():
            self.journal.fill(pos, product, laid_on)
        self.boot()

    def io(self):
        if self.cut_in is not None:
            self.cut_in -= 1
            if self.cut_in < 0:
                self.cut_in = None
                raise PowerCut

    def _cuttable(self, obj, name):
        inner = getattr(obj, name)

        def call(*a, **kw):
            if name in JOURNAL_FIRST:
                state = self.last_state()
                assert state == JOURNAL_FIRST[name], f"{name} ran in journal state {state}"
            self.io()                            # cut before the effect ...
            r = inner(*a, **kw)
            self.io()                            # ... or after it, before anyone learns about it
            return r
        setattr(obj, name, call)

    def boot(self, power_cut=True):
        """Restart. power_cut=False: only the Pi process died, the ESP32 kept running (lock may be open)."""
        self.journal.close()
        self.journal = Journal(self.path)
        if power_cut:
            self.mech.locks = [False] * CFG.levels           # fail-secure: no power = locked
            self.mech.true_pos = CFG.steps_per_rev - 100     # short homing run, simulated step by step
            self.transport = SimTransport(self.mech, clock=self.clock)
        while self.transport.read_line(0):                   # opening the port drops old input
            pass
        self.svc = MotionService(Esp32Carousel(self.transport), CFG)
        self.svc.connect()
        if all(self.mech.flaps):
            self.svc.ensure_homed()
        pay = _Proxy(self.pay)
        capture = pay.capture

        def checked_capture(order_id, request_id):
            m, p = self.transport.machine, self.m.p     # safety rule 1, seen from the hardware side
            assert m.homed and self.mech.index_active() and m.sector == p.position % N, "off position"
            return capture(order_id, request_id)
        pay.capture = checked_capture
        for name in ("create_order", "get_order", "capture", "refund"):
            self._cuttable(pay, name)
        for name in ("move", "create", "flap_opened"):
            self._cuttable(self.journal, name)
        for name in ("goto", "unlock"):
            self._cuttable(self.svc.d, name)
        self.m = PurchaseMachine(
            self.journal, self.svc, pay, {"egg": 400, "honey": 750}, clock_ok=lambda: self.clock_ok,
            egg_lock=lambda: self.egg_lock, alert=self.alerts.append, clock=self.clock,
            today=lambda: self.today)

    def run(self, seconds, until=None):
        for _ in range(int(seconds)):
            if until and until():
                return
            try:
                self.svc.d.keepalive()
            except HalError:
                pass
            self.m.tick()
            self.clock.advance(1)

    def until_state(self, state):
        self.run(200, lambda: self.m.p is not None and self.m.p.state == state)
        assert self.m.p is not None and self.m.p.state == state, f"never reached {state}"

    def buy(self, product, state):
        assert self.m.select(product) is None
        self.pay.approve(self.m.p.order_id)
        self.until_state(state)

    def rows(self, sql):
        return self.journal.db.execute(sql).fetchall()

    def last_state(self):
        return self.rows("SELECT state FROM purchases ORDER BY id DESC LIMIT 1")[0][0]


class _Proxy:
    """Payment methods that can be wrapped per boot without touching the provider behind them."""

    def __init__(self, pay):
        for name in ("create_order", "get_order", "capture", "refund"):
            setattr(self, name, getattr(pay, name))


class PurchaseTest(unittest.TestCase):
    def rig(self, stock=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        r = Rig(Path(tmp.name) / "j.sqlite", stock if stock is not None else {1: ("honey", None)})
        self.addCleanup(lambda: r.journal.close())
        return r

    def test_happy_path(self):
        r = self.rig()
        self.assertIsNone(r.m.select("honey"))
        self.assertTrue(r.m.approve_url)
        r.run(20)
        self.assertEqual(r.pay.captured, [])
        r.pay.approve(r.m.p.order_id)
        r.until_state("UNLOCKED")
        self.assertEqual(r.mech.locks, [i == 0 for i in range(CFG.levels)])
        r.mech.open_flap(0)
        r.run(5)
        r.mech.close_flap(0)
        r.run(5)
        self.assertEqual(r.last_state(), "DISPENSED")
        self.assertEqual((len(r.pay.captured), r.pay.refunded), (1, []))
        self.assertEqual(r.m.blocked("honey"), "empty")
        self.assertEqual(r.alerts, ["Ausverkauft: honey"])

    def test_flap_opened_and_closed_between_two_ticks(self):
        r = self.rig()
        r.buy("honey", "UNLOCKED")
        r.mech.open_flap(0)
        r.svc.d.keepalive()
        r.mech.close_flap(0)
        r.run(3)
        self.assertEqual(r.last_state(), "DISPENSED")

    def test_oldest_eggs_first_and_locked_from_day_28(self):
        old, older = TODAY - timedelta(days=27), TODAY - timedelta(days=28)
        r = self.rig({0: ("egg", TODAY), 1: ("egg", old), 2: ("egg", older)})
        self.assertIsNone(r.m.select("egg"))
        self.assertEqual(r.m.p.position, 1)
        r.today += timedelta(days=1)                    # midnight while the QR code is shown
        r.pay.approve(r.m.p.order_id)
        r.run(10)
        self.assertEqual(r.last_state(), "FAILED_NO_CHARGE")
        self.assertEqual(r.pay.captured, [])
        r.today += timedelta(days=27)
        self.assertEqual(r.m.blocked("egg"), "expired")

    def test_honey_takes_the_shortest_way(self):
        r = self.rig({2: ("honey", None), N - 1: ("honey", None)})
        r.m.select("honey")
        self.assertEqual(r.m.p.position, N - 1)         # one sector back from 0

    def test_sale_locks(self):
        r = self.rig({0: ("egg", TODAY), 1: ("honey", None)})
        r.egg_lock = "probe"
        self.assertEqual((r.m.select("egg"), r.m.blocked("honey")), ("climate", None))
        r.clock_ok = False
        self.assertEqual(r.m.select("honey"), "clock")
        r.clock_ok = True
        r.mech.supply = 12000
        self.assertEqual(r.m.select("honey"), "fault")
        r.mech.supply = 24000
        r.mech.door = False
        self.assertEqual(r.m.select("honey"), "fault")
        self.assertEqual(r.rows("SELECT * FROM purchases"), [])

    def test_cancel_switch_and_timeout_never_capture(self):
        r = self.rig({0: ("egg", TODAY), 1: ("honey", None)})
        r.m.select("honey")
        first = r.m.p.order_id
        self.assertIsNone(r.m.select("egg"))
        self.assertEqual(r.m.p.product, "egg")
        r.pay.approve(first)                            # late approval of the abandoned order
        r.run(10)
        r.m.cancel()
        self.assertIsNone(r.m.p)
        r.m.select("honey")
        r.run(299)
        self.assertIsNotNone(r.m.p)
        r.run(5)
        self.assertEqual([s for s, in r.rows("SELECT state FROM purchases")], ["CANCELLED"] * 3)
        self.assertEqual(r.pay.captured, [])

    def test_blocked_carousel_costs_nothing_and_locks_the_position(self):
        r = self.rig()
        r.mech.blocked = True
        r.m.select("honey")
        r.pay.approve(r.m.p.order_id)
        r.run(10)
        self.assertEqual((r.last_state(), r.pay.captured), ("FAILED_NO_CHARGE", []))
        self.assertEqual(r.journal.stock("honey"), [])
        self.assertEqual(len(r.alerts), 1)

    def test_declined_capture(self):
        r = self.rig()
        r.pay.decline = True
        r.m.select("honey")
        r.pay.approve(r.m.p.order_id)
        r.run(10)
        self.assertEqual((r.last_state(), r.pay.captured), ("FAILED_NO_CHARGE", []))

    def test_lost_capture_reply_is_repeated_without_paying_twice(self):
        r = self.rig()
        r.buy("honey", "POSITIONED")
        r.pay.lose_reply = True
        r.until_state("UNLOCKED")
        self.assertEqual(len(r.pay.captured), 1)

    def test_network_down_after_lost_capture_reply_refunds(self):
        r = self.rig()
        r.buy("honey", "POSITIONED")
        r.pay.lose_reply = True
        r.m.tick()
        r.pay.offline = True
        r.run(200)
        self.assertEqual(r.mech.locks, [False] * CFG.levels)
        self.assertEqual(r.m.select("honey"), "busy")
        r.pay.offline = False
        r.run(100)
        self.assertEqual((r.last_state(), len(r.pay.captured), len(r.pay.refunded)), ("REFUNDED", 1, 1))

    def test_position_lost_before_capture(self):
        r = self.rig()
        r.buy("honey", "POSITIONED")
        r.svc.d.disable()
        r.run(5)
        self.assertEqual((r.last_state(), r.pay.captured), ("FAILED_NO_CHARGE", []))

    def test_flap_never_opened_refunds_and_keeps_the_item(self):
        r = self.rig()
        r.buy("honey", "UNLOCKED")
        r.run(100)
        self.assertEqual((r.last_state(), len(r.pay.refunded)), ("REFUNDED", 1))
        self.assertEqual(r.mech.locks, [False] * CFG.levels)
        self.assertIsNone(r.m.blocked("honey"))

    def test_unlock_refused_refunds_and_locks_the_level(self):
        r = self.rig({1: ("honey", None), 2: ("honey", None), N: ("honey", None)})
        r.buy("honey", "POSITIONED")
        level = r.m.p.position // N

        def refuse(*_):
            raise HalError("NOT_READY", "test")
        r.svc.d.unlock = refuse
        r.run(10)
        self.assertEqual(r.last_state(), "REFUNDED")
        self.assertTrue(all(i.position // N != level for i in r.journal.stock("honey")))

    def test_unlock_reply_lost_is_decided_by_status(self):
        for arrives, result in ((True, "DISPENSED"), (False, "REFUNDED")):
            with self.subTest(arrives=arrives):
                r = self.rig()
                r.buy("honey", "POSITIONED")
                unlock, calls = r.svc.d.unlock, []

                def lost(*a, unlock=unlock, calls=calls, arrives=arrives):
                    calls.append(a)
                    if arrives:
                        unlock(*a)
                    raise HalError("TIMEOUT", "test")
                r.svc.d.unlock = lost
                r.until_state("UNLOCKED")
                if r.mech.open_flap(0):
                    r.run(2)
                    r.mech.close_flap(0)
                r.run(10)
                self.assertEqual((r.last_state(), len(calls)), (result, 1))

    def test_usb_cable_pulled_while_unlocked(self):
        r = self.rig()
        r.buy("honey", "UNLOCKED")

        def gone(*_):
            raise OSError("device disconnected")
        r.transport.write_line = r.transport.read_line = gone
        r.run(200)
        self.assertEqual((r.last_state(), len(r.pay.refunded)), ("REFUNDED", 1))
        self.assertEqual(r.m.blocked("honey"), "fault")

    def test_flap_left_open(self):
        r = self.rig({1: ("honey", None), 2: ("honey", None)})
        r.buy("honey", "UNLOCKED")
        r.mech.open_flap(r.m.p.position // N)
        r.run(200)
        self.assertEqual((r.last_state(), r.pay.refunded), ("DISPENSED", []))
        self.assertEqual(r.m.blocked("honey"), "fault")
        self.assertEqual(len(r.alerts), 1)

    def test_recovery_per_state(self):
        for state, opened, want in (
                ("ORDER_CREATED", False, "CANCELLED"), ("APPROVED", False, "CANCELLED"),
                ("POSITIONED", False, "FAILED_NO_CHARGE"), ("UNLOCKED", False, "REFUNDED"),
                ("UNLOCKED", True, "DISPENSED")):
            with self.subTest(state=state, opened=opened):
                r = self.rig()
                if state == "ORDER_CREATED":
                    r.m.select("honey")
                else:
                    r.buy("honey", state)
                if opened:
                    r.mech.open_flap(0)
                    r.run(2)
                    r.mech.close_flap(0)
                captured = len(r.pay.captured)
                r.boot()
                r.run(100)
                self.assertEqual(r.last_state(), want)
                self.assertEqual(len(r.pay.captured), captured)     # recovery never captures
                self.assertEqual(r.mech.locks, [False] * CFG.levels)

    def test_process_crash_closes_the_lock(self):
        r = self.rig()
        r.buy("honey", "UNLOCKED")
        r.boot(power_cut=False)
        self.assertTrue(r.mech.locks[0])
        r.run(3)
        self.assertEqual((r.last_state(), r.mech.locks[0]), ("REFUNDED", False))
        self.assertEqual(r.m.blocked("honey"), "empty")         # position locked until the operator checked

    def test_refund_survives_outage_and_restart(self):
        r = self.rig()
        r.buy("honey", "UNLOCKED")
        r.pay.offline = True
        r.run(100)
        self.assertEqual(r.last_state(), "REFUND")
        r.boot()
        r.run(100)
        r.pay.offline = False
        r.pay.lose_reply = True
        r.run(100)
        self.assertEqual((r.last_state(), len(r.pay.refunded)), ("REFUNDED", 1))

    def test_random_power_cuts_and_network_outages(self):
        seen, cuts = set(), 0
        for seed in range(150):
            rng = random.Random(seed)
            r = self.rig({0: ("egg", TODAY), 1: ("honey", None), N + 2: ("honey", None)})
            r.cut_in = rng.randrange(30)
            taken = set()                                # positions whose flap a customer opened
            with self.subTest(seed=seed):
                for step in range(240):
                    if step > 150:                       # let everything settle
                        r.cut_in, r.pay.offline = None, False
                    elif rng.random() < 0.05:
                        r.pay.offline = not r.pay.offline
                    elif rng.random() < 0.05:
                        r.pay.lose_reply = True
                    try:
                        if step < 150 and r.m.p is None and rng.random() < 0.3:
                            r.m.select(rng.choice(("egg", "honey")))
                        if r.m.p and r.m.p.order_id and rng.random() < 0.3:
                            r.pay.approve(r.m.p.order_id)
                        if rng.random() < 0.02:
                            r.m.cancel()
                        for level in range(CFG.levels):
                            if not r.mech.flaps[level]:
                                r.mech.close_flap(level)
                            elif r.mech.locks[level] and rng.random() < 0.2:
                                taken.add(level * N + r.transport.machine.sector)
                                r.mech.open_flap(level)
                        r.run(1 if rng.random() < 0.8 else 15)
                    except PowerCut:
                        cuts += 1
                        crash = rng.random() < 0.5
                        if crash:
                            r.clock.advance(rng.choice((2, 15)))         # 15 s: heartbeat lost
                            r.transport.machine.tick()
                        r.boot(power_cut=not crash)
                        if rng.random() < 0.5:
                            r.cut_in = rng.randrange(30)
                r.run(200)
                self.assertIsNone(r.m.p)
                self.assertEqual(len(r.pay.captured), len(set(r.pay.captured)))
                paid = {c: pos for c, pos in r.rows(
                    "SELECT capture_id, position FROM purchases WHERE capture_id IS NOT NULL")}
                self.assertEqual(set(paid), set(r.pay.captured))             # no money without a record
                for cid, pos in paid.items():
                    self.assertTrue(cid in r.pay.refunded or pos in taken, "paid, nothing received")
                self.assertLessEqual(taken, set(paid.values()))              # nothing given away unpaid
                left = {i.position for prod in ("egg", "honey") for i in r.journal.stock(prod)}
                self.assertFalse(left & taken, "sold item still offered")
                seen |= {s for s, in r.rows("SELECT state FROM purchases")}
        self.assertGreater(cuts, 75)
        self.assertLessEqual({"CANCELLED", "DISPENSED", "REFUNDED"}, seen)


class SimPaymentTest(unittest.TestCase):
    def test_offline(self):
        pay = SimPayment()
        pay.offline = True
        with self.assertRaises(PaymentError):
            pay.create_order(1, "honey", "x")


if __name__ == "__main__":
    unittest.main()
