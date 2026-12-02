"""Main program: buttons, LEDs, display, purchase machine and carousel supervision in one loop.

    python -m vending.core.app --sim        # everything simulated, keys on the terminal
    python -m vending.core.app              # real ESP32, buttons and display

Payments are SIMULATED in both modes: pressing the product button again counts as "paid".
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import select
import signal
import sys
import time
from collections.abc import Callable
from datetime import date
from pathlib import Path

from vending import config as config_mod
from vending.climate import Climate
from vending.core.journal import PRODUCTS, Journal
from vending.core.motion_service import MotionService
from vending.core.notify import Telegram, read_env, sd_notify
from vending.core.purchase import PurchaseMachine
from vending.hal.esp32 import Esp32Carousel, SerialTransport
from vending.hal.interfaces import HalError, Panel
from vending.payment.sim import SimPayment
from vending.ui import View, euro

log = logging.getLogger(__name__)

LOOP_S = 0.2
CHECK_S = 1                 # carousel supervision and LED colours
NOTE_S = 8
DOWN_ALERT_S = 600          # longer than filling takes, the open door counts as well
MECHANICAL = ("HOME_FAIL", "STALL", "INDEX")    # someone has to look at the carousel first

NAMES = {"egg": "Wachteleier", "honey": "Honig"}
KEYS = {"egg": "A", "honey": "B"}
REASONS = {
    "clock": "Startet noch, bitte später versuchen",
    "fault": "Zurzeit außer Betrieb",
    "climate": "Zurzeit nicht im Verkauf",
    "expired": "Ausverkauft",
    "empty": "Ausverkauft",
    "busy": "Bitte warten",
    "payment": "Bezahlung zurzeit nicht möglich",
}
RESULTS = {
    "CANCELLED": "Kauf beendet, es wurde nichts abgebucht",
    "FAILED_NO_CHARGE": "Kauf nicht möglich, es wurde nichts abgebucht",
    "DISPENSED": "Vielen Dank!",
    "REFUNDED": "Der Betrag wurde erstattet",
    "REFUND_FAILED": "Erstattung folgt, der Betreiber ist informiert",
}


class App:
    """Call step() several times per second. `show` is None if the display does not work: no sales then,
    but an open purchase is still cleared up."""

    def __init__(self, machine: PurchaseMachine, motion: MotionService, panel: Panel,
                 show: Callable[[View], None] | None, alert: Callable[[str], None], *,
                 test_approve: Callable[[str], None] | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self.m, self.motion, self.panel, self._show, self._send = machine, motion, panel, show, alert
        self.test_approve, self.clock = test_approve, clock
        self.reasons: dict[str, str | None] = dict.fromkeys(PRODUCTS, "fault")
        self._connect_due = self._home_due = True   # nobody knows what happened while we were not running
        self.door_open = False                      # last known
        self._inspected = False                     # main door was open since the last mechanical fault
        self._next_check = clock()
        self._down_since: float | None = None
        self._down_sent = False
        self._sale_state = ""                       # last one in the journal, for `service_cli overview`
        self._note, self._note_until = "", 0.0

    def step(self) -> None:
        t0, p = self.clock(), self.m.p
        self.m.tick()                               # first: refunds must not wait for the hardware
        if p and self.m.p is None:
            self._say(RESULTS[p.state])
        if self.clock() >= self._next_check:
            self._supervise()
            self._next_check = self.clock() + CHECK_S
        presses = self.panel.presses()
        if self.clock() - t0 < 1:                   # presses during a long move were not meant for now
            for name in presses:
                self._press(name)
        self._output()

    # -- customer --
    def _say(self, text: str) -> None:
        self._note, self._note_until = text, self.clock() + NOTE_S

    def _press(self, name: str) -> None:
        p = self.m.p
        if name == "cancel":
            self.m.cancel()
            if p and self.m.p is None:
                self._say(RESULTS["CANCELLED"])
        elif self.test_approve and p and p.state == "ORDER_CREATED" and p.product == name:
            self.test_approve(p.order_id)
        else:
            reason = "fault" if self._home_due or self._show is None else self.m.select(name)
            if reason:
                self._say(REASONS[reason])
            else:
                self._note = ""

    # -- carousel --
    def _alert(self, msg: str) -> None:
        self.m.j.event("ALERT", msg)
        self._send(msg)

    def _supervise(self) -> None:
        """Keep the carousel configured and homed, find out what can be sold."""
        try:
            problem = self._carousel()
            short = (problem or "").partition(":")[0]   # without measured values: they change all the time
        except HalError as e:
            problem, short = str(e), e.code
        if problem is None:
            self._down_since, self._down_sent = None, False
        elif self._down_since is None:
            self._down_since = self.clock()
        elif not self._down_sent and self.clock() - self._down_since >= DOWN_ALERT_S:
            self._down_sent = True
            self._alert(f"Automat verkauft seit {DOWN_ALERT_S // 60} min nicht: {problem}")
        if self.m.p is None or self.m.p.state == "ORDER_CREATED":
            down = self._home_due or self._show is None
            self.reasons = {x: "fault" if down else self.m.blocked(x) for x in PRODUCTS}
        if self.m.p is None:
            state = ", ".join(f"{x}: {r or 'ok'}" for x, r in self.reasons.items())
            why = short or ("no display" if self._show is None else "")
            state += f" ({why})" if why else ""
            if state != self._sale_state:
                self._sale_state = state
                self.m.j.event("SALE", state)

    def _carousel(self) -> str | None:
        """None = ready, else what is wrong. Homes when needed and allowed."""
        if self._connect_due:
            self.motion.connect()
            self._connect_due = False
        st = self.motion.status()
        if not st.configured:                       # ESP32 was reset
            self._connect_due = True
            return "ESP32 neu gestartet"
        self.door_open = not st.door_closed
        if self.door_open:                          # the operator may turn the carousel by hand
            self._home_due = self._inspected = True
            self._press("cancel")
            return "Haupttür offen"
        if st.homed and not self._home_due:
            return None if self.motion.ready() else f"nicht bereit: {st}"
        if st.fault in MECHANICAL and not self._inspected:
            return f"{st.fault}. Karussell prüfen, dann Haupttür öffnen und schließen."
        if self.m.p:
            return "Kauf offen, Referenzfahrt wartet"
        if not all(st.flaps_closed):
            return "Klappe offen"
        if not self.motion.cfg.supply_min_mv <= st.supply_mv <= self.motion.cfg.supply_max_mv:
            return f"24-V-Versorgung: {st.supply_mv} mV"
        self._inspected = False
        self._home_due = True
        self.reasons = dict.fromkeys(PRODUCTS, "fault")
        self._output()                              # homing blocks for up to a minute
        try:
            self.motion.d.home()
        except HalError as e:
            if e.code in MECHANICAL:
                self._alert(f"Referenzfahrt gescheitert ({e}). Karussell prüfen, "
                            "dann Haupttür öffnen und schließen.")
            raise
        self._home_due = False
        return None

    # -- output --
    def _output(self) -> None:
        p = self.m.p
        for product in PRODUCTS:
            if p and not self.m.resolving and p.state != "REFUND" and p.product == product:
                # the loop stands still while the carousel turns (APPROVED): stay on, off = out of service
                self.panel.led(product, p.state == "APPROVED" or int(self.clock() * 2) % 2 == 0, False)
            else:
                free = (p is None or p.state == "ORDER_CREATED") and self.reasons[product] is None
                self.panel.led(product, free, not free)
        if self._show:
            self._show(self.view())

    def _price(self, product: str) -> str:
        cents = self.m.prices[product]
        if product != "honey":
            return euro(cents)
        grams = self.motion.cfg.honey_g             # price per kg: PAngV § 4, docs/legal.md
        return f"{euro(cents)}  ({grams} g, {euro((cents * 1000 + grams // 2) // grams)}/kg)"

    def view(self) -> View:
        p, left = self.m.p, self.m.seconds_left()
        note = self._note if self.clock() < self._note_until else ""
        title, lines, qr = "Wachteleier & Honig", (), ""
        if p is None and self._home_due:
            title, lines = "Außer Betrieb", ("Der Automat startet oder wird gewartet.",)
        elif p is None:
            lines = tuple(f"{KEYS[x]}   {NAMES[x]}   " + (REASONS[r] if r else self._price(x))
                          for x, r in self.reasons.items())
            if None in self.reasons.values():
                lines += ("Bitte Taste drücken",)
        elif p.state == "REFUND":
            title, lines = "Der Betrag wird erstattet", ("Bitte warten",)
        elif self.m.resolving:
            title, lines = "Letzter Kauf wird geklärt", ("Bitte warten",)
        elif p.state == "ORDER_CREATED":
            title, qr = NAMES[p.product], self.m.approve_url
            lines = (self._price(p.product), "QR-Code scannen und", "mit PayPal bezahlen",
                     f"Noch {left // 60}:{left % 60:02d} min")
            if self.test_approve:
                lines += (f"Test: {KEYS[p.product]} drücken = bezahlt",)
        elif p.state == "UNLOCKED":
            flap = self.motion.cfg.position_to_level_sector(p.position)[0] + 1
            title = f"Klappe {flap} öffnen"
            lines = (f"Noch {left} s",)
            if p.flap_opened:
                title, lines = "Bitte entnehmen", (f"Danach Klappe {flap} schließen",)
        else:
            title, lines = "Zahlung freigegeben", ("Das Fach wird bereitgestellt, bitte warten",)
        banner = "TESTBETRIEB: keine echte Zahlung" if self.test_approve else ""
        return View(title, lines, qr, note, banner)


class Terminal:
    """--sim: keys instead of buttons, text instead of a display."""

    HELP = "a = Eier, b = Honig, c = Abbruch, k = Klappe auf/zu, d = Haupttür auf/zu, q = Ende (je + Enter)"

    def __init__(self, panel, mech):
        self.panel, self.mech, self._last = panel, mech, None
        print(self.HELP)

    def show(self, v: View) -> None:
        key = re.sub(r"Noch [\d:]+", "", repr(v))   # not for every second of a countdown
        if key != self._last:
            self._last = key
            leds = "  ".join(f"{KEYS[x]}:{'grün' if g else 'rot' if r else 'aus'}"
                             for x, (g, r) in self.panel.leds.items())
            print(f"\n[{leds}]  {v.banner}", v.title, *(f"  {s}" for s in (*v.lines, v.qr, v.note) if s),
                  sep="\n", flush=True)

    def read(self) -> bool:
        """False = quit."""
        if not select.select([0], [], [], 0)[0]:
            return True
        data = os.read(0, 1024).decode(errors="replace")
        for c in data.lower():
            if c in "abc":
                self.panel.queue.append({"a": "egg", "b": "honey", "c": "cancel"}[c])
            elif c == "k":
                for i, closed in enumerate(self.mech.flaps):
                    if closed:
                        self.mech.open_flap(i)
                    else:
                        self.mech.close_flap(i)
            elif c == "d":
                self.mech.door = not self.mech.door
        return bool(data) and "q" not in data


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Vending machine main program (payments simulated)")
    ap.add_argument("--sim", action="store_true", help="simulate all hardware, store nothing")
    ap.add_argument("--port", default="/dev/esp32")
    ap.add_argument("--params", default=str(config_mod.DEFAULT_PARAMS))
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING if args.sim else logging.INFO)
    cfg = config_mod.load(args.params)

    secrets = read_env(config_mod.DATA_DIR / "secrets.env")
    token, chat = secrets.get("TELEGRAM_BOT_TOKEN"), secrets.get("TELEGRAM_CHAT_ID")
    telegram = Telegram(token, chat) if token and chat and not args.sim else None

    def alert(msg: str) -> None:
        log.warning("ALERT %s", msg)
        if telegram:
            telegram(msg)

    terminal, show = None, None
    if args.sim:
        from vending.hal.sim import FakeMechanics, SimPanel, SimRelays, SimThermometers, SimTransport

        mech = FakeMechanics(cfg.steps_per_rev, cfg.sectors_per_level, cfg.levels, cfg.home_offset_steps)
        transport, panel = SimTransport(mech, clock=time.monotonic), SimPanel()
        probes, relays = SimThermometers(), SimRelays()
        terminal = Terminal(panel, mech)
        show = terminal.show
        journal = Journal(":memory:")
        for pos in range(cfg.positions):
            if pos < cfg.sectors_per_level:
                journal.fill(pos, "egg", date.today())
            else:
                journal.fill(pos, "honey")
    else:
        from vending.hal.gpio import GpioPanel, GpioRelays
        from vending.hal.w1 import W1Thermometers

        panel = GpioPanel()                 # before the journal: fails if another instance is running
        relays = GpioRelays()
        probes = W1Thermometers(cfg.climate.probe_ids)
        transport = SerialTransport(args.port)
        journal = Journal(config_mod.JOURNAL)
        try:
            from vending.ui.display import Screen

            show = Screen().show
        except (ImportError, RuntimeError) as e:        # pygame.error is a RuntimeError
            alert(f"Display geht nicht, kein Verkauf: {e}")

    motion = MotionService(
        Esp32Carousel(transport, move_timeout=cfg.move_timeout_s(cfg.steps_per_rev, cfg.home_speed_sps)), cfg)
    climate = Climate(cfg.climate, probes, relays, journal, alert)
    pay = SimPayment()
    machine = PurchaseMachine(
        journal, motion, pay, cfg.prices_cents,
        clock_ok=Path("/run/systemd/timesync/synchronized").exists,
        egg_lock=climate.egg_lock, alert=alert)
    app = App(machine, motion, panel, show, alert, test_approve=pay.approve)

    stop = False

    def on_signal(*_) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    motion.start_keepalive()
    sd_notify("READY=1")
    try:
        while not stop and (terminal is None or terminal.read()):
            climate.tick(app.door_open)
            app.step()
            sd_notify("WATCHDOG=1")
            time.sleep(LOOP_S)
    finally:
        relays.close()
        panel.close()
        probes.close()
        motion.stop_keepalive()
        transport.close()
        journal.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
