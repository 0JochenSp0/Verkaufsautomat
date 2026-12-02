"""Operator commands: stock, blocks, overview, purchases, backup."""

import contextlib
import io
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

import _paths  # noqa: F401

from vending import config as config_mod
from vending.core import service_cli
from vending.core.journal import Journal

CFG = config_mod.load()
TODAY = date(2026, 12, 2)


class OperatorCliTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "j.sqlite"
        self.j = Journal(self.path)
        self.addCleanup(self.j.close)

    def run_cmd(self, line):
        return service_cli.run_operator(self.j, CFG, line.split(), TODAY)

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

    def test_block_and_unblock(self):
        self.run_cmd("fill 0 egg 01.12.2026")
        self.run_cmd("fill 1 honey")
        self.assertIn("BLOCKED: glass broken", self.run_cmd("block 1-2 glass broken"))    # 2 is empty
        self.assertEqual((self.j.stock("honey"), list(self.j.occupancy())), ([], [0, 1]))
        self.assertIn("BLOCKED: operator", self.run_cmd("block 0"))
        self.run_cmd("unblock 0-2")
        self.assertEqual(str(self.j.stock("egg")[0].laid_on), "2026-12-01")
        p = self.j.create("honey", 1, 700)
        self.j.move(p, "REFUND", "lock", block=[1])
        with self.assertRaises(ValueError):
            self.run_cmd("unblock 1")
        self.j.move(p, "REFUNDED")
        for line in ("block", "unblock", "block 99", "unblock 0 1"):
            with self.subTest(line), self.assertRaises((ValueError, IndexError)):
                self.run_cmd(line)

    def test_overview(self):
        self.assertIn("NOT RUNNING, last sign never", self.run_cmd("overview"))
        self.run_cmd("fill 0 egg 2026-11-05")
        self.j.fill(1, "egg", TODAY - timedelta(days=28))
        self.run_cmd("fill 2-3 honey")
        self.run_cmd("block 3")
        self.run_cmd("cleaned all sectors")
        self.j.event("SALE", "egg: climate, honey: ok")
        self.j.event("ALERT", "Ausverkauft: egg")
        self.j.climate(12.5, None, 16.0, True, False)
        out = self.run_cmd("overview")
        for text in ("main program  running", "egg: climate, honey: ok, since", "egg None", "fridge on",
                     f"egg 1, honey 1, expired 1, blocked 1, empty {CFG.positions - 4}",
                     "2026-11-05, 1 days left", "all sectors", "last backup   never", "Ausverkauft: egg"):
            self.assertIn(text, out)
        self.j.db.execute("UPDATE climate SET at='2026-01-01T00:00:00.000+00:00'")
        self.j.db.commit()
        self.assertIn("NOT RUNNING", self.run_cmd("overview"))

    def test_purchases_show_refunds(self):
        self.assertEqual(self.run_cmd("purchases"), "no purchases")
        p = self.j.create("honey", 4, 700)
        self.j.move(p, "PAID", capture_id="CAP1")
        self.j.move(p, "REFUND", "flap not opened")
        self.j.move(p, "REFUND_FAILED", "denied")
        self.j.move(self.j.create("egg", 0, 300), "CANCELLED", "timeout")
        newest, history, refund, refund_history = self.run_cmd("purchases").splitlines()
        self.assertIn("CANCELLED", newest)
        self.assertIn("7,00 €  REFUND_FAILED  capture CAP1", refund)
        self.assertIn("RESERVED > PAID > REFUND flap not opened > REFUND_FAILED denied", refund_history)
        self.assertEqual(len(self.run_cmd("purchases 1").splitlines()), 2)

    def test_backup(self):
        folder = self.path.parent / "stick"
        folder.mkdir()
        self.run_cmd("fill 4 honey")
        with mock.patch.object(service_cli, "_same_disk", return_value=True), self.assertRaises(ValueError):
            self.run_cmd(f"backup {folder}")                # stick not mounted
        self.assertEqual(list(folder.iterdir()), [])
        (folder / "other.sqlite").touch()
        with mock.patch.object(service_cli, "_same_disk", return_value=False):
            for day in range(service_cli.KEEP_BACKUPS + 2):
                service_cli.run_operator(self.j, CFG, ["backup", str(folder)], TODAY + timedelta(days=day))
            self.run_cmd(f"backup {folder}")                # older than all others: goes first
            with self.assertRaises(OSError):
                (folder / "x").touch()
                service_cli.run_operator(self.j, CFG, ["backup", str(folder / "x")], TODAY)
        files = sorted(f.name for f in folder.glob("journal*"))
        self.assertEqual(len(files), service_cli.KEEP_BACKUPS)
        self.assertEqual(files[0], "journal-test-2026-12-04.sqlite")
        self.assertTrue((folder / "other.sqlite").exists())
        db = sqlite3.connect(folder / files[-1])
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT position FROM stock").fetchall(), [(4,)])
        self.assertIn(str(folder), self.run_cmd("overview"))

    def test_damaged_copy_keeps_the_last_good_one(self):
        target = self.path.parent / "b.sqlite"
        target.write_text("good")
        with mock.patch("vending.core.journal.sqlite3.connect") as connect:
            connect.return_value.execute.return_value.fetchone.return_value = ("row 1 missing",)
            with self.assertRaises(sqlite3.DatabaseError):
                Journal.backup(mock.Mock(), target)
        self.assertEqual(target.read_text(), "good")


if __name__ == "__main__":
    unittest.main()
