"""SQLite journal: purchases, stock and events. Every write is on disk when the call returns."""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

PRODUCTS = ("egg", "honey")
CLOSED = ("CANCELLED", "FAILED_NO_CHARGE", "DISPENSED", "REFUNDED", "REFUND_FAILED")

SCHEMA = """
CREATE TABLE IF NOT EXISTS stock(
  position INTEGER PRIMARY KEY, product TEXT NOT NULL, laid_on TEXT, blocked TEXT);
CREATE TABLE IF NOT EXISTS purchases(
  id INTEGER PRIMARY KEY, ref TEXT NOT NULL UNIQUE, product TEXT NOT NULL, position INTEGER NOT NULL,
  price_cents INTEGER NOT NULL, state TEXT NOT NULL, order_id TEXT, capture_id TEXT,
  flap_opened INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY, at TEXT NOT NULL, purchase_id INTEGER, kind TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS climate(
  id INTEGER PRIMARY KEY, at TEXT NOT NULL, air REAL, egg REAL, box REAL,
  fridge INTEGER NOT NULL, heater INTEGER NOT NULL, reason TEXT NOT NULL);
"""


@dataclass
class Purchase:
    id: int
    ref: str                # random, base of the PayPal request ids (stays unique if the DB is replaced)
    product: str
    position: int
    price_cents: int
    state: str
    order_id: str | None
    capture_id: str | None
    flap_opened: bool


@dataclass(frozen=True)
class StockItem:
    position: int
    product: str
    laid_on: date | None


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class Journal:
    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    def _event(self, kind: str, detail: str, purchase_id: int | None) -> None:
        self.db.execute("INSERT INTO events(at, purchase_id, kind, detail) VALUES(?,?,?,?)",
                        (_now(), purchase_id, kind, detail))

    def event(self, kind: str, detail: str = "", purchase_id: int | None = None) -> None:
        with self.db:
            self._event(kind, detail, purchase_id)

    # -- temperature log --
    def climate(self, air: float | None, egg: float | None, box: float | None, fridge: bool, heater: bool,
                reason: str = "") -> None:
        with self.db:
            self.db.execute("INSERT INTO climate(at, air, egg, box, fridge, heater, reason) "
                            "VALUES(?,?,?,?,?,?,?)", (_now(), air, egg, box, fridge, heater, reason))

    def climate_since(self, hours: float) -> list[tuple]:
        """(at, air, egg, box, fridge, heater, reason), oldest first."""
        start = (datetime.now(UTC) - timedelta(hours=hours)).isoformat(timespec="milliseconds")
        return self.db.execute("SELECT at, air, egg, box, fridge, heater, reason FROM climate WHERE at >= ? "
                               "ORDER BY id", (start,)).fetchall()

    # -- stock --
    def fill(self, position: int, product: str, laid_on: date | None = None) -> None:
        """Operator put an item into this position. Also lifts a block."""
        if product not in PRODUCTS:
            raise ValueError(f"unknown product {product!r}")
        if (product == "egg") != (laid_on is not None):
            raise ValueError("eggs need a laying date, honey has none")
        with self.db:
            self._not_in_purchase(position)
            self.db.execute("INSERT OR REPLACE INTO stock VALUES(?,?,?,NULL)",
                            (position, product, laid_on.isoformat() if laid_on else None))
            self._event("FILL", f"{position} {product} {laid_on or ''}".strip(), None)

    def empty(self, position: int) -> None:
        """Operator took the item out."""
        with self.db:
            self._not_in_purchase(position)
            self.db.execute("DELETE FROM stock WHERE position=?", (position,))
            self._event("EMPTY", str(position), None)

    def _not_in_purchase(self, position: int) -> None:
        """The operator works in another process: the end of a running purchase would hit the new item."""
        self.db.execute("BEGIN IMMEDIATE")
        p = self.open_purchase()
        if p and p.position == position:
            raise ValueError(f"position {position} belongs to an open purchase ({p.state}), try again later")

    def occupancy(self) -> dict[int, tuple[str, str | None, str | None]]:
        """Everything in the machine: position -> product, laying date, reason of a block."""
        rows = self.db.execute("SELECT position, product, laid_on, blocked FROM stock")
        return {pos: (product, laid_on, blocked) for pos, product, laid_on, blocked in rows}

    def stock(self, product: str) -> list[StockItem]:
        """Items that are not blocked."""
        rows = self.db.execute("SELECT position, product, laid_on FROM stock WHERE product=? "
                               "AND blocked IS NULL ORDER BY laid_on, position", (product,))
        return [StockItem(p, prod, date.fromisoformat(d) if d else None) for p, prod, d in rows]

    # -- purchases --
    def create(self, product: str, position: int, price_cents: int) -> Purchase:
        ref = uuid.uuid4().hex
        with self.db:
            cur = self.db.execute(
                "INSERT INTO purchases(ref, product, position, price_cents, state, created_at) "
                "VALUES(?,?,?,?,'RESERVED',?)", (ref, product, position, price_cents, _now()))
            self._event("STATE", "RESERVED", cur.lastrowid)
        return Purchase(cur.lastrowid, ref, product, position, price_cents, "RESERVED", None, None, False)

    def open_purchase(self) -> Purchase | None:
        """The unfinished purchase, if any. There is never more than one."""
        row = self.db.execute(
            "SELECT id, ref, product, position, price_cents, state, order_id, capture_id, flap_opened "
            f"FROM purchases WHERE state NOT IN ({','.join('?' * len(CLOSED))})", CLOSED).fetchone()
        return Purchase(*row[:-1], bool(row[-1])) if row else None

    def move(self, p: Purchase, state: str, detail: str = "", *, order_id: str | None = None,
             capture_id: str | None = None, block: Iterable[int] = ()) -> None:
        """Write the next state, its ids and its effect on the stock in one transaction."""
        order_id, capture_id = order_id or p.order_id, capture_id or p.capture_id
        with self.db:
            self.db.execute("UPDATE purchases SET state=?, order_id=?, capture_id=? WHERE id=?",
                            (state, order_id, capture_id, p.id))
            if state == "DISPENSED":
                self.db.execute("DELETE FROM stock WHERE position=?", (p.position,))
            self.db.executemany("UPDATE stock SET blocked=? WHERE position=?", [(detail, b) for b in block])
            self._event("STATE", f"{state} {detail}".strip(), p.id)
        p.state, p.order_id, p.capture_id = state, order_id, capture_id

    def flap_opened(self, p: Purchase) -> None:
        with self.db:
            self.db.execute("UPDATE purchases SET flap_opened=1 WHERE id=?", (p.id,))
        p.flap_opened = True
