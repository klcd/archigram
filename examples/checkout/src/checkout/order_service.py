"""Places orders: persist, then pay."""

from __future__ import annotations

from checkout.log_util import log_event
from checkout.order_repo import OrderRepo
from checkout.payment_service import PaymentService
from checkout.retry_helper import pay_with_retry


class OrderService:
    """Coordinates persistence and payment for one order."""

    def __init__(self, repo: OrderRepo, payments: PaymentService) -> None:
        self._repo = repo
        self._payments = payments

    def place_order(self, customer_id: str, amount_cents: int) -> str:
        """Save the order, take payment (with retries) and return the charge id."""
        order_id = self._repo.save(customer_id, amount_cents)
        charge_id = pay_with_retry(self._payments, customer_id, amount_cents)
        log_event("order.placed", order=order_id, charge=charge_id)
        return charge_id
