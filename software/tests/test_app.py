"""Main loop: buttons, LEDs, display content and carousel supervision against the simulated machine."""

import http.server
import json
import logging
import os
import tempfile
import threading
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

import _paths  # noqa: F401
from test_purchase import CFG, TODAY, N, Rig

from vending.core import app as app_mod
from vending.core import notify
from vending.core.app import App
from vending.hal.esp32 import SerialTransport
from vending.hal.interfaces import HalError
from vending.hal.sim import SimPanel

GREEN, RED, OFF = (True, False), (False, True), (False, False)


def setUpModule():
    logging.disable(logging.WARNING)
    unittest.addModuleCleanup(logging.disable, logging.NOTSET)


class AppRig(Rig):
    def boot(self, power_cut=True):
        super().boot(power_cut)
        self.start()

    def start(self, show=True):
        self.panel, self.views = SimPanel(), []
        self.app = App(self.m, self.svc, self.panel, self.views.append if show else None, self.alerts.append,
                       test_approve=self.pay.approve, clock=self.clock)

    def steps(self, seconds=2.0, *press):
        self.panel.queue += press
        for _ in range(int(seconds * 4)):
            try:
                self.svc.d.keepalive()
            except HalError:
                pass
            self.app.step()
            self.clock.advance(0.25)

    @property
    def text(self):
        v = self.views[-1]
        return " | ".join((v.title, *v.lines, v.note))


class AppTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.r = AppRig(Path(tmp.name) / "j.sqlite", {0: ("egg", TODAY), N: ("honey", None)})
        self.addCleanup(lambda: self.r.journal.close())
        self.r.steps()

    def leds(self):
        return self.r.panel.leds["egg"], self.r.panel.leds["honey"]

    def test_idle_shows_prices_and_green(self):
        self.assertEqual(self.leds(), (GREEN, GREEN))
        self.assertIn("4,00 €", self.r.text)
        self.assertIn("7,50 €  (500 g, 15,00 €/kg)", self.r.text)
        self.assertIn("TESTBETRIEB", self.r.views[-1].banner)

    def test_every_lock_turns_the_led_red_and_a_press_gives_the_reason(self):
        r = self.r
        cases = {
            "climate": (lambda: setattr(r, "egg_lock", "cold"), (RED, GREEN)),
            "expired": (lambda: setattr(r, "today", TODAY + timedelta(days=28)), (RED, GREEN)),
            "clock": (lambda: setattr(r, "clock_ok", False), (RED, RED)),
            "empty": (lambda: r.journal.empty(0), (RED, GREEN)),
            "fault": (lambda: setattr(r.mech, "supply", 0), (RED, RED)),
        }
        for reason, (lock, leds) in cases.items():
            with self.subTest(reason):
                lock()
                r.steps(2, "egg")
                self.assertEqual(self.leds(), leds)
                self.assertIn(app_mod.REASONS[reason], r.views[-1].note)
                self.assertIsNone(r.m.p)
                r.egg_lock, r.today, r.clock_ok, r.mech.supply = None, TODAY, True, 24000
                r.journal.fill(0, "egg", TODAY)
                r.steps(10)
                self.assertEqual(self.leds(), (GREEN, GREEN))

    def test_sale_state_is_journaled_once_per_change(self):
        r = self.r
        r.steps(5)
        r.mech.supply = 0
        for mv in range(5):                                             # changing values are no new state
            r.mech.supply = mv
            r.steps(2)
        r.mech.supply = 24000
        r.steps(5, "egg")                                               # an open purchase is not logged
        self.assertEqual([d for _, d in reversed(r.journal.events("SALE", 10))][-3:],
                         ["egg: ok, honey: ok", "egg: fault, honey: fault (nicht bereit)",
                          "egg: ok, honey: ok"])

    def test_operator_block_stops_an_open_purchase_before_the_capture(self):
        r = self.r
        r.steps(1, "egg")
        r.journal.block(0, "operator")
        r.steps(5, "egg")                                               # paid
        self.assertIsNone(r.m.p)
        self.assertEqual(r.journal.purchases(1)[0][4:6], ("FAILED_NO_CHARGE", None))

    def test_whole_purchase_with_simulated_payment(self):
        r = self.r
        r.steps(1, "egg")
        self.assertTrue(r.views[-1].qr)
        self.assertIn("Noch 4:5", r.text)
        seen = set()
        for _ in range(8):
            r.steps(0.25)
            seen.add(self.leds())
        self.assertEqual(seen, {(GREEN, GREEN), (OFF, GREEN)})          # blinks, the other one can be chosen
        r.steps(5, "egg")                                               # second press = paid
        self.assertEqual(r.m.p.state, "UNLOCKED")
        self.assertIn("Klappe 1 öffnen", r.text)
        self.assertEqual(self.leds()[1], RED)
        r.mech.open_flap(0)
        r.steps(1)
        self.assertIn("Bitte entnehmen", r.text)
        r.mech.close_flap(0)
        r.steps(1)
        self.assertIn("Vielen Dank", r.text)
        self.assertEqual(self.leds(), (RED, GREEN))
        self.assertIn("Zahlung freigegeben", {v.title for v in r.views})

    def test_switch_and_cancel_never_charge(self):
        self.r.steps(1, "egg")
        self.r.steps(1, "honey")
        self.assertEqual(self.r.m.p.product, "honey")
        self.r.steps(1, "cancel")
        self.assertIsNone(self.r.m.p)
        self.assertIn("nichts abgebucht", self.r.text)
        self.assertEqual(self.r.pay.captured, [])

    def test_no_display_no_sale_but_refund_continues(self):
        r = self.r
        r.buy("egg", "UNLOCKED")
        r.start(show=False)
        r.steps(CFG.unlock_max_s + 5)
        self.assertEqual(r.last_state(), "REFUNDED")
        r.steps(2, "honey")
        self.assertIsNone(r.m.p)
        self.assertEqual(self.leds(), (RED, RED))

    def test_main_door_stops_the_purchase_and_homes_again(self):
        r = self.r
        r.steps(1, "egg")
        r.mech.door = False
        r.steps(2)
        self.assertIsNone(r.m.p)
        self.assertEqual(self.leds(), (RED, RED))
        r.mech.true_pos = (r.mech.true_pos - CFG.steps_per_rev // N) % CFG.steps_per_rev     # by hand
        r.mech.door = True
        r.steps(3)
        self.assertEqual(self.leds(), (GREEN, GREEN))
        self.assertTrue(r.mech.index_active())
        self.assertEqual(r.transport.machine.pos, r.mech.true_pos)

    def test_mechanical_fault_waits_for_the_operator(self):
        r = self.r
        r.mech.door = False
        r.steps(2)
        r.mech.door, r.mech.blocked = True, True
        r.steps(3)
        moves = r.mech.moves
        self.assertEqual(len([a for a in r.alerts if "Referenzfahrt" in a]), 1)
        r.mech.blocked = False
        r.steps(app_mod.DOWN_ALERT_S + 60)
        self.assertEqual(r.mech.moves, moves)                           # no automatic retry
        self.assertEqual(len([a for a in r.alerts if "verkauft seit" in a]), 1)
        r.start()                                                       # a restart does not clear it either
        r.steps(3)
        self.assertEqual(r.mech.moves, moves)
        r.mech.door = False
        r.steps(2)
        r.mech.door = True
        r.steps(3)
        self.assertEqual(self.leds(), (GREEN, GREEN))

    def test_esp32_reset_is_configured_and_homed_again(self):
        r = self.r
        m = r.transport.machine
        m.configured = m.homed = False
        r.steps(1)
        self.assertEqual(self.leds(), (RED, RED))
        r.steps(4)
        self.assertEqual(self.leds(), (GREEN, GREEN))

    def test_presses_during_homing_are_dropped(self):
        r = self.r
        home = r.svc.d.home
        r.svc.d.home = lambda: (r.panel.queue.append("egg"), r.clock.advance(30), home())[-1]
        r.app._home_due = True
        r.steps(3)
        self.assertIsNone(r.m.p)
        self.assertEqual(self.leds(), (GREEN, GREEN))

    def test_forced_flap_is_reported_while_waiting_for_payment(self):
        self.r.steps(1, "egg")
        self.r.mech.force_flap(1)
        self.r.steps(1)
        self.assertTrue(any("FLAP_FORCED 1" in a for a in self.r.alerts))


class NotifyTest(unittest.TestCase):
    def test_telegram_repeats_until_delivered_and_skips_refused(self):
        got, codes, done = [], [500, 200, 400, 200], threading.Event()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                got.append((self.path, body["chat_id"], body["text"]))
                self.send_response(codes[len(got) - 1])
                self.end_headers()
                if len(got) == len(codes):
                    done.set()

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        with mock.patch.object(notify, "RETRY_S", 0):
            t = notify.Telegram("T", "42", f"http://127.0.0.1:{srv.server_port}")
            for msg in ("eins", "zwei", "drei"):
                t(msg)
            self.assertTrue(done.wait(10))
        self.assertEqual([g[2] for g in got], ["eins", "eins", "zwei", "drei"])
        self.assertEqual(got[0][:2], ("/botT/sendMessage", "42"))

    def test_read_env(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "secrets.env"
            self.assertEqual(notify.read_env(f), {})
            f.write_text("# x=1\n\nA=b=c\nB = \"q\" \n")
            self.assertEqual(notify.read_env(f), {"A": "b=c", "B": "q"})


class SerialReconnectTest(unittest.TestCase):
    def test_missing_port_is_opened_once_it_appears(self):
        with tempfile.TemporaryDirectory() as d, mock.patch("vending.hal.esp32.time.sleep"):
            link = Path(d) / "esp32"
            t = SerialTransport(str(link))
            with self.assertRaises(OSError):
                t.write_line("PING")
            master, slave = os.openpty()
            link.symlink_to(os.ttyname(slave))
            t.write_line("PING")
            self.assertEqual(os.read(master, 10), b"PING\n")
            other = SerialTransport(str(link))
            with self.assertRaises(OSError):            # one process only
                other.write_line("PING")
            t.close()
            other.write_line("PING")
            other.close()
            os.close(master)
            os.close(slave)


if __name__ == "__main__":
    unittest.main()
