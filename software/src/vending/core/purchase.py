"""Purchase state machine (docs/technik.md 4.4). Every state is journalled before its action runs.

RESERVED -> ORDER_CREATED -> APPROVED -> POSITIONED -> PAID -> UNLOCKED -> DISPENSED
Exits: CANCELLED, FAILED_NO_CHARGE (no money moved), REFUND -> REFUNDED | REFUND_FAILED
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import date

from vending.core.journal import CLOSED, Journal, Purchase, StockItem
from vending.core.motion_service import MotionService
from vending.hal.interfaces import Event, HalError
from vending.payment import PaymentError, PaymentProvider, PaymentRejected

log = logging.getLogger(__name__)

APPROVE_TIMEOUT_S = 300
POLL_S = 2                  # order polling and capture repeats while the customer waits
RETRY_S = 30                # refund and recovery repeats
CAPTURE_TIMEOUT_S = 60      # then no more captures, only find out what happened
SETTLE_S = 30               # a capture whose reply got lost may still complete at PayPal this much later
FLAP_OPEN_MAX_S = 120       # flap still open after the customer took the item
EGG_MAX_AGE_DAYS = 28       # § 22 (3) Tier-LMHV: locked from day 28 after laying

UNKNOWN_OUTCOME = ("TIMEOUT", "PROTO", "IO")    # HalError codes where the command may have run


class PurchaseMachine:
    """Single-threaded: call tick() several times per second, select()/cancel() on button presses.

    A purchase left open by the previous run is resolved by tick() first, without ever capturing
    or unlocking. Until then select() answers "busy".

    clock_ok:  wall clock is NTP-synchronised
    egg_lock:  reason why eggs must not be sold (temperature, probe), or None
    alert:     message to the operator, must not raise
    """

    def __init__(self, journal: Journal, motion: MotionService, pay: PaymentProvider,
                 prices_cents: dict[str, int], *, clock_ok: Callable[[], bool],
                 egg_lock: Callable[[], str | None], alert: Callable[[str], None],
                 clock: Callable[[], float] = time.monotonic, today: Callable[[], date] = date.today):
        self.j, self.motion, self.pay, self.prices = journal, motion, pay, prices_cents
        self.clock_ok, self.egg_lock, self._send_alert = clock_ok, egg_lock, alert
        self.clock, self.today = clock, today
        self.p: Purchase | None = journal.open_purchase()
        self.approve_url = ""
        self._resolving = self.p is not None
        self._since = clock()                       # current state entered (or resolving started)
        self._next_net = clock()
        self._settled_at = clock() + SETTLE_S
        self._capture_tried = False
        self._unlock_unclear = False
        self._last_hal_error = ""

    # -- customer --
    def blocked(self, product: str) -> str | None:
        """Why the product cannot be bought now: clock, fault, climate, expired, empty. None = it can."""
        return self._pick(product)[1]

    def select(self, product: str) -> str | None:
        """Product button. Returns None if a purchase is running now, else the reason."""
        if self.p:
            if self._resolving or self.p.state != "ORDER_CREATED":
                return "busy"
            if self.p.product == product:
                return None
        item, reason = self._pick(product)
        if item is None:
            return reason
        if self.p:
            self._move("CANCELLED", "switched product")
        self.p = self.j.create(product, item.position, self.prices[product])
        try:
            order = self.pay.create_order(self.p.price_cents, product, f"{self.p.ref}-order")
        except (PaymentError, PaymentRejected) as e:
            self._move("CANCELLED", f"create order: {e}")
            return "payment"
        self.approve_url = order.approve_url
        self._move("ORDER_CREATED", order_id=order.id)
        return None

    def cancel(self) -> None:
        if self.p and not self._resolving and self.p.state == "ORDER_CREATED":
            self._move("CANCELLED", "cancel button")

    @property
    def resolving(self) -> bool:
        """The open purchase is only being cleared up, the customer can do nothing."""
        return self._resolving

    def seconds_left(self) -> int:
        """Countdown of the current state: approve the payment or open the flap."""
        limit = {"ORDER_CREATED": APPROVE_TIMEOUT_S, "UNLOCKED": self.motion.cfg.unlock_max_s}
        total = limit.get(self.p.state, 0) if self.p else 0
        return max(0, int(total - (self.clock() - self._since)))

    # -- main loop --
    def tick(self) -> None:
        p = self.p
        if p is None:
            self._events()
        elif p.state == "REFUND":
            self._refund(p)
        elif self._resolving:
            self._resolve(p)
        elif p.state == "ORDER_CREATED":
            self._poll(p)
        elif p.state == "APPROVED":
            self._position(p)
        elif p.state == "POSITIONED":
            self._capture(p)
        elif p.state == "UNLOCKED":
            self._watch_flap(p)

    # -- helpers --
    def _move(self, state: str, detail: str = "", **kw) -> None:
        self.j.move(self.p, state, detail, **kw)
        log.info("purchase %d: %s %s", self.p.id, state, detail)
        self._since = self._next_net = self.clock()
        if state in CLOSED:
            self.p = None
            self.approve_url = ""
            self._resolving = False

    def _alert(self, msg: str) -> None:
        self.j.event("ALERT", msg, self.p.id if self.p else None)
        self._send_alert(msg)

    def _net_due(self, interval: float) -> bool:
        if self.clock() < self._next_net:
            return False
        self._next_net = self.clock() + interval
        return True

    def _hal_error(self, e: HalError) -> None:
        if str(e) != self._last_hal_error:          # log changes only, tick() runs several times per second
            self._last_hal_error = str(e)
            self.j.event("HAL", str(e), self.p.id if self.p else None)

    def _events(self) -> list[Event]:
        """Journal everything the ESP32 reported since the last call."""
        try:
            events = self.motion.d.poll_events()
        except HalError as e:
            self._hal_error(e)
            return []
        for e in events:
            text = " ".join((e.kind, *e.args))
            self.j.event("EVT", text, self.p.id if self.p else None)
            if e.kind in ("ALARM", "SAFE"):
                self._alert(f"Automat: {text}")
        return events

    def _hardware_ready(self) -> bool:
        try:
            return self.motion.ready()
        except HalError as e:
            self._hal_error(e)
            return False

    def _egg_ok(self, item: StockItem) -> bool:
        return 0 <= (self.today() - item.laid_on).days < EGG_MAX_AGE_DAYS

    def _pick(self, product: str) -> tuple[StockItem | None, str | None]:
        if not self.clock_ok():
            return None, "clock"
        if not self._hardware_ready():
            return None, "fault"
        items = [i for i in self.j.stock(product) if i.position < self.motion.cfg.positions]
        if not items:
            return None, "empty"
        if product == "egg":
            if self.egg_lock():
                return None, "climate"
            items = [i for i in items if self._egg_ok(i)]       # ordered by laying date, oldest first
            return (items[0], None) if items else (None, "expired")
        n = self.motion.cfg.sectors_per_level
        try:
            here = self.motion.status().sector
        except HalError as e:
            self._hal_error(e)
            return None, "fault"
        return min(items, key=lambda i: min((i.position - here) % n, (here - i.position) % n)), None

    def _may_sell(self, p: Purchase) -> bool:
        """The release of select() still holds for the reserved item (safety rule 5, egg lock)."""
        if not self.clock_ok() or not self._hardware_ready():
            return False
        item = next((i for i in self.j.stock(p.product) if i.position == p.position), None)
        return item is not None and (p.product != "egg" or (not self.egg_lock() and self._egg_ok(item)))

    # -- states --
    def _poll(self, p: Purchase) -> None:
        self._events()                              # a forced flap must not wait for the customer
        if self._net_due(POLL_S):
            try:
                if self.pay.get_order(p.order_id).status == "APPROVED":
                    self._move("APPROVED")
                    return
            except PaymentError as e:
                log.warning("poll: %s", e)
            except PaymentRejected as e:
                self._move("CANCELLED", f"order: {e}")
                return
        if self.clock() - self._since >= APPROVE_TIMEOUT_S:
            self._move("CANCELLED", "timeout")

    def _position(self, p: Purchase) -> None:
        if not self._may_sell(p):
            self._move("FAILED_NO_CHARGE", "sale release lost")
            return
        try:
            self.motion.present(p.position)
        except HalError as e:
            self._hal_error(e)
            self._alert(f"Fach {p.position} nicht erreicht ({e}), gesperrt. Kunde nicht belastet.")
            self._move("FAILED_NO_CHARGE", f"positioning: {e}", block=[p.position])
            return
        self._capture_tried = False
        self._move("POSITIONED")

    def _capture(self, p: Purchase) -> None:
        if not self._net_due(POLL_S):
            return
        if not self._in_position(p) or self.clock() - self._since >= CAPTURE_TIMEOUT_S:
            if self._capture_tried:
                self._start_resolving(SETTLE_S)
            else:
                self._move("FAILED_NO_CHARGE", "position or sale release lost")
            return
        self._capture_tried = True
        try:
            capture_id = self.pay.capture(p.order_id, f"{p.ref}-capture")
        except PaymentError as e:
            log.warning("capture: %s", e)
            return
        except PaymentRejected as e:
            self._alert(f"Zahlung abgelehnt: {e}")
            self._start_resolving(0)
            return
        self._move("PAID", capture_id=capture_id)
        self._unlock(p)

    def _in_position(self, p: Purchase) -> bool:
        """Safety rule 1, checked again right before every capture."""
        try:
            return self._may_sell(p) and (
                self.motion.status().sector == self.motion.cfg.position_to_level_sector(p.position)[1])
        except HalError as e:
            self._hal_error(e)
            return False

    def _unlock(self, p: Purchase) -> None:
        self._events()                              # old flap events must not count for this purchase
        self._move("UNLOCKED")
        self._unlock_unclear = False
        try:
            self.motion.d.unlock(self._level(p), self.motion.cfg.unlock_max_s)
        except HalError as e:           # never repeated; if unclear, STATUS decides in _watch_flap
            self._hal_error(e)
            if e.code in UNKNOWN_OUTCOME:
                self._unlock_unclear = True
            else:
                self._refund_lock_error(p, f"lock: {e}")

    def _watch_flap(self, p: Purchase) -> None:
        level = self._level(p)
        try:
            st = self.motion.status()
        except HalError as e:
            self._hal_error(e)
            st = None
        # events after the status: an inactive lock implies that its OPEN event is already in the queue
        flap_open = st is not None and not st.flaps_closed[level]
        if any(e.kind == "FLAP" and e.args == (str(level), "OPEN") for e in self._events()) or flap_open:
            if not p.flap_opened:
                self.j.flap_opened(p)
                self._since = self.clock()
        if p.flap_opened:
            if st is not None and not flap_open:
                self._dispensed(p)
            elif self.clock() - self._since >= FLAP_OPEN_MAX_S:
                self._alert(f"Klappe {level} bleibt offen oder meldet sich nicht, Verkauf gestoppt.")
                self._dispensed(p)
        elif st is not None and not st.locks_active[level]:
            if self._unlock_unclear:
                self._refund_lock_error(p, "unlock not confirmed")
            else:
                self._move("REFUND", "flap not opened")
        elif self.clock() - self._since >= self.motion.cfg.unlock_max_s + 10:
            self._refund_lock_error(p, "no contact to the lock")

    def _level(self, p: Purchase) -> int:
        return self.motion.cfg.position_to_level_sector(p.position)[0]

    def _dispensed(self, p: Purchase) -> None:
        self._move("DISPENSED")
        if not self.j.stock(p.product):
            self._alert(f"Ausverkauft: {p.product}")

    def _refund_lock_error(self, p: Purchase, detail: str) -> None:
        n = self.motion.cfg.sectors_per_level
        level = self._level(p)
        self._alert(f"Ebene {level} gesperrt: {detail}")
        self._move("REFUND", detail, block=range(level * n, (level + 1) * n))

    def _refund(self, p: Purchase) -> None:
        if not self._net_due(RETRY_S):
            return
        try:
            self.pay.refund(p.capture_id, f"{p.ref}-refund")
        except PaymentError as e:
            log.warning("refund: %s", e)
        except PaymentRejected as e:
            self._alert(f"Rückerstattung abgelehnt, bitte von Hand: Capture {p.capture_id} ({e})")
            self._move("REFUND_FAILED", str(e))
        else:
            self._alert(f"Rückerstattung {p.price_cents} Cent, Fach {p.position}")
            self._move("REFUNDED")

    # -- recovery: after a restart or an unclear capture. Never captures, never unlocks. --
    def _start_resolving(self, settle_s: float) -> None:
        self._resolving = True
        self._settled_at = self.clock() + settle_s
        self._next_net = self.clock()

    def _resolve(self, p: Purchase) -> None:
        if p.state == "POSITIONED":
            self._resolve_capture(p)
        elif p.state == "PAID":
            self._move("REFUND", "interrupted before unlock")
        elif p.state == "UNLOCKED" and p.flap_opened:
            self._alert(f"Neustart bei offener Klappe, Fach {p.position} gilt als ausgegeben.")
            self._dispensed(p)
        elif p.state == "UNLOCKED":
            # after a crash of this process only, the ESP32 may still hold the lock open: the item may be gone
            try:
                self.motion.d.lock(self._level(p))
            except HalError as e:
                self._hal_error(e)              # the ESP32 ends the release itself after unlock_max_s
            self._alert(f"Neustart während der Ausgabe, Fach {p.position} gesperrt. Bitte prüfen.")
            self._move("REFUND", "interrupted while unlocked", block=[p.position])
        else:
            self._move("CANCELLED", "interrupted")

    def _resolve_capture(self, p: Purchase) -> None:
        if not self._net_due(RETRY_S):
            return
        try:
            order = self.pay.get_order(p.order_id)
        except PaymentError as e:
            log.warning("resolve: %s", e)
            return
        except PaymentRejected as e:
            self._alert(f"Order {p.order_id} nicht abfragbar, bitte bei PayPal prüfen ({e})")
            self._move("FAILED_NO_CHARGE", f"order: {e}")
            return
        if order.status == "COMPLETED":
            self._move("REFUND", "captured, not dispensed", capture_id=order.capture_id)
        elif self.clock() >= self._settled_at:
            self._move("FAILED_NO_CHARGE", f"order {order.status}")
