"""Temperature control against a simple thermal model and with scripted readings."""

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

import _paths  # noqa: F401

from vending import config as config_mod
from vending.climate import Climate
from vending.core import service_cli
from vending.core.journal import Journal
from vending.hal import w1
from vending.hal.sim import SimClock, SimRelays, SimThermometers

CFG = config_mod.load()
C = CFG.climate
GOOD = "a3 01 4b 46 7f ff 0c 10 d4 : crc=d4 YES\na3 01 4b 46 7f ff 0c 10 d4 t=26187\n"


class Rig:
    def __init__(self, test, **temps):
        self.clock, self.relays, self.probes = SimClock(), SimRelays(), SimThermometers(**temps)
        self.j = Journal(":memory:")
        test.addCleanup(self.j.close)
        self.alerts, self.switched = [], []         # switched: (time, on)
        self.door_open = False
        self.c = Climate(C, self.probes, self.relays, self.j, self.alerts.append, self.clock)

    def run(self, seconds, model=None):
        for _ in range(int(seconds // 10)):
            before = self.relays.on["fridge"]
            self.c.tick(self.door_open)
            if self.relays.on["fridge"] != before:
                self.switched.append((self.clock(), not before))
            if model:
                model(10)
            self.clock.advance(10)

    def physics(self, ambient, stuck=False):
        """Air follows ambient in 6 h, the compressor takes 12 K/h, eggs and box follow the air."""
        t = self.probes.t

        def step(dt):
            cooling = 12 if self.relays.on["fridge"] or stuck else 0
            t["air"] += dt / 3600 * ((ambient - t["air"]) / 6 - cooling)
            t["egg"] += dt / 3600 * (t["air"] - t["egg"]) / 0.7
            t["box"] += dt / 3600 * (t["air"] + 2 + 20 * self.relays.on["heater"] - t["box"]) / 0.5
        return step


class ClimateTest(unittest.TestCase):
    def test_72_summer_hours(self):
        r = Rig(self, air=25.0, egg=25.0, box=27.0)
        model = r.physics(32)
        r.run(6 * 3600, model)                      # cool down
        self.assertIsNone(r.c.egg_lock())
        r.switched.clear()
        for _ in range(72 * 6):
            r.run(600, model)
            self.assertTrue(10 <= r.probes.t["egg"] <= 15, r.probes.t)
            self.assertIsNone(r.c.egg_lock())
        self.assertGreater(len(r.switched), 10)
        self.assertLessEqual(len(r.switched) / 2 / 72, 5)                       # starts per hour
        for (t0, on), (t1, _) in zip(r.switched, r.switched[1:], strict=False):
            self.assertGreaterEqual(t1 - t0, C.min_on_s if on else C.min_off_s)
        self.assertGreater(r.probes.t["box"], r.probes.t["air"] + 2)

    def test_winter_only_honey_no_cooling_no_relay_alarm(self):
        r = Rig(self)
        r.run(72 * 3600, r.physics(-15))
        self.assertEqual(r.switched, [])
        self.assertEqual(r.c.egg_lock(), "temperature")
        self.assertGreater(r.probes.t["box"], 4)
        self.assertEqual(len(r.alerts), 1, r.alerts)                            # eggs locked, once

    def test_start_lock_and_minimum_times(self):
        r = Rig(self, air=20.0)
        r.run(C.min_off_s)
        self.assertFalse(r.relays.on["fridge"])
        r.run(10)
        self.assertTrue(r.relays.on["fridge"])
        r.probes.t["air"] = 10.5
        r.run(C.min_on_s - 10)
        self.assertTrue(r.relays.on["fridge"])
        r.run(20)
        self.assertFalse(r.relays.on["fridge"])

    def test_failed_air_probe_stops_the_fridge_at_once(self):
        r = Rig(self, air=20.0)
        r.run(C.min_off_s + 20)
        self.assertTrue(r.relays.on["fridge"])
        r.probes.t["air"] = None
        r.run(10)
        self.assertFalse(r.relays.on["fridge"])
        r.run(3600)
        self.assertFalse(r.relays.on["fridge"])
        self.assertEqual(len([a for a in r.alerts if "Luft" in a]), 1)

    def test_egg_lock_waits_both_ways_but_not_for_a_failed_probe(self):
        r = Rig(self)
        self.assertEqual(r.c.egg_lock(), "probe")                               # nothing measured yet
        r.run(60)
        self.assertIsNone(r.c.egg_lock())
        for bad in (15.1, 9.9):
            r.probes.t["egg"] = bad
            r.run(C.egg_delay_s - 60)
            self.assertIsNone(r.c.egg_lock())
            r.run(120)
            self.assertEqual(r.c.egg_lock(), "temperature")
            r.probes.t["egg"] = 12.0
            r.run(C.egg_delay_s - 60)
            self.assertEqual(r.c.egg_lock(), "temperature")
            r.probes.t["egg"] = None
            r.run(10)
            self.assertEqual(r.c.egg_lock(), "probe")
            r.probes.t["egg"] = 12.0
            r.run(C.egg_delay_s - 60)                                           # counts from the start again
            self.assertEqual(r.c.egg_lock(), "temperature")
            r.run(120)
            self.assertIsNone(r.c.egg_lock())
        self.assertEqual(len(r.alerts), 2)

    def test_eggs_outside_the_window_at_start_are_locked_at_once(self):
        r = Rig(self, egg=20.0)
        r.run(10)
        self.assertEqual(r.c.egg_lock(), "temperature")

    def test_stuck_relay_is_reported(self):
        r = Rig(self)
        r.run(3 * 3600, r.physics(25, stuck=True))
        self.assertEqual(len([a for a in r.alerts if "Relais" in a]), 1, r.alerts)

    def test_open_door_in_winter_is_no_stuck_relay(self):
        r = Rig(self)
        r.run(1800)
        r.door_open = True
        r.probes.t["air"] = 4.0
        r.run(600)
        r.door_open = False
        r.run(3600)
        self.assertFalse([a for a in r.alerts if "Relais" in a])

    def test_endless_cooling_is_reported(self):
        r = Rig(self, air=20.0)
        r.run(C.max_on_s + C.min_off_s + 60)
        self.assertEqual(len([a for a in r.alerts if "läuft seit" in a]), 1)
        self.assertTrue(r.relays.on["fridge"])

    def test_box_heater(self):
        for box, air, on in ((17, 12, False), (14.5, 12, True), (4, -10, True), (6.5, -10, False),
                             (None, 12, True), (4, None, True), (10, None, False)):
            with self.subTest(box=box, air=air):
                r = Rig(self, air=air, box=box)
                r.run(10)
                self.assertEqual(r.relays.on["heater"], on)

    def test_box_heater_does_not_flutter(self):
        r = Rig(self, air=-10.0, box=4.9)
        for box, on in ((4.9, True), (5.5, True), (6.1, False), (5.5, False), (4.9, True)):
            r.probes.t["box"] = box
            r.run(10)
            self.assertEqual(r.relays.on["heater"], on, box)

    def test_log_and_cli(self):
        r = Rig(self, air=20.0, box=None)
        r.run(3600)
        out = service_cli.run_operator(r.j, CFG, ["temps"])
        self.assertIn("fridge on: air 20.0", out)
        self.assertIn("box  no values", out)
        self.assertLess(len(r.j.climate_since(1)), 20)                          # not every reading
        r.j.db.execute("DELETE FROM climate")
        self.assertIn("no temperature", service_cli.run_operator(r.j, CFG, ["temps", "2"]))

    def test_config_is_checked(self):
        with self.assertRaises(ValueError):
            replace(C, fridge_off_c=14.0)


class W1Test(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(w1.parse(GOOD), 26.187)
        self.assertEqual(w1.parse(GOOD.replace("26187", "-5062")), -5.062)
        zero = "00 00 00 00 00 00 00 00 00 : crc=00 YES\n00 00 00 00 00 00 00 00 00 t=0\n"
        for bad in ("", GOOD.replace("YES", "NO"), GOOD.replace("26187", "85000"),
                    GOOD.replace("26187", "-127000"), GOOD.replace("26187", ""), zero):
            self.assertIsNone(w1.parse(bad), bad)

    def test_reads_files_and_forgets_lost_probes(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "28-1" / "w1_slave"
            f.parent.mkdir()
            f.write_text(GOOD)
            t = w1.W1Thermometers({"air": "28-1", "egg": "28-2", "box": ""}, Path(d))
            t.close()
            self.assertEqual(t._measure("28-1"), 26.187)
            self.assertIsNone(t._measure("28-2"))
            self.assertIsNone(t._measure(""))
            now = w1.time.monotonic()
            t._values = {"air": (now, 12.0), "egg": (now - w1.STALE_S - 1, 12.0)}
            self.assertEqual(t.read(), {"air": 12.0, "egg": None, "box": None})


if __name__ == "__main__":
    unittest.main()
