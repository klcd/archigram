"""HTTP-facing entry point (framework-free for the example)."""

from __future__ import annotations

from checkout.auth_guard import AuthGuard


def handle_checkout(guard: AuthGuard, request: dict[str, str]) -> dict[str, str]:
    """Translate an HTTP-style request into an authenticated order."""
    charge_id = guard.place_order(
        request["token"], request["customer_id"], int(request["amount_cents"])
    )
    return {"status": "paid", "charge_id": charge_id}
