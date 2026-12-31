"""The limits of a manufacturer that no rule of a board stands for, measured on the board (issue 864).

Each check returns ``(verdict, detail)``: ``ok``, ``outside_fab_limits``, ``not_proven`` (something could not be read or
judged: never a pass) or ``not_published_by_fab``. Sizes and drills come from the raw tokens; the board size is also read
from KiCad's own plot of Edge.Cuts, and the two readings must agree.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from boardproof import raw_geometry

OK, OUTSIDE, NOT_PROVEN, UNPUBLISHED = "ok", "outside_fab_limits", "not_proven", "not_published_by_fab"
_EPS = 1e-6
_AGREE_MM = 0.01  # the two readings of the outline, plus 0.03 percent for arcs drawn as segments
_PLACES = 5


class _Unread(ValueError):
    pass


def _named(found: list[str]) -> str:
    more = f"; and {len(found) - _PLACES} more" if len(found) > _PLACES else ""
    return "; ".join(found[:_PLACES]) + more


# --------------------------------------------------------------------------- board size


def _plot_centres(pcb: Path) -> list[tuple[float, float]]:
    """Every point of the outline as KiCad plots it, without the pen width."""
    import shutil
    import tempfile

    from boardproof import gerber_openings, kicad_cli

    with tempfile.TemporaryDirectory(prefix="boardproof-outline-") as scratch:
        board = Path(scratch) / "board" / pcb.name
        board.parent.mkdir()
        for file in (pcb, pcb.with_suffix(".kicad_pro")):
            if file.is_file():
                shutil.copyfile(file, board.parent / file.name)
        files = kicad_cli.export_gerber_layers(board, Path(scratch) / "plots", ("Edge.Cuts",))
        centres: list[tuple[float, float]] = []
        gerber_openings.parse(files["Edge.Cuts"].read_text(encoding="utf-8"), centres=centres)
    return centres


def board_size(pcb: Path, root: Any, rules: Any) -> tuple[str, str]:
    """Width and height in either orientation. A board outline with several separate pieces is held to the smallest size
    piece by piece."""
    from shapely.geometry import MultiPoint

    from boardproof import copper_edge  # lazy: it imports checkpoint, which imports verify_board

    lows = [v for v in (rules.min_board_width_mm, rules.min_board_height_mm) if v is not None]
    highs = [v for v in (rules.max_board_width_mm, rules.max_board_height_mm) if v is not None]
    if len(lows) != 2 and len(highs) != 2:
        return UNPUBLISHED, ""
    area = copper_edge._board_area(root)  # raises for an outline that is open or cannot be read
    outline = raw_geometry.read_board_outline(root)
    raw = outline.bbox_mm
    centres = _plot_centres(pcb)
    if not centres or raw is None:
        raise _Unread("KiCad plots no board outline")
    xs, ys = [x for x, _ in centres], [y for _, y in centres]
    plot = (min(xs), min(ys), max(xs), max(ys))
    allowed = _AGREE_MM + 0.0003 * max(raw[2] - raw[0], raw[3] - raw[1])
    if any(abs(a - b) > allowed for a, b in zip(raw, plot, strict=True)):
        raise _Unread(f"KiCad's plot of the outline ({plot[2] - plot[0]:.3f} x {plot[3] - plot[1]:.3f} mm) and the outline "
                      f"in the file ({raw[2] - raw[0]:.3f} x {raw[3] - raw[1]:.3f} mm) differ")

    def sides(shape: Any) -> tuple[float, float]:
        corners = list(shape.minimum_rotated_rectangle.exterior.coords)
        a, b = (((corners[i][0] - corners[i + 1][0]) ** 2 + (corners[i][1] - corners[i + 1][1]) ** 2) ** 0.5 for i in (0, 1))
        return min(a, b), max(a, b)

    boxed = tuple(sorted((raw[2] - raw[0], raw[3] - raw[1])))
    turned = sides(MultiPoint(centres))
    said = f"{raw[2] - raw[0]:.3f} x {raw[3] - raw[1]:.3f} mm"
    wrong = []
    if len(highs) == 2:
        limit = sorted(highs, reverse=False)
        if all(any(s > m + _AGREE_MM for s, m in zip(box, limit, strict=True)) for box in (boxed, turned)):
            wrong.append(f"{said} is larger than {rules.max_board_width_mm:g} x {rules.max_board_height_mm:g} mm")
    if len(lows) == 2:
        for piece in getattr(area, "geoms", [area]):
            short, long = sides(piece)
            if any(s < m - _AGREE_MM for s, m in zip((short, long), sorted(lows), strict=True)):
                wrong.append(f"a board piece of {short:.3f} x {long:.3f} mm is smaller than "
                             f"{rules.min_board_width_mm:g} x {rules.min_board_height_mm:g} mm")
    if wrong:
        return OUTSIDE, _named(wrong)
    if len(lows) != 2 or len(highs) != 2:
        return UNPUBLISHED, f"{said}; only one of the two sizes is published"
    return OK, said


CHECKS = {
    "board_size": board_size,
}


def measure(pcb: Path, root: Any, rules: Any) -> dict[str, tuple[str, str]]:
    """{check: (verdict, detail)}. ``root``: the board's raw tree, None when the board could not be read."""
    out = {}
    for name, check in CHECKS.items():
        if root is None:
            out[name] = (NOT_PROVEN, "the board file could not be read")
            continue
        try:
            out[name] = check(Path(pcb), root, rules)
        except Exception as exc:  # noqa: BLE001 - whatever stops the reading, the limit is not proven
            out[name] = (NOT_PROVEN, f"{exc}" if isinstance(exc, ValueError) else f"{type(exc).__name__}: {exc}")
    return out
