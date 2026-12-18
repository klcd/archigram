"""Stand-in for a database driver (keeps rows in memory)."""

from __future__ import annotations


class PostgresDriver:
    """Executes statements against an in-memory table."""

    def __init__(self) -> None:
        self._rows: list[dict[str, object]] = []

    def insert(self, row: dict[str, object]) -> int:
        """Store a row and return its primary key."""
        self._rows.append(row)
        return len(self._rows)
