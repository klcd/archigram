"""Retries a payment a fixed number of times."""

from __future__ import annotations

from checkout.payment_service import PaymentService


def pay_with_retry(payments: PaymentService, customer_id: str, amount_cents: int) -> str:
    """Call PaymentService.pay, retrying up to three times on ConnectionError."""
    last_error: ConnectionError | None = None
    for _attempt in range(3):
        try:
            return payments.pay(customer_id, amount_cents)
        except ConnectionError as exc:
            last_error = exc
    raise RuntimeError("payment failed after 3 attempts") from last_error
