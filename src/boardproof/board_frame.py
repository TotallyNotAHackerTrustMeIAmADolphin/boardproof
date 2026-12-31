"""The frame fields of an answer that carries positions, with one owner (ticket 876, design A).

An origin is given only where the raw outline gives it exactly. Where it does not, ``origin_mm`` is null,
``origin_problem`` says why and ``frame`` claims nothing about how a position relates to the page.
"""
from __future__ import annotations

from typing import Any

PAGE = "page"  # the positions are the file's own page coordinates
LOCATION = "board-local: a finding's location is page minus origin_mm; a position_mm is in page coordinates"
UNKNOWN = "origin not known: do not convert these positions or pass them to a board-local tool"


def _origin(root: Any) -> tuple[list[float] | None, str | None]:
    from boardproof.toolsets import placement  # lazy: the toolsets import this module's users

    if root is None:
        return None, "the outline origin is not read from a live board"
    try:
        found, problem = placement._outline_frame(root)
    except Exception as exc:  # noqa: BLE001 - unknown is None, never a guessed origin
        return None, str(exc) or type(exc).__name__
    return (None, problem) if problem else (found["origin_mm"], None)


def fields(root: Any, proven: str) -> dict:
    """``frame`` and ``origin_mm`` for a board's raw tree (None: a live board); ``proven`` is the frame where the origin is
    known exactly."""
    origin, problem = _origin(root)
    if problem is not None:
        return {"frame": UNKNOWN, "origin_mm": None, "origin_problem": problem}
    return {"frame": proven, "origin_mm": origin}


def row_positions(at_page: Any, origin: list[float] | None) -> dict:
    """The two positions of a footprint row: ``at_page_mm`` as in the file, ``at_local_mm`` what place_footprints takes as
    x, y. ``origin`` is the ``origin_mm`` of ``fields``; None where a position is not known."""
    if at_page is None or None in at_page:
        return {"at_page_mm": None, "at_local_mm": None}
    local = None if origin is None else [round(at_page[0] - origin[0], 6) + 0.0, round(at_page[1] - origin[1], 6) + 0.0]
    return {"at_page_mm": [at_page[0], at_page[1]], "at_local_mm": local}
