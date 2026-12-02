"""Fridge control 10–15 °C, heater of the electronics box and egg sale lock (docs/technik.md 4.5)."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

from vending.config import ClimateConfig
from vending.core.journal import Journal
from vending.hal.interfaces import Relays, Thermometers

log = logging.getLogger(__name__)

PROBES = {"air": "Luft", "egg": "Eier-Ebene", "box": "Elektronikbox"}
STEP_S = 10
LOG_S = 300                 # readings into the journal, every switching is logged at once
PROBE_ALERT_S = 300
HEATER_HYST_K = 1


class Climate:
    """Call tick() in the main loop, it acts every STEP_S. Reading the probes must not block."""

    def __init__(self, cfg: ClimateConfig, probes: Thermometers, relays: Relays, journal: Journal,
                 alert: Callable[[str], None], clock: Callable[[], float] = time.monotonic):
        self.cfg, self.probes, self.relays, self.j, self._send, self.clock = (
            cfg, probes, relays, journal, alert, clock)
        now = clock()
        self.t: dict[str, float | None] = dict.fromkeys(PROBES)
        self.fridge = self.heater = False
        self._set("fridge", False)
        self._set("heater", False)
        self._fridge_since = now            # start lock: the compressor may have just stopped
        self._next = self._next_log = now
        self._probe_ok = dict.fromkeys(PROBES, now)
        self._egg_bad: bool | None = None   # outside the window beyond the delay, None = unknown
        self._egg_since = now               # last time the reading agreed with _egg_bad
        self._cold_ref: tuple[float, float] | None = None
        self._alerted: set[str] = set()     # each problem is reported once until it is over

    def egg_lock(self) -> str | None:
        """Reason why eggs must not be sold, or None."""
        if self.t["egg"] is None:
            return "probe"
        return "temperature" if self._egg_bad else None

    def tick(self, door_open: bool = False) -> None:
        now = self.clock()
        if now < self._next:
            return
        self._next = now + STEP_S
        self.t = {name: self.probes.read().get(name) for name in PROBES}
        self._check_probes(now)
        self._control_fridge(now)
        self._control_heater()
        self._check_egg(now)
        self._check_relay(now, door_open)
        if now >= self._next_log:
            self._log("")

    # -- helpers --
    def _set(self, name: str, on: bool) -> None:
        self.relays.set(name, on)
        setattr(self, name, on)

    def _log(self, reason: str) -> None:
        self._next_log = self.clock() + LOG_S
        self.j.climate(self.t["air"], self.t["egg"], self.t["box"], self.fridge, self.heater, reason)

    def _problem(self, key: str, active: bool, msg: str = "") -> None:
        if not active:
            self._alerted.discard(key)
        elif key not in self._alerted:
            self._alerted.add(key)
            self.j.event("ALERT", msg)
            self._send(msg)

    # -- rules --
    def _check_probes(self, now: float) -> None:
        for name, label in PROBES.items():
            if self.t[name] is not None:
                self._probe_ok[name] = now
                self._problem(f"probe {name}", False)
            elif now - self._probe_ok[name] >= PROBE_ALERT_S:
                self._problem(f"probe {name}", True, f"Temperaturfühler {label} liefert keine Werte")

    def _control_fridge(self, now: float) -> None:
        c, air, since = self.cfg, self.t["air"], now - self._fridge_since
        if self.fridge:
            if air is None:
                self._switch_fridge(False, "air probe failed")
            elif air <= c.fridge_off_c and since >= c.min_on_s:
                self._switch_fridge(False, f"air {air:.1f}")
        elif air is not None and air >= c.fridge_on_c and since >= c.min_off_s:
            self._switch_fridge(True, f"air {air:.1f}")
        running = self.fridge and now - self._fridge_since > c.max_on_s
        self._problem("runtime", running, f"Kühlschrank läuft seit {c.max_on_s // 60} min ohne Ergebnis, "
                      f"Luft {air} °C. Tür, Verflüssiger und Kältekreis prüfen.")

    def _switch_fridge(self, on: bool, reason: str) -> None:
        self._set("fridge", on)
        self._fridge_since = self.clock()
        self._cold_ref = None
        self._log(f"fridge {'on' if on else 'off'}: {reason}")

    def _control_heater(self) -> None:
        box, air = self.t["box"], self.t["air"]
        if box is None:
            on = True                       # the PTC limits itself, frost would kill the USB chip (ADR 0009)
        else:
            limit = max(self.cfg.heater_on_c, -273 if air is None else air + self.cfg.heater_above_air_k)
            on = box < limit + (HEATER_HYST_K if self.heater else 0)
        if on != self.heater:
            self._set("heater", on)
            self._log(f"heater {'on' if on else 'off'}")

    def _check_egg(self, now: float) -> None:
        t = self.t["egg"]
        if t is None:
            if self._egg_bad:
                self._egg_since = now       # the time in the window has to be seen in one piece
            return
        bad = not self.cfg.egg_min_c <= t <= self.cfg.egg_max_c
        if bad == self._egg_bad:
            self._egg_since = now
        elif self._egg_bad is None or now - self._egg_since >= self.cfg.egg_delay_s:
            self._egg_bad, self._egg_since = bad, now
            self._log(f"eggs {'locked' if bad else 'released'}: {t:.1f}")
            self._problem("egg", bad, f"Eier gesperrt: {t:.1f} °C auf der Eier-Ebene")

    def _check_relay(self, now: float, door_open: bool) -> None:
        """Air cools quickly although the relay is off: its contact is stuck. Slowly is just winter."""
        c, air = self.cfg, self.t["air"]
        if self.fridge:
            self._problem("cold", False)
        if self.fridge or air is None or door_open or now - self._fridge_since < c.cold_settle_s:
            self._cold_ref = None
            return
        if self._cold_ref is None or air > self._cold_ref[1]:
            self._cold_ref = (now, air)
        elif self._cold_ref[1] - air >= c.cold_drop_k:
            self._problem("cold", True, f"Luft fällt schnell auf {air:.1f} °C, obwohl der Kühlschrank "
                          "aus sein sollte. Klebt das Relais?")
        elif now - self._cold_ref[0] >= c.cold_window_s:
            self._cold_ref = (now, air)
