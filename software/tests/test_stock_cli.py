"""Operator commands for the stock."""

import contextlib
import io
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import _paths  # noqa: F401

from vending import config as config_mod
from vending.core import service_cli
from vending.core.journal import Journal

CFG = config_mod.load()
TODAY = date(2026, 12, 2)


class StockCliTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "j.sqlite"
        self.j = Journal(self.path)
        self.addCleanup(self.j.close)

    def run_cmd(self, line):
        return service_cli.run_stock(self.j, CFG, line.split(), TODAY)

    def test_fill_and_empty(self):
        self.run_cmd("fill 0-1 egg 01.12.2026")
        self.run_cmd("fill 2 egg 2026-11-05")
        out = self.run_cmd("fill 4 honey")
        self.assertIn("egg 2026-12-01", out)
        self.assertEqual([i.position for i in self.j.stock("egg")], [2, 0, 1])
        self.run_cmd("empty 0-2")
        self.assertEqual(list(self.j.occupancy()), [4])

    def test_wrong_input_changes_nothing(self):
        for line in ("fill 0 egg", "fill 0 honey 2026-12-01", "fill 0 egg 2026-12-03",
                     "fill 0 egg 2026-11-04",
                     "fill 0 egg gestern", "fill 0 jam", f"fill 0-{CFG.positions} honey", "fill 3-1 honey",
                     "fill -1 honey", "fill 0", "fill", "empty", "empty x"):
            with self.subTest(line), self.assertRaises((ValueError, IndexError)):
                self.run_cmd(line)
        self.assertEqual(self.j.occupancy(), {})

    def test_position_of_an_open_purchase_is_protected(self):
        self.run_cmd("fill 0-1 honey")
        p = self.j.create("honey", 0, 700)
        for line in ("fill 0 honey", "empty 0"):
            with self.assertRaises(ValueError):
                self.run_cmd(line)
        self.run_cmd("empty 1")
        self.j.move(p, "REFUND", "lock", block=[0])
        self.j.move(p, "REFUNDED")
        self.assertIn("BLOCKED: lock", self.run_cmd("stock"))
        self.assertNotIn("BLOCKED", self.run_cmd("fill 0 honey"))

    def test_single_command_needs_no_esp32(self):
        with (mock.patch.object(config_mod, "JOURNAL", self.path), contextlib.redirect_stdout(io.StringIO()),
              contextlib.redirect_stderr(io.StringIO()) as err):
            self.assertEqual(service_cli.main(["--port", "/nonexistent", "fill", "0", "honey"]), 0)
            self.assertEqual(service_cli.main(["--port", "/nonexistent", "fill", "99", "honey"]), 1)
        self.assertIn("99", err.getvalue())
        self.assertEqual(len(self.j.stock("honey")), 1)     # second connection, like the app


if __name__ == "__main__":
    unittest.main()
