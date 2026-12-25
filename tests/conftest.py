"""Shared pytest configuration for the fuzz and perf suites.

`typer.testing.CliRunner.invoke` rebuilds the whole Click command tree from the Typer
app on every call (signature and type-hint introspection of every command). That costs
~90ms per invocation versus ~4ms for the actual ArchiGram work, and Hypothesis
properties invoke the CLI dozens of times per test. The Typer apps are never mutated
after import, so the conversion is memoized once per app (Typer apps hash by identity).
"""

from __future__ import annotations

import functools

import typer.main
import typer.testing

setattr(typer.testing, "_get_command", functools.cache(typer.main.get_command))  # noqa: B010
