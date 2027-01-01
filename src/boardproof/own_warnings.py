"""Boardproof's own warnings about a board, shown by ``verify_board`` beside the verdict (issue 780).

They are never an input of the verdict: ``verify_board`` attaches the section after it is decided. One row of
``KINDS`` per kind of warning; a reader takes the ``_Board`` and returns ``(places, unproven)`` or raises. What
cannot be read is said as ``not_read`` or ``partly_read``, never as an empty list, and nothing here raises.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, NamedTuple

from boardproof import write_layer

KEY = "boardproof_warnings"
FIRST_PLACES = 5
# The further kinds (``own_checks``) that are one short line in the standard answer: most of their places are no fault a
# designer would act on (measured, issue 848). The places come with detail=true and stand in the owner's report as before.
ONE_LINE = frozenset({"ground_copper_path", "cut_off_zone_area", "default_class_power_net", "testpoint_distance",
                      "passive_distance"})
NOTE = "Warnings of Boardproof's own checks. They do not affect the verdict, and none of them is one of KiCad's warnings."


class _Board:
    """What the readers share: each thing is read once, and a failure is raised again to the next reader."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._plan: dict | BaseException | None = None

    def cleanup_plan(self) -> dict:
        if self._plan is None:
            try:
                from boardproof import track_merge  # lazy: it imports checkpoint, which imports verify_board

                self._plan = track_merge._plan(write_layer.load(self.path))  # noqa: SLF001 - the one definition of both kinds
            except Exception as exc:  # noqa: BLE001 - kept for every kind that needs it
                self._plan = exc
        if isinstance(self._plan, BaseException):
            raise self._plan
        return self._plan


def _collinear_joints(board: _Board) -> tuple[list[dict], list[dict]]:
    from boardproof.track_merge import place

    joints = sorted(board.cleanup_plan()["joints"], key=lambda j: (j["net"], j["layer"], j["at"]))
    return ([place(j) for j in joints if j["proven"]], [place(j) for j in joints if not j["proven"]])


def _duplicate_tracks(board: _Board) -> tuple[list[dict], list[dict]]:
    plan = board.cleanup_plan()
    rows = sorted(plan["duplicates"] + plan["fixed_duplicates"], key=lambda d: (d["net"], d["layer"], d["uuid"]))
    return [{"net": d["net"], "layer": d["layer"], "at": d["start"], "to": d["end"], "uuids": [d["uuid"], d["kept"]],
             **({"not_merged": d["not_merged"]} if "not_merged" in d else {})} for d in rows], []


def _misplaced_zones(board: _Board) -> tuple[list[dict], list[dict]]:
    from boardproof import footprint_page_form  # lazy: it is used by the modules that import verify_board

    found = footprint_page_form.check_board(write_layer.load(board.path), board.path.parent)
    places = [{**row, "where": f"{row['reference']} ({row['footprint']}): {row['reason']}"} for row in found["findings"]]
    return places, found["not_checked"]


MISPLACED_ZONE = "footprint_zone_against_library"
# why a kind is partly_read; the default is the one of the two track kinds
_UNPROVEN_REASON = {MISPLACED_ZONE: "the parts in unproven were not checked"}


class Kind(NamedTuple):
    name: str
    tool: str
    reader: Callable[[_Board], tuple[list[dict], list[dict]]]
    consequence: str | None  # for the owner, before ordering (``owner_report``); None: only cosmetic


KINDS: tuple[Kind, ...] = (
    Kind("collinear_joint", "propose_track_cleanup", _collinear_joints, None),
    Kind("duplicate_track", "propose_track_cleanup", _duplicate_tracks, None),
    # issue 939: "the tool" is verify_board itself, no other one lists these places
    Kind(MISPLACED_ZONE, "verify_board", _misplaced_zones,
         "a part's keepout or zone is not where its library footprint puts it, so it may not protect what it should"),
)


def _row(board: _Board, kind: str, tool: str, reader: Callable, _consequence: str | None) -> dict:
    try:
        places, unproven = reader(board)
    except Exception as exc:  # noqa: BLE001 - said as not read, never as none and never at the cost of the verdict
        return {"kind": kind, "status": "not_read", "reason": f"{type(exc).__name__}: {exc}"[:500], "tool": tool}
    if not unproven:
        return {"kind": kind, "status": "read", "count": len(places), "places": places, "tool": tool}
    shown = {"count": len(places), "places": places} if places else {}
    return {"kind": kind, "status": "partly_read", **shown, "unproven": unproven,
            "reason": _UNPROVEN_REASON.get(kind, "a pad whose copper cannot be judged may cover the place(s) in unproven"), "tool": tool}


def read(pcb_path: str | Path) -> dict[str, Any]:
    """The section ``boardproof_warnings`` of the board file."""
    board = _Board(Path(pcb_path))
    rows = [_row(board, *kind) for kind in KINDS]
    statuses = {r["status"] for r in rows}
    status = statuses.pop() if len(statuses) == 1 else "partly_read"
    count = sum(r.get("count", 0) for r in rows)
    return {"status": status, **({"count": count} if count or status == "read" else {}), "kinds": rows, "note": NOTE}


def shorten(section: dict, *, lines: bool = True) -> dict:
    """The section of the short answer: no places for the kinds of ``ONE_LINE``, the first places of every other kind with the
    number left out. Status, count and reason stay as they are. ``lines=False``: for detail=true over the size limit, where
    the kinds of ``ONE_LINE`` show their first places as the others do, as long as the answer has room."""
    kinds = []
    for row in section["kinds"]:
        row = dict(row)
        if lines and row["kind"] in ONE_LINE:
            row.pop("places", None)
            if unproven := row.pop("unproven", None):
                row["unproven_count"] = len(unproven)
        for name in ("places", "unproven"):
            if len(row.get(name, [])) > FIRST_PLACES:
                row[f"{name}_left_out"] = len(row[name]) - FIRST_PLACES
                row[name] = row[name][:FIRST_PLACES]
        kinds.append(row)
    return {**section, "kinds": kinds}
