"""Simulated payment provider with the PayPal semantics the purchase logic relies on."""

from __future__ import annotations

from dataclasses import replace

from vending.payment import Order, PaymentError, PaymentRejected


class SimPayment:
    """`offline` fails every call. `lose_reply` executes the next call, but its answer gets lost."""

    def __init__(self) -> None:
        self.orders: dict[str, Order] = {}
        self.captured: list[str] = []       # capture ids, one entry per money movement
        self.refunded: list[str] = []
        self.offline = False
        self.lose_reply = False
        self.decline = False                # capture is refused
        self._done: dict[str, str] = {}     # request_id -> result

    def _enter(self) -> None:
        if self.offline:
            raise PaymentError("offline")

    def _leave(self) -> None:
        if self.lose_reply:
            self.lose_reply = False
            raise PaymentError("reply lost")

    def approve(self, order_id: str) -> None:
        """Customer approves on the phone."""
        if self.orders[order_id].status == "CREATED":
            self.orders[order_id] = replace(self.orders[order_id], status="APPROVED")

    def create_order(self, price_cents: int, product: str, request_id: str) -> Order:
        self._enter()
        oid = self._done.setdefault(request_id, f"O{len(self.orders) + 1}")
        self.orders.setdefault(oid, Order(oid, "CREATED", f"https://example.invalid/{oid}"))
        self._leave()
        return self.orders[oid]

    def get_order(self, order_id: str) -> Order:
        self._enter()
        if order_id not in self.orders:
            raise PaymentRejected("order not found")
        self._leave()
        return self.orders[order_id]

    def capture(self, order_id: str, request_id: str) -> str:
        self._enter()
        if request_id not in self._done:
            if self.decline or self.orders[order_id].status != "APPROVED":
                raise PaymentRejected("capture refused")
            cid = f"C-{order_id}"
            self.captured.append(cid)
            self._done[request_id] = cid
            self.orders[order_id] = replace(self.orders[order_id], status="COMPLETED", capture_id=cid)
        self._leave()
        return self._done[request_id]

    def refund(self, capture_id: str, request_id: str) -> None:
        self._enter()
        if request_id not in self._done:
            if capture_id not in self.captured or capture_id in self.refunded:
                raise PaymentRejected("nothing to refund")
            self.refunded.append(capture_id)
            self._done[request_id] = capture_id
        self._leave()
