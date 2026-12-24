"""A few cases of a parametrize table that other code still uses whole, or that is computed (issue 650)."""

from __future__ import annotations

from collections.abc import Iterable


def pick(table: Iterable, *cases: int) -> list:
    """The cases of ``table`` at these positions, in the table's order. A position that is gone is an error."""
    rows = list(table)
    return [rows[case] for case in cases]
