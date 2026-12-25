"""Shared pytest configuration for the fuzz and perf suites.

* `typer.testing.CliRunner.invoke` rebuilds the whole Click command tree from the Typer
  app on every call (signature and type-hint introspection of every command). That costs
  ~90ms per invocation versus ~4ms for the actual ArchiGram work, and Hypothesis
  properties invoke the CLI dozens of times per test. The Typer apps are never mutated
  after import, so the conversion is memoized once per app (Typer apps hash by identity).
* The fuzz suite runs under pytest-xdist, where the first example of a test also pays
  import and cache warm-up on a busy machine. Hypothesis' default 200ms per-example
  deadline then fails tests on timing noise alone, so it is disabled by default; timing
  budgets belong to the pytest-benchmark suite. Tests may still set their own deadline.
* Wall-clock perf budgets are wrapped in `perf_budget(...)`, which relaxes them in
  proportion to host contention (1-minute load average per CPU, clamped to 1..10). An
  idle machine or CI runner keeps the exact budget; `ARCHIGRAM_PERF_STRICT=1` always does.
"""

from __future__ import annotations

import functools
import os
from typing import TYPE_CHECKING

import typer.main
import typer.testing
from hypothesis import settings

if TYPE_CHECKING:
    import pytest

setattr(typer.testing, "_get_command", functools.cache(typer.main.get_command))  # noqa: B010

settings.register_profile("archigram", deadline=None)
settings.load_profile("archigram")

_MAX_PERF_BUDGET_SCALE = 10.0


def perf_load_scale() -> float:
    """Return how much slower than an idle machine wall-clock work is expected to run now."""
    if os.environ.get("ARCHIGRAM_PERF_STRICT") == "1":
        return 1.0
    try:
        load_1min = os.getloadavg()[0]
    except OSError:
        return 1.0
    per_cpu = load_1min / (os.cpu_count() or 1)
    return min(_MAX_PERF_BUDGET_SCALE, max(1.0, per_cpu))


def perf_budget(seconds: float) -> float:
    """Scale a wall-clock budget by the current host contention (see `perf_load_scale`)."""
    return seconds * perf_load_scale()


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """Say so (even under -q) when wall-clock budgets were relaxed for host load."""
    scale = perf_load_scale()
    if scale > 1.0:
        terminalreporter.write_line(
            f"archigram: perf budgets relaxed x{scale:.2f} for host load "
            "(set ARCHIGRAM_PERF_STRICT=1 for exact budgets)",
            yellow=True,
        )
