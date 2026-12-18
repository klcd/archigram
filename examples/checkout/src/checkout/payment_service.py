"""Business rules for taking payment."""

from __future__ import annotations

from checkout.log_util import log_event
from checkout.stripe_client import StripeClient


class PaymentService:
    """Charges customers through the payment provider."""

    def __init__(self, client: StripeClient) -> None:
        self._client = client

    def pay(self, customer_id: str, amount_cents: int) -> str:
        """Charge the customer and log the result."""
        charge_id = self._client.charge(customer_id, amount_cents)
        log_event("payment.charged", charge=charge_id)
        return charge_id
