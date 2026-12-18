"""Tiny structured logger shared by the services."""

from __future__ import annotations


def log_event(event: str, **fields: object) -> None:
    """Print one structured log line."""
    details = " ".join(f"{key}={value}" for key, value in sorted(fields.items()))
    print(f"[checkout] {event} {details}")
