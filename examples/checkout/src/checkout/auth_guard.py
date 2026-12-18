"""Rejects requests without a valid token before they reach the order service."""

from __future__ import annotations

from checkout.order_service import OrderService


class AuthGuard:
    """Checks the bearer token, then forwards to the order service."""

    def __init__(self, orders: OrderService, valid_tokens: frozenset[str]) -> None:
        self._orders = orders
        self._valid_tokens = valid_tokens

    def place_order(self, token: str, customer_id: str, amount_cents: int) -> str:
        """Forward the order only if the token is valid."""
        if token not in self._valid_tokens:
            raise PermissionError("invalid token")
        return self._orders.place_order(customer_id, amount_cents)
