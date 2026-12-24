"""How many findings KiCad's DRC lists (issue 574). The one definition of the limits; imports nothing of this project, because the
acceptance gate reads it too.

KiCad stops reporting at these counts per violation code, silently (drc_engine.cpp): a list this long means "at least this
many", and which ones it holds can change with the board. ``drc_compare.refuse_cut_lists`` is the check of a tool that compares two runs.
"""

from __future__ import annotations

from collections import Counter

_LIMIT = 199
_LIMIT_CLEARANCE_AND_UNCONNECTED = 499


def list_limit(kind: str) -> int:
    """How many findings of ``kind`` (a violation type, or ``unconnected_items``) KiCad lists at most."""
    return _LIMIT_CLEARANCE_AND_UNCONNECTED if kind in ("clearance", "unconnected_items") else _LIMIT


def counts_of(report: dict) -> Counter:
    counts = Counter(v.get("type", "?") for v in [*report.get("violations", []), *report.get("schematic_parity", [])])
    counts["unconnected_items"] = len(report.get("unconnected_items", []))
    return counts


def truncated_codes(report: dict) -> list[str]:
    """Every kind whose list is at its limit, whatever its severity."""
    return [kind for kind, count in counts_of(report).items() if count >= list_limit(kind)]
