"""Client for the external payment provider (stubbed)."""

from __future__ import annotations


class StripeClient:
    """Talks to the payment provider's HTTP API."""

    def charge(self, customer_id: str, amount_cents: int) -> str:
        """Charge a customer and return the provider's charge id."""
        return f"ch_{customer_id}_{amount_cents}"
