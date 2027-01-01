"""The limits of a manufacturer that no rule of a board stands for, measured on the board (issue 864).

Each check returns ``(verdict, detail)``: ``ok``, ``outside_fab_limits``, ``not_proven`` (something could not be read or
judged: never a pass) or ``not_published_by_fab``. Sizes and drills come from the raw tokens; the board size is also read
from KiCad's own plot of Edge.Cuts, and the two readings must agree.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from boardproof import kicad_cli, raw_geometry
from boardproof.manufacturing_profiles import jlcpcb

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


_PLOTS: dict[str, tuple[dict, list]] = {}  # by the content of the board and its project: the answers ask several times


def _content(pcb: Path) -> str:
    """What a plot depends on: the board's name (a text can show it) and the bytes of the board and its project."""
    digest = hashlib.sha256(pcb.name.encode("utf-8", "surrogateescape"))
    for file in (pcb, pcb.with_suffix(".kicad_pro")):
        digest.update(b"\0" + (file.read_bytes() if file.is_file() else b"-"))
    return digest.hexdigest()


def _plots(pcb: Path) -> tuple[dict, list[tuple[float, float]]]:
    """(mask openings by layer, outline centre points) from one ``kicad-cli`` plot of both mask layers and Edge.Cuts."""
    from boardproof import gerber_openings

    key = _content(pcb)
    if found := _PLOTS.get(key):
        return found
    centres: list[tuple[float, float]] = []
    plots = gerber_openings.read_openings(pcb, ("F.Mask", "B.Mask", "Edge.Cuts"), centres=centres)
    found = ({layer: plots[layer] for layer in ("F.Mask", "B.Mask")}, centres)
    if _content(pcb) == key:  # a board written while it was plotted is not kept
        for old in list(_PLOTS)[:-1]:
            _PLOTS.pop(old, None)
        _PLOTS[key] = found
    return found


def _plot_centres(pcb: Path) -> list[tuple[float, float]]:
    """Every point of the outline as KiCad plots it, without the pen width."""
    return _plots(pcb)[1]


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


# --------------------------------------------------------------------------- holes


def _child(node: Any, name: str) -> Any:
    """The direct child of this name, or None."""
    return next((c for c in node.children if not c.is_atom and c.name == name), None)


def _atoms(node: Any) -> list[str]:
    return [str(c.value) for c in node.children if c.is_atom]


def _drill(node: Any, what: str) -> tuple[float, float]:
    """(smaller, larger) side of the hole of a pad or via."""
    found = [c for c in node.children if not c.is_atom and c.name == "drill"]
    if len(found) != 1:
        raise _Unread(f"{what}: it has no single (drill ...)")
    words = _atoms(found[0])
    try:
        if words[:1] == ["oval"] and len(words) == 3:
            x, y = float(words[1]), float(words[2])
        elif len(words) == 1:
            x = y = float(words[0])
        else:
            raise ValueError
    except ValueError:
        raise _Unread(f"{what}: its drill cannot be read") from None
    if not 0 < min(x, y) <= max(x, y) < float("inf"):
        raise _Unread(f"{what}: its drill is not a size")
    return min(x, y), max(x, y)


def _extra_drilling(node: Any) -> bool:
    return any(not c.is_atom and c.name in ("backdrill", "tertiary_drill", "front_post_machining", "back_post_machining")
               for c in node.children)


def _pads(root: Any, kind: str):
    """(what, node) of every footprint pad of ``kind``."""
    for fp in (c for c in root.children if not c.is_atom and c.name == "footprint"):
        ref = raw_geometry.reference_of(fp) or "?"
        for pad in (c for c in fp.children if not c.is_atom and c.name == "pad"):
            words = _atoms(pad)
            if len(words) < 2 or words[1] not in ("thru_hole", "np_thru_hole", "smd", "connect"):
                raise _Unread(f"a pad of {ref} has no type that is read")
            if words[1] == kind:
                yield f"pad {words[0] or '(no number)'} of {ref}", pad


def _vias(root: Any) -> list[Any]:
    return [c for c in root.children if not c.is_atom and c.name == "via"]


def npth_drill(pcb: Path, root: Any, rules: Any) -> tuple[str, str]:
    limit = rules.min_npth_drill_mm
    if limit is None:
        return UNPUBLISHED, ""
    small = []
    for what, pad in _pads(root, "np_thru_hole"):
        low, _ = _drill(pad, what)
        if low < limit - _EPS:
            small.append(f"{what}: {low:g} mm")
    return (OUTSIDE, f"non-plated holes under {limit:g} mm: {_named(small)}") if small else (OK, "")


def _milled_along(low: float, high: float, rules: Any) -> bool:
    """Whether the fab's published slot figures cover a plated slot of ``low`` x ``high`` mm that is longer than the largest
    drill: made along its length with a drill of its width, so only the width is held to the drill range. It needs the
    published least width and the published length of at least twice the width; without figures nothing is covered."""
    ours = jlcpcb.JLCPCB_PROFILE.configs.get(rules.config_id) is rules  # another fab may use the same config_id
    width = jlcpcb.PLATED_SLOT_MIN_WIDTH_MM.get(rules.config_id) if ours else None
    return width is not None and low >= width - _EPS and high >= jlcpcb.PLATED_SLOT_MIN_LENGTH_PER_WIDTH * low - _EPS


def pth_drill_max(pcb: Path, root: Any, rules: Any) -> tuple[str, str]:
    limit = rules.max_pth_drill_mm
    if limit is None:
        return UNPUBLISHED, ""
    holes = list(_pads(root, "thru_hole")) + [("a via", v) for v in _vias(root)]
    large, unsure = [], []
    for what, node in holes:
        low, high = _drill(node, what)
        if low > limit + _EPS:
            large.append(f"{what}: {low:g} mm")
        elif high > limit + _EPS and not _milled_along(low, high, rules):
            unsure.append(f"{what}: a slot of {low:g} x {high:g} mm, longer than the largest drill")
        elif _extra_drilling(node):
            unsure.append(f"{what}: a second drill or counterbore is not measured")
    if large:
        return OUTSIDE, f"plated holes over {limit:g} mm: {_named(large)}"
    return (NOT_PROVEN, _named(unsure)) if unsure else (OK, "")


def via_hole_to_hole(pcb: Path, root: Any, rules: Any) -> tuple[str, str]:
    """Edge to edge between the holes of two vias, whatever their nets. Pad holes are the board's own rule's."""
    limit = rules.min_via_hole_to_hole_mm
    if limit is None:
        return UNPUBLISHED, ""
    holes = []
    for via in _vias(root):
        at = _child(via, "at")
        try:
            x, y = float(at.values[0]), float(at.values[1])
        except (AttributeError, IndexError, TypeError, ValueError):
            raise _Unread("a via has no readable (at ...)") from None
        holes.append((x, y, _drill(via, "a via")[1]))
    holes.sort()
    widest = max((d for _, _, d in holes), default=0.0)
    close = []
    for i, (x, y, d) in enumerate(holes):
        for u, v, e in holes[i + 1:]:
            if u - x > limit + widest:
                break
            apart = ((u - x) ** 2 + (v - y) ** 2) ** 0.5
            if apart < _EPS and abs(d - e) < _EPS:
                continue  # one hole, drilled once
            if apart - (d + e) / 2 < limit - _EPS:
                close.append(f"at ({x:g}, {y:g}) and ({u:g}, {v:g}): {apart - (d + e) / 2:.3f} mm")
    return (OUTSIDE, f"{len(close)} pair(s) of via holes closer than {limit:g} mm: {_named(close)}") if close else (OK, "")


def via_types(pcb: Path, root: Any, rules: Any) -> tuple[str, str]:
    """Blind, buried and micro vias: no profile records that the fab makes them, so any is not proven."""
    layers = raw_geometry.board_copper_layers(root)
    if not layers:
        raise _Unread("the board's copper layers could not be read")
    ends = {layers[0][0], layers[-1][0]}
    found: dict[str, int] = {}
    for via in _vias(root):
        words = [w for w in _atoms(via) if w in ("blind", "micro", "buried")]
        node = _child(via, "type")
        words += _atoms(node) if node is not None else []
        span = _child(via, "layers")
        if words:
            kind = words[0]
        elif span is None or {str(v) for v in span.values} != ends:
            kind = "not through the whole board"
        else:
            continue
        found[kind] = found.get(kind, 0) + 1
    if not found:
        return OK, ""
    counts = ", ".join(f"{n} {kind}" for kind, n in sorted(found.items()))
    return NOT_PROVEN, f"vias that do not go through the whole board ({counts}): the profile records no process for them, so ask the manufacturer for it before you order"


def mask_dam(pcb: Path, root: Any, rules: Any) -> tuple[str, str]:
    """Strips of solder mask narrower than the fab's bridge between two separate openings, on KiCad's own plot of F.Mask and
    B.Mask. Openings that run into each other leave no strip. Narrow places of the mask inside one connected opening are not
    judged: on KiCad's demo boards they were pointed tips and mask drawings (ticket 864)."""
    limit = rules.min_solder_mask_dam_mm
    if limit is None:
        return UNPUBLISHED, ""
    from . import eurocircuits_narrow as geometry

    found = []
    for layer, openings in _plots(pcb)[0].items():
        found += [f"{layer} at ({x:.3f}, {y:.3f}): {gap:.3f} mm"
                  for gap, (x, y) in geometry.part_gaps(openings, limit - geometry.TOL_MM) if gap > geometry.TOL_MM]
    return (OUTSIDE, f"{len(found)} strip(s) of solder mask under {limit:g} mm: {_named(found)}") if found else (OK, "")


CHECKS = {
    "board_size": board_size,
    "npth_drill": npth_drill,
    "pth_drill_max": pth_drill_max,
    "via_hole_to_hole": via_hole_to_hole,
    "via_types": via_types,
    "mask_dam": mask_dam,
}


def measure(pcb: Path, root: Any, rules: Any) -> dict[str, tuple[str, str]]:
    """{check: (verdict, detail)}. ``root``: the board's raw tree, None when the board could not be read."""
    out = {}
    for name, check in CHECKS.items():
        if root is None:
            out[name] = (NOT_PROVEN, "the board file could not be read")
            continue
        if any(not c.is_atom and c.name == "module" for c in root.children):  # KiCad loads and drills it; nothing here reads it
            out[name] = (NOT_PROVEN, "the board holds footprints in the old (module ...) form, which are not read: save it "
                                     "with a current KiCad")
            continue
        try:
            out[name] = check(Path(pcb), root, rules)
        except kicad_cli.UnsupportedKicadError as exc:  # issue 875: the one sentence, as every tool says it
            out[name] = (NOT_PROVEN, str(exc))
        except Exception as exc:  # noqa: BLE001 - whatever stops the reading, the limit is not proven
            out[name] = (NOT_PROVEN, f"{exc}" if isinstance(exc, ValueError) else f"{type(exc).__name__}: {exc}")
    return out
