"""Put a grid of thermal vias into an exposed pad of a library footprint (propose/confirm; GitHub issue 467).

The vias become plated pads of the footprint with the pad's own number, so the library knows them and an update keeps
them. The pad copper stays whole. Two layouts:

The pad's existing mask opening, as KiCad plots it, is the solder area and is never enlarged (a footprint can open less mask than it has copper).

* ``covered``: the mask opening is split into windows and every via column lies in a covered strip between two windows, for
  a fab process without via filling: no hole is open under solder.
* ``open``: the mask opening stays whole and only the paste is split, so that no paste lies over a hole. Solder can still
  run into the holes; the check goes on reporting them.

No copper is put on the back: a back patch once shorted a track under the part. The heat needs a zone there.

Only the library footprint changes, in a new project revision (``checkpoint.build_revision``). The placed copies follow with
propose_library_footprint_update on that revision. The self-check reloads the footprint, demands that only the planned pads
changed, then plots it with kicad-cli on a scratch board that has this board's own setup, compares the mask opening with the
old one and runs
``pad_vias.check_vias_in_pads`` on it: the holes must be as covered as planned, in KiCad's plot and not only on paper.
"""

from __future__ import annotations

import hashlib
import math
import tempfile
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

from boardproof import checkpoint, footprint_courtyard, gerber_openings, pad_vias, raw_geometry, spec_check, write_layer
from boardproof.courtyard_rewrite import _library_as_kicad_reads
from boardproof.write_layer import SExp, number, string, symbol

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the project or a library footprint changed since the proposal was made: re-run propose_thermal_via_pads"
_KEPT = "nothing was written and the revision_token is still valid"
_MAX_COPY_BYTES = 512 * 1024 * 1024
MIN_COVER_MM = pad_vias.MIN_COVER_MM
MIN_WINDOW_MM = 0.25  # a narrower mask or paste window is not made
MAX_VIAS = 400
_FIT_MM = 0.01  # how far the plotted opening may differ from a rectangle with rounded corners
_AT = 100  # where the scratch board places the footprint, both axes, mm
_APERTURES = {"F.Mask", "F.Paste"}
_REQUIRED = {"footprint", "pad", "drill_mm", "diameter_mm"}
_OPTIONAL = {
    "pitch_mm", "count", "edge_clearance_mm", "layout", "strip_mm", "paste_coverage_pct", "back_mask", "replace_existing_vias",
}

PAD_SENTENCE = (
    "Only the library footprint changes: the vias are added as plated pads with the pad's number, the pad copper stays whole, the "
    "pad's mask and paste openings are replaced by windows, and no back copper is added (the heat needs a zone there; a back patch "
    "can short tracks under the part). Other pads, graphics and the placed copies stay as they are: run "
    "propose_library_footprint_update on the new revision afterwards, then check_vias_in_pads."
)


class _Refuse(Exception):
    """This pad is not changed; the message says why."""


def _finite(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _pair(value: Any, name: str, whole: bool = False) -> tuple[float, float]:
    values = value if isinstance(value, list) else [value, value]
    good = len(values) == 2 and all((type(v) is int if whole else _finite(v)) and v > 0 for v in values)
    if not good:
        raise _Refuse(f"{name} must be a {'whole ' if whole else ''}number above 0, or a list of two [x, y]")
    return values[0], values[1]


def _spec(raw: Any) -> dict:
    """The checked request for one pad, with defaults filled in."""
    if not isinstance(raw, dict) or not _REQUIRED <= set(raw) or set(raw) - _REQUIRED - _OPTIONAL:
        raise _Refuse(f"each entry needs {sorted(_REQUIRED)} and takes {sorted(_OPTIONAL)}{spec_check.hint(raw, _REQUIRED | _OPTIONAL)}")
    if not all(isinstance(raw[k], str) and raw[k] for k in ("footprint", "pad")):
        raise _Refuse("footprint and pad must be non-empty strings")
    drill, diameter = raw["drill_mm"], raw["diameter_mm"]
    if not (_finite(drill) and _finite(diameter) and 0 < drill < diameter):
        raise _Refuse("drill_mm must be above 0 and below diameter_mm")
    if ("pitch_mm" in raw) == ("count" in raw):
        raise _Refuse("give exactly one of pitch_mm and count")
    edge = raw.get("edge_clearance_mm", 0.1)
    if not _finite(edge) or edge < 0:
        raise _Refuse("edge_clearance_mm must be at least 0")
    layout, back = raw.get("layout", "covered"), raw.get("back_mask", "covered")
    if layout not in ("covered", "open") or back not in ("covered", "open"):
        raise _Refuse("layout and back_mask are each 'covered' or 'open'")
    strip = raw.get("strip_mm", round(drill + 0.3, 6))
    if not _finite(strip) or (strip - drill) / 2 < MIN_COVER_MM - 1e-9:
        raise _Refuse(f"strip_mm must leave at least {MIN_COVER_MM} mm on each side of the {drill} mm hole")
    coverage = raw.get("paste_coverage_pct")
    if coverage is not None and not (_finite(coverage) and 0 < coverage <= 100):
        raise _Refuse("paste_coverage_pct must be above 0 and at most 100")
    replace = raw.get("replace_existing_vias", False)
    if not isinstance(replace, bool):
        raise _Refuse("replace_existing_vias must be true or false")
    return {
        "footprint": raw["footprint"], "pad": raw["pad"], "drill": float(drill), "diameter": float(diameter), "edge": float(edge),
        "pitch": _pair(raw["pitch_mm"], "pitch_mm") if "pitch_mm" in raw else None,
        "count": _pair(raw["count"], "count", whole=True) if "count" in raw else None,
        "layout": layout, "back": back, "strip": float(strip), "coverage": coverage, "replace": replace,
    }  # fmt: skip


def _axis(length: float, spec: dict, k: int) -> list[float]:
    """Via centres along one pad axis, centred on the pad."""
    room = length - 2 * spec["edge"] - spec["diameter"]
    if room < -1e-9:
        raise _Refuse(f"a {spec['diameter']} mm via with {spec['edge']} mm to the edge does not fit the {length} mm side")
    if spec["count"] is not None:
        n = spec["count"][k]
        pitch = room / (n - 1) if n > 1 else 0.0
    else:
        pitch = spec["pitch"][k]
        n = math.floor(room / pitch + 1e-9) + 1
    if n > 1 and pitch < spec["diameter"] - 1e-9:
        raise _Refuse(f"a pitch of {round(pitch, 4)} mm is below the via diameter: the vias would overlap")
    if n > MAX_VIAS:
        raise _Refuse(f"more than {MAX_VIAS} vias")
    return [round((i - (n - 1) / 2) * pitch, 6) for i in range(int(n))]


def _between(low: float, high: float, centres: list[float], strip: float) -> list[tuple[float, float]]:
    """The free intervals of [low, high] beside strips of width ``strip`` at ``centres``. A gap between two strips
    that is too narrow for a window refuses; a narrow rest at the edge is left covered."""
    edges = [-math.inf, *(e for c in centres for e in (c - strip / 2, c + strip / 2)), math.inf]
    out = []
    for k, (start, end) in enumerate(zip(edges[::2], edges[1::2], strict=True)):
        a, b = max(start, low), min(end, high)
        if b - a >= MIN_WINDOW_MM - 1e-9:
            out.append((a, b))
        elif 0 < k < len(centres) and low <= start and end <= high:
            raise _Refuse(f"only {round(b - a, 3)} mm is left between two via strips, a window needs {MIN_WINDOW_MM}: use a larger pitch")
    return out


def _layout(size: tuple[float, float], area: tuple[float, float, float, float], spec: dict) -> dict:
    """Vias and windows in the pad's own frame (centre, x right, y down). ``area`` is the solder area (left, top, right, bottom)."""
    w, h = size
    left, top, right, bottom = area
    xs, ys = _axis(w, spec, 0), _axis(h, spec, 1)
    if len(xs) * len(ys) > MAX_VIAS:
        raise _Refuse(f"{len(xs) * len(ys)} vias: at most {MAX_VIAS}")
    columns = _between(left, right, xs, spec["strip"])
    rows = [(top, bottom)] if spec["layout"] == "covered" else _between(top, bottom, ys, spec["strip"])
    windows = [(a, c, b, d) for a, b in columns for c, d in rows]
    free = sum((b - a) * (d - c) for a, c, b, d in windows)
    if not windows or free <= 0:
        raise _Refuse("no window for solder is left beside the vias: use fewer vias or a narrower strip")
    paste = windows
    if spec["coverage"] is not None:
        solder = (right - left) * (bottom - top)
        target = spec["coverage"] / 100 * solder
        if target > free + 1e-9:
            raise _Refuse(f"paste_coverage_pct {spec['coverage']} is not possible: the windows are {round(100 * free / solder, 1)} percent of the solder area")
        k = math.sqrt(target / free)
        paste = [((a + b - (b - a) * k) / 2, (c + d - (d - c) * k) / 2, (a + b + (b - a) * k) / 2, (c + d + (d - c) * k) / 2)
                 for a, c, b, d in windows]
        if min(min(b - a, d - c) for a, c, b, d in paste) < MIN_WINDOW_MM - 1e-9:
            raise _Refuse(f"paste_coverage_pct {spec['coverage']} makes paste windows narrower than {MIN_WINDOW_MM} mm")
    vias = [(x, y) for x in xs for y in ys]
    opened = 0
    if spec["layout"] == "open":
        r = spec["drill"] / 2
        for x, y in vias:
            depth = min(x - left, right - x, y - top, bottom - y)
            if depth >= r + 0.001:
                opened += 1
            elif math.hypot(max(left - x, 0, x - right), max(top - y, 0, y - bottom)) < r + MIN_COVER_MM:
                raise _Refuse("a hole would lie on the edge of the mask opening: use another pitch, count or edge_clearance_mm")
    return {"vias": vias, "open": opened, "columns": len(xs), "rows": len(ys),
            "pitch": [round(v[1] - v[0], 4) if len(v) > 1 else None for v in (xs, ys)],
            "mask": windows if spec["layout"] == "covered" else [area], "paste": paste}


def _unread_form(node: Any) -> str | None:
    """Why this pad's copper or opening is not proven to be its plain ``(at)`` and ``(size)``, all that ``_rectangle`` reads, or None.
    ``footprint_courtyard`` also measures the three forms refused first (issue 543); this tool does not."""
    drill, delta, size = node.find("drill"), node.find("rect_delta"), node.find("size")
    offset = None if drill is None else drill.find("offset")
    if offset is not None and any(raw_geometry.num(v, "(offset)") != 0 for v in offset.values):
        return "a drill offset"
    if delta is not None and any(raw_geometry.num(v, "(rect_delta)") != 0 for v in delta.values):
        return "a rect_delta"
    shape, options = str(node.children[2].value), node.find("options")
    anchor = None if options is None else options.find("anchor")
    round_part = shape == "circle" or (shape == "custom" and (anchor is None or anchor.get_string(0) != "rect"))  # round is the default
    if round_part and size is not None and len(set(size.values)) > 1:
        return "a round shape with unequal sizes"  # KiCad draws the diameter size x
    try:
        footprint_courtyard._copper_box(node, 0.0)
    except raw_geometry.RawGeometryError as exc:
        return str(exc)
    return None


def _target(root: Any, name: str) -> tuple[Any, raw_geometry.PadGeometry]:
    """The largest front SMD pad with this number, proven to be a rectangle this tool can divide."""
    found = []
    for node in root.children:
        if node.is_atom or node.name != "pad" or str(node.get_string(0)) != name or str(node.children[1].value) != "smd":
            continue
        layers = set(raw_geometry._strings(node, "layers"))
        if "F.Cu" in layers:
            pad = raw_geometry.read_pad(node, (0.0, 0.0), 0.0, "footprint", None)
            found.append((pad.size_mm[0] * pad.size_mm[1], node, pad))
    if not found:
        raise _Refuse(f"no front SMD pad {name}")
    found.sort(key=lambda f: -f[0])
    if len(found) > 1 and found[1][0] > 0.5 * found[0][0]:
        raise _Refuse(f"pad {name} is made of several pads of similar size: which one is the exposed pad is not clear")
    _area, node, pad = found[0]
    if pad.shape not in ("rect", "roundrect") or pad.chamfered or pad.stack_mode != "normal" or (why := _unread_form(node)):
        raise _Refuse(f"pad {name} is not a plain rect or roundrect pad" + (f" ({why})" if pad.shape in ("rect", "roundrect") and not pad.chamfered and pad.stack_mode == "normal" else ""))
    return node, pad


def _aperture_only(node: Any) -> bool:
    if node.is_atom or node.name != "pad" or str(node.children[1].value) in ("thru_hole", "np_thru_hole"):
        return False  # a hole is no window: KiCad gives a plated one copper on every layer, whatever its layers say
    layers = set(raw_geometry._strings(node, "layers"))
    return bool(layers) and layers <= _APERTURES


def _rectangle(pad: raw_geometry.PadGeometry) -> Any:
    from shapely.geometry import Polygon

    w, h = pad.size_mm
    return Polygon([raw_geometry.place(pad.at_mm, pad.angle_deg, p) for p in ((-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2))])


def _bounding(node: Any, pad: raw_geometry.PadGeometry) -> Any:
    """An area that holds the pad for certain; refuses a form that is not proven."""
    if why := _unread_form(node):
        raise _Refuse(f"a pad on the mask or paste layer has {why}")
    if pad.custom_box is not None:
        raise _Refuse("a custom pad on the mask or paste layer is not measured")
    return _rectangle(pad)


def _existing(root: Any, target: Any, pad: raw_geometry.PadGeometry, spec: dict) -> list[Any]:
    """The pad nodes the new layout replaces: windows inside the pad and, when asked for, its vias."""
    area = _rectangle(pad)
    remove, vias = [], 0
    for node in root.children:
        if node.is_atom or node is target:
            continue
        if node.name != "pad":
            layer = node.find("layer")
            if layer is not None and layer.values and str(layer.values[0]) in _APERTURES:
                raise _Refuse(f"the footprint has a {node.name} on {layer.values[0]}: whether it opens the pad is not measured")
            continue
        other = raw_geometry.read_pad(node, (0.0, 0.0), 0.0, "footprint", None)
        if _aperture_only(node):
            shape = _bounding(node, other)
            if not shape.intersects(area) or shape.intersection(area).area < 1e-9:
                continue
            if not area.buffer(0.2).contains(shape):
                raise _Refuse("a mask or paste window reaches from this pad over its edge: it is not replaced")
            remove.append(node)
        elif other.kind in ("thru_hole", "np_thru_hole"):
            if pad_vias._pad_hole(node, other).intersection(area).area < 1e-9:
                continue
            if other.number != spec["pad"] or other.kind != "thru_hole":
                raise _Refuse(f"a hole of pad {other.number or '(unnumbered)'} lies in the pad: it is not replaced")
            vias += 1
            remove.append(node)
    if vias and not spec["replace"]:
        raise _Refuse(f"the pad already has {vias} plated holes: pass replace_existing_vias true to replace them")
    return remove


def _scratch_board(pcb: Path, footprint: Any, target: Path) -> None:
    """``target``: a board with this footprint alone, placed at (100, 100) as U1, and the project board's own setup."""
    board = write_layer.load(pcb)
    keep = {"version", "generator", "generator_version", "general", "paper", "layers", "setup", "net"}
    board.children[:] = [c for c in board.children if c.name in keep]
    items = [c for c in footprint.children if c.is_atom or c.name not in ("version", "generator", "generator_version", "property")]
    items.insert(1, _node("at", number(_AT), number(_AT)))
    items.insert(2, _node(
        "property", string("Reference"), string("U1"), _node("at", number(0), number(0), number(0)), _node("layer", string("F.Fab")),
    ))  # fmt: skip
    board.append(_node("footprint", *items))
    write_layer.save(board, target)


def _plotted(pcb: Path, footprint: Any, pad: raw_geometry.PadGeometry) -> tuple[dict, Any]:
    """What KiCad makes of this footprint alone: the report of check_vias_in_pads, and the mask opening over the pad's copper
    in the pad's own frame, as plotted, so that margins of the pad, the footprint and the board all count."""
    from shapely.affinity import rotate, translate
    from shapely.geometry import box

    with tempfile.TemporaryDirectory(prefix="boardproof_thermal_") as scratch:
        alone = Path(scratch) / "alone.kicad_pcb"
        _scratch_board(pcb, footprint, alone)
        report = pad_vias.check_vias_in_pads(alone, detail=True)
        mask = gerber_openings.read_openings(alone)["F.Mask"]
    # KiCad turns counter-clockwise on a y-down page, so turning back is a positive angle for shapely
    local = rotate(translate(mask, -_AT - pad.at_mm[0], -_AT - pad.at_mm[1]), pad.angle_deg, origin=(0, 0))
    w, h = pad.size_mm
    radius = min(max(pad.rratio, 0.0), 0.5) * min(w, h) if pad.shape == "roundrect" else 0.0
    copper = box(-w / 2 + radius, -h / 2 + radius, w / 2 - radius, h / 2 - radius)
    return report, local.intersection(copper.buffer(radius, quad_segs=32) if radius else copper)


def _solder_area(opening: Any) -> tuple[float, float, float, float]:
    """The pad's plotted mask opening, which must be one rectangle; with rounded corners, the rectangle inside them.
    Several windows are refused: they do not say how large the opening once was."""
    from shapely.geometry import box

    if opening.area < 1e-6:
        raise _Refuse("the pad has no mask opening: it is not a soldered pad")
    left, top, right, bottom = opening.bounds
    width, height = right - left, bottom - top
    # what a rounded rectangle lacks of its bounding box gives its corner radius; the opening must then be that shape
    radius = math.sqrt(max(width * height - opening.area, 0.0) / (4 - math.pi))
    radius = min(radius, width / 2 - 1e-6, height / 2 - 1e-6) if radius > _FIT_MM else 0.0  # below: the plot's rounding
    shape = box(left + radius, top + radius, right - radius, bottom - radius).buffer(radius, quad_segs=32)
    if not opening.buffer(_FIT_MM).contains(shape):  # one direction is enough: both have the same area
        raise _Refuse("the pad's mask opening is not one rectangle, so it is not divided again: start from the original footprint")
    inset = radius * (1 - math.sqrt(0.5))
    return tuple(round(v, 4) for v in (left + inset, top + inset, right - inset, bottom - inset))


def _node(name: str, *values: Any) -> SExp:
    return SExp.list(name, *values)


def _new_pad(num: str, kind: str, shape: str, at: tuple[float, float], angle: float, size: tuple[float, float], layers: list[str],
             *extra: SExp) -> SExp:
    where = [number(round(at[0], 6)), number(round(at[1], 6))] + ([number(angle)] if angle else [])
    return _node(
        "pad", string(num), symbol(kind), symbol(shape), _node("at", *where),
        _node("size", number(round(size[0], 6)), number(round(size[1], 6))), *extra[:1], _node("layers", *(string(v) for v in layers)),
        *extra[1:], _node("uuid", string(str(uuid.uuid4()))),
    )  # fmt: skip


def _build(pad: raw_geometry.PadGeometry, plan: dict, spec: dict) -> list[SExp]:
    def rect(window: tuple[float, float, float, float], layers: list[str]) -> SExp:
        a, c, b, d = window
        at = raw_geometry.place(pad.at_mm, pad.angle_deg, ((a + b) / 2, (c + d) / 2))
        # KiCad applies no mask or paste margin to a pad without copper, so the board's margins do not widen a window
        return _new_pad("", "smd", "rect", at, pad.angle_deg, (b - a, d - c), layers)

    if plan["mask"] == plan["paste"]:
        out = [rect(w, ["F.Mask", "F.Paste"]) for w in plan["mask"]]
    else:
        out = [rect(w, ["F.Mask"]) for w in plan["mask"]] + [rect(w, ["F.Paste"]) for w in plan["paste"]]
    layers = ["*.Cu"] + (["B.Mask"] if spec["back"] == "open" else [])
    for x, y in plan["vias"]:
        at = raw_geometry.place(pad.at_mm, pad.angle_deg, (x, y))
        out.append(_new_pad(spec["pad"], "thru_hole", "circle", at, 0.0, (spec["diameter"], spec["diameter"]), layers,
                            _node("drill", number(spec["drill"])), _node("remove_unused_layers", symbol("no"))))
    return out


def _pad_facts(root: Any) -> Counter:
    """What this tool uses of every pad, to compare the file's text with KiCad's re-save of it."""
    facts: Counter = Counter()
    for node in root.children:
        if node.name == "pad":
            p = raw_geometry.read_pad(node, (0.0, 0.0), 0.0, "footprint", None)
            drill = tuple(raw_geometry.num(v, "drill") for v in raw_geometry.drill_atoms(node.find("drill")) if v != "oval")
            facts[(p.number, p.kind, p.shape, tuple(sorted(p.layers)), round(p.rratio, 5) if p.shape == "roundrect" else None,
                   *(round(v, 5) + 0.0 for v in (*p.at_mm, *p.size_mm, p.angle_deg % 360, *p.offset_mm, *drill)))] += 1
    return facts


def _library(pcb: Path, library_name: str, library_dir: str) -> Path:
    return pcb.parent / Path(*library_dir.replace("\\", "/").split("/")) / f"{library_name}.pretty"


def _plan_one(pcb: Path, root: Any, spec: dict) -> dict[str, Any]:
    """The plan for one pad: its row, the nodes concerned, the layout and the mask opening as KiCad plots it now."""
    target, pad = _target(root, spec["pad"])
    remove = _existing(root, target, pad, spec)
    report, opening = _plotted(pcb, root, pad)
    if report.get("unmeasured", ["the plot failed"]):
        raise _Refuse(f"a pad near a hole cannot be measured, so the result could not be proven: {report.get('unmeasured') or report.get('reason')}")
    area = _solder_area(opening)
    plan = _layout(pad.size_mm, area, spec)
    solder = (area[2] - area[0]) * (area[3] - area[1])

    def share(windows: list) -> float:
        return round(100 * sum((b - a) * (d - c) for a, c, b, d in windows) / solder, 1)

    row = {
        "footprint": spec["footprint"], "pad": spec["pad"], "pad_size_mm": list(pad.size_mm),
        "solder_area_mm": [round(area[2] - area[0], 4), round(area[3] - area[1], 4)], "layout": spec["layout"],
        "vias": len(plan["vias"]), "columns": plan["columns"], "rows": plan["rows"], "pitch_mm": plan["pitch"],
        "drill_mm": spec["drill"], "diameter_mm": spec["diameter"], "back_mask": spec["back"],
        "mask_opening_pct_of_solder_area": share(plan["mask"]), "paste_pct_of_solder_area": share(plan["paste"]),
        "open_holes": plan["open"],
        "windows": len(plan["paste"]), "strip_mm": spec["strip"],
        "hole_edge_to_window_mm": round((spec["strip"] - spec["drill"]) / 2, 4),
        "barrel_copper_mm2": round(len(plan["vias"]) * math.pi * pad_vias.DEFAULT_PLATING_MM * (spec["drill"] + pad_vias.DEFAULT_PLATING_MM), 4),
        "replaced_vias": sum(str(n.children[1].value) == "thru_hole" for n in remove),
        "replaced_windows": sum(_aperture_only(n) for n in remove),
    }  # fmt: skip
    return {"row": row, "target": target, "pad": pad, "remove": remove, "plan": plan, "opening": opening}


def _plan(pcb: Path, specs: list[dict], library_name: str, library_dir: str) -> dict:
    """Read-only: per requested pad a planned row or a refusal."""
    base = _library(pcb, library_name, library_dir)
    board = write_layer.load(pcb)
    planned, refused = [], []
    for spec in specs:
        file = base / f"{spec['footprint']}.kicad_mod"
        try:
            if not file.is_file():
                raise _Refuse(f"{file.name} is not in {base.name}")
            root = write_layer.load(file)
            if root.name != "footprint":
                raise _Refuse("the footprint is in an old format: save it once with KiCad first")
            if _pad_facts(root) != _pad_facts(_library_as_kicad_reads(file)):
                raise _Refuse("KiCad reads its pads differently from the file's text")
            row = _plan_one(pcb, root, spec)["row"]
        except _Refuse as exc:
            refused.append({"footprint": spec["footprint"], "pad": spec["pad"], "reason": str(exc)})
            continue
        except Exception as exc:  # noqa: BLE001 - what cannot be read is refused, never planned
            refused.append({"footprint": spec["footprint"], "pad": spec["pad"], "reason": f"the footprint cannot be read: {exc}"})
            continue
        wanted = f"{library_name}:{spec['footprint']}"
        row["placed_copies"] = sorted(
            raw_geometry.reference_of(n) or "(no reference)" for n in board.children
            if n.name == "footprint" and str(n.children[0].value) == wanted
        )  # fmt: skip
        planned.append(row)
    return {"pads": planned, "refused": refused}


@checkpoint.reads_before_issue
def propose_thermal_via_pads(
    pcb_path: str | Path,
    pads: list[dict],
    library_name: str = "project_parts",
    library_dir: str = "lib",
    output_dir: str | Path | None = None,
) -> dict:
    """Dry run: the via grid, windows and paste share per pad. Writes nothing."""
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    if (problem := footprint_courtyard._library_problem(library_name, library_dir)) is not None:
        return {"status": "error", "reason": problem}
    if not isinstance(pads, list) or not pads:
        return {"status": "error", "reason": "pads must be a non-empty list"}
    try:
        specs = [_spec(p) for p in pads]
    except _Refuse as exc:
        return {"status": "error", "reason": str(exc)}
    from boardproof.courtyard_rewrite import _names_problem

    if problem := _names_problem([s["footprint"] for s in specs]):
        return {"status": "error", "reason": problem}
    if max(Counter(s["footprint"] for s in specs).values()) > 1:
        return {"status": "error", "reason": "one entry per footprint: a second pad of the same footprint needs a second call"}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, "_thermal_vias")
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the thermal vias"):
        return {"status": "error", "reason": problem}
    try:
        plan = _plan(src, specs, library_name, library_dir)
    except Exception as exc:  # noqa: BLE001
        return {"status": "incomplete", "reason": f"could not read the board: {exc}"}
    if not plan["pads"]:
        return {"status": "nothing_to_do", "revision_token": None, "reason": "no requested pad can take the vias", **plan}
    taken = {p["footprint"] for p in plan["pads"]}
    try:
        token = _PENDING.issue(src, {
            "out_dir": str(out_dir), "lib": library_name, "dir": library_dir, "specs": [s for s in specs if s["footprint"] in taken],
            "digest": _digest(plan), "copies": sorted({c for p in plan["pads"] for c in p["placed_copies"]}),
        })  # fmt: skip
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    return {
        "status": "proposed", "revision_token": token, "output_pcb": str(out_dir / src.name),
        "note": "creates a new project revision; the original is untouched. Call confirm_thermal_via_pads to apply.", **plan,
    }  # fmt: skip


def _digest(plan: dict) -> str:
    return hashlib.sha256(repr(plan["pads"]).encode()).hexdigest()


def _others(root: Any, skip: list[Any]) -> list[str]:
    drop = {id(n) for n in skip}
    return [write_layer.serialise(n, compact=True) for n in root.children if id(n) not in drop]


def _write(src: Path, entry: dict, tmp: Path) -> dict:
    pcb = checkpoint.copy_project(src, tmp, outputs=(Path(entry["out_dir"]).name,), skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES)
    if _digest(_plan(pcb, entry["specs"], entry["lib"], entry["dir"])) != entry["digest"]:
        raise checkpoint.Failed("error", _DRIFT, note="nothing was written; the proposal is stale and its revision_token is spent", stale=True)
    base = _library(pcb, entry["lib"], entry["dir"])
    done = []
    for spec in entry["specs"]:
        file = base / f"{spec['footprint']}.kicad_mod"
        root = write_layer.load(file)
        one = _plan_one(pcb, root, spec)
        target, pad, remove = one["target"], one["pad"], one["remove"]
        kept = _others(root, [target, *remove])
        for node in remove:
            root.children.remove(node)
        layers = [v for v in pad.layers if v not in _APERTURES]  # the windows open the mask and the paste
        target.children[target.children.index(raw_geometry.child(target, "layers"))] = _node("layers", *(string(v) for v in layers))
        new = _build(pad, one["plan"], spec)
        at = root.children.index(target) + 1
        root.children[at:at] = new
        write_layer.save(root, file)
        written = [write_layer.serialise(n, compact=True) for n in (target, *new)]
        done.append({"file": file, "row": one["row"], "kept": kept, "written": written, "spec": spec, "pad": pad, "opening": one["opening"]})
    return {"pcb": pcb, "done": done}


def _verify(tmp: Path, state: dict) -> dict:
    bad: list[dict] = []
    plots = []
    for d in state["done"]:
        file, row, spec = d["file"], d["row"], d["spec"]
        try:
            fresh = write_layer.load(file)
            texts = Counter(write_layer.serialise(n, compact=True) for n in fresh.children)
            report, opening = _plotted(state["pcb"], fresh, d["pad"])
            outside = round(opening.difference(d["opening"].buffer(0.002)).area, 4)
        except Exception as exc:  # noqa: BLE001
            bad.append(checkpoint.mismatch(file.name, "footprint", "a footprint that parses and plots", str(exc)))
            continue
        if texts != Counter(d["kept"]) + Counter(d["written"]):
            bad.append(checkpoint.mismatch(file.name, "pads and other items", "only the planned pads changed", "a difference"))
        rows = [r for r in report.get("pads", []) if r["pad"] == f"U1.{spec['pad']}" and r["side"] == "front"]
        want = {k: n for k, n in (("covered", row["vias"] - row["open_holes"]), ("open", row["open_holes"])) if n}
        seen = rows[0] if len(rows) == 1 else {}
        for item, expected, actual in (
            ("holes in the pad", row["vias"], seen.get("holes")),
            ("mask over the holes, front", want, seen.get("mask_state", {}).get("front")),
            ("mask over the holes, back", {spec["back"]: row["vias"]}, seen.get("mask_state", {}).get("back")),
            ("holes under paste", 0, seen.get("under_paste")),
            ("mask opened outside the old opening, mm2", 0.0, outside),
            ("unmeasured items", [], report.get("unmeasured", report.get("reason"))),
        ):
            if expected != actual:
                bad.append(checkpoint.mismatch(file.name, f"KiCad's plot: {item}", expected, actual))
        plots.append({
            "footprint": row["footprint"], "pad": row["pad"], "holes": seen.get("holes"), "mask_state": seen.get("mask_state"),
            "under_paste": seen.get("under_paste"), "smallest_gap_covered_hole_to_opening_mm": seen.get("smallest_gap_covered_hole_to_opening_mm"),
            "paste_opening_mm2": seen.get("paste_opening_mm2"), "hole_volume_mm3": seen.get("hole_volume_mm3"),
            "solder_volume_mm3": seen.get("solder_volume_mm3"),
        })  # fmt: skip
    if bad:
        raise checkpoint.NotVerified(f"{len(bad)} difference(s) between the plan and the saved footprints (first: {bad[0]['item']}); nothing is written", bad)
    return {"pads": [d["row"] for d in state["done"]], "measured_in_kicads_plot": plots}


def confirm_thermal_via_pads(pcb_path: str | Path, revision_token: str) -> dict:
    """Apply a proposal onto a new project revision; verified before it is moved into place."""
    src = Path(pcb_path)
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    out_dir = Path(entry["out_dir"])
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the thermal vias"):
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(
        out_dir, source_pcb=src, write=lambda tmp: _write(src, entry, tmp), verify=_verify, success="written",
        before_verified="the thermal vias failed before a revision was verified", note=_KEPT,
    )  # fmt: skip
    if built.get("stale") or built["status"] == "written":
        _PENDING.spend(revision_token)
    if built["status"] == "written":
        built["output_pcb"] = str(out_dir / src.name)
        copies = entry["copies"]
        built["note"] = (
            "Only the library footprint has the vias. "
            + (f"The placed copies {', '.join(copies)} still have the old pad: run propose_library_footprint_update on output_pcb. " if copies else "")
            + "The vias pass through every layer: DRC after that update shows what they hit. This is not a routing or done claim."
        )
    return built
