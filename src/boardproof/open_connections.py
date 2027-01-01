"""The open connections of a board as straight lines, to draw them (issue 925). Read-only, not a gate.

They are KiCad's: one ``kicad-cli`` DRC with refilled zones on a scratch copy of the project, so a connection that a track
or a pour already makes has no line. A line over the pads of a net whatever is routed, for judging a placement,
is not this.
"""

from __future__ import annotations

from pathlib import Path

from boardproof import drc_limits, kicad_cli, rule_files

Point = tuple[float, float]


def lines(path: Path) -> tuple[list[tuple[Point, Point]], str | None]:
    """The open links of the board as one ``kicad-cli`` DRC with refilled zones reports them on a scratch copy, as pairs of
    page points, and why they may not be all of them (None: they are)."""
    from boardproof.verify_board import _graded_copy  # the gate's copy of the project

    data, why = rule_files.load_applied(path.with_suffix(".kicad_pro"))
    if data is None:
        return [], f"the project is not applied, so the fills cannot be judged: {why}"
    try:
        with _graded_copy(path) as scratch:
            kicad_cli.ensure_kicad_cli_on_path()
            report = kicad_cli.run_drc(scratch, refill_zones=True)
        entries, ignored = report["unconnected_items"], {str(c["key"]) for c in report["ignored_checks"]}
        if report["coordinate_units"] != "mm" or not isinstance(entries, list):
            return [], "the DRC report is not one that is read"
    except Exception as exc:  # noqa: BLE001 - unchecked is never "nothing open"
        return [], f"the DRC did not run: {type(exc).__name__}: {exc}"
    if "unconnected_items" in ignored:
        return [], "the project ignores the check unconnected_items, so KiCad names no open connection"
    links: list[tuple[Point, Point]] = []
    for entry in entries:
        try:
            ends = [(float(item["pos"]["x"]), float(item["pos"]["y"])) for item in entry["items"]]
            links.append((ends[0], ends[1]))
        except (KeyError, IndexError, TypeError, ValueError):
            pass
    if len(entries) >= drc_limits.list_limit("unconnected_items"):
        return links, f"KiCad cuts its list at {len(entries)} open connections: there may be more"
    if len(links) != len(entries):
        return links, f"{len(entries) - len(links)} open connection(s) of KiCad's report have no two places"
    return links, None
