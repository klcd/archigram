"""Persistence for orders."""

from __future__ import annotations

from checkout.postgres_driver import PostgresDriver


class OrderRepo:
    """Saves orders through the database driver."""

    def __init__(self, driver: PostgresDriver) -> None:
        self._driver = driver

    def save(self, customer_id: str, amount_cents: int) -> int:
        """Persist an order and return its id."""
        return self._driver.insert({"customer": customer_id, "amount": amount_cents})
