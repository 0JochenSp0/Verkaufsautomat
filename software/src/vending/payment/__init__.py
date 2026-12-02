"""Payment interface. PayPal Orders v2 client follows in M2 step 3, simulator: vending.payment.sim.

See docs/adr/0003-paypal-polling-capture-nach-positionierung.md.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


class PaymentError(Exception):
    """Outcome unknown (network, timeout, 5xx). Repeat with the same request_id or query the order."""


class PaymentRejected(Exception):
    """Definite no from the provider. Repeating does not help."""


@dataclass(frozen=True)
class Order:
    id: str
    status: str                     # PayPal order status, e.g. CREATED, APPROVED, COMPLETED
    approve_url: str = ""           # shown as QR code
    capture_id: str | None = None   # set once COMPLETED


class PaymentProvider(Protocol):
    """Every method raises PaymentError or PaymentRejected. Same request_id = same effect, only once."""

    def create_order(self, price_cents: int, product: str, request_id: str) -> Order: ...
    def get_order(self, order_id: str) -> Order: ...
    def capture(self, order_id: str, request_id: str) -> str: ...      # returns the capture id
    def refund(self, capture_id: str, request_id: str) -> None: ...
