"""Move footprint reference texts on the board to free positions (build ticket 415, research note 413).

``propose_reference_text_placement`` (dry run) picks, for each named reference, a position for its silk
Reference text from candidate slots around the footprint (above, below, left, right of the hull of its
pads and silk, at growing gaps) where the text box clears every pad on that side, every other silk item
on its layer (its own footprint's included) and the board edge by ``clearance_mm``. A text already clear
stays (``already_clear``); one with no free slot, a locked footprint, a hidden or unmeasured text is
listed in ``not_placed`` and never moved. ``confirm_reference_text_placement`` builds a new revision
through the write layer (only the text's raw ``(at x y)`` changes; its angle stays), reloads it and
checks it before the move into place.

Geometry is read from raw tokens only (hard rule 2): the footprint's and the text's ``(at ...)``, pads
through ``raw_geometry``, silk through ``silk_overlap``'s reader, the edge through ``edge_loops``. The
text box is ``silk_overlap``'s over-approximating box. A pad counts by its bounding rectangle (a custom
pad by the hull of its primitives), so pads are over-approximated too. Board-level silk (``gr_*``) and
silk that reader cannot measure on a layer make every text on that layer not placed (unknown is never
free).
"""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Any

from shapely.geometry import LineString, Point, Polygon

from boardproof import checkpoint, edge_loops, raw_geometry, silk_overlap, write_layer
from boardproof import input_prep as ip
from boardproof import verify_board as gate

DEFAULT_CLEARANCE_MM = 0.15
_SIDE_COPPER = {"F.SilkS": ("F.Cu", "F.Mask"), "B.SilkS": ("B.Cu", "B.Mask")}
_GAPS = 8  # candidate rings, 0.25 mm apart
_DIGITS = 6
_EPS = 1e-6


def _clock() -> float:
    return time.monotonic()


_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board changed since the proposal was made: re-run propose_reference_text_placement"


def _footprints(root: Any) -> list[Any]:
    return [c for c in root.children if not c.is_atom and c.name == "footprint"]


def _ref_node(fp: Any) -> Any:
    for c in fp.children:
        if c.is_atom or len(c.values) < 2:
            continue
        if (c.name == "property" and str(c.values[0]) == "Reference") or (c.name == "fp_text" and str(c.values[0]) == "reference"):
            return c
    return None


def _locked(fp: Any) -> bool:
    if any(c.is_atom and str(c.value) == "locked" for c in fp.children):
        return True
    node = fp.find("locked")
    return node is not None and (not node.values or str(node.values[0]) == "yes")


def _geom(shape: dict) -> Any:
    pts = shape["pts"]
    if len(pts) == 1:
        return Point(pts[0]).buffer(shape["half"])
    if shape["closed"] and shape["filled"] and len(pts) >= 3:
        return Polygon(pts).buffer(shape["half"])
    line = pts + [pts[0]] if shape["closed"] else pts
    return LineString(line).buffer(shape["half"])


def _pad_geoms(fp: Any, x: float, y: float, a: float, copper: Any, layer: str) -> list[Any]:
    out = []
    for node in (c for c in fp.children if not c.is_atom and c.name == "pad"):
        pad = raw_geometry.read_pad(node, (x, y), a, "pad", copper)
        on = set(pad.layers)
        if not on & {"*.Cu", "*.Mask", "F&B.Cu", *_SIDE_COPPER[layer]}:
            continue
        w, h = pad.size_mm
        corners = [(-w / 2, -h / 2), (w / 2, h / 2)]
        if pad.custom_box is not None:
            corners += [pad.custom_box[:2], pad.custom_box[2:]]
        x0, y0 = min(p[0] for p in corners), min(p[1] for p in corners)
        x1, y1 = max(p[0] for p in corners), max(p[1] for p in corners)
        ox, oy = pad.offset_mm  # the copper centre is (at) plus the drill offset, turned with the pad
        ring = [(x0 + ox, y0 + oy), (x1 + ox, y0 + oy), (x1 + ox, y1 + oy), (x0 + ox, y1 + oy)]
        out.append(Polygon([raw_geometry.place(pad.at_mm, pad.angle_deg, p) for p in ring]))
    return out


def _mask_item(root: Any, mask: str) -> str | None:
    """The kind of the first non-pad item (board-level, zone or footprint-owned) on ``mask``, else None."""
    for owner in [root, *_footprints(root)]:
        for node in owner.children:
            if node.is_atom or node.name in ("pad", "footprint"):
                continue
            layers = [str(v) for tag in ("layer", "layers") for c in node.children
                      if not c.is_atom and c.name == tag for v in c.values]
            if mask in layers or "*.Mask" in layers or "F&B.Mask" in layers:
                return node.name
    return None


def _to_local(fp_at: tuple, angle: float, point: tuple) -> tuple[float, float]:
    """Inverse of ``raw_geometry.place``."""
    cos, sin = raw_geometry.angle_cos_sin(angle)
    dx, dy = point[0] - fp_at[0], point[1] - fp_at[1]
    return round(dx * cos - dy * sin, _DIGITS) + 0.0, round(dx * sin + dy * cos, _DIGITS) + 0.0


class _Refused(Exception):
    pass


def _plan(root: Any, refs: list[str], clearance: float) -> dict:
    """``{"moved": [...], "already_clear": [...], "not_placed": [...]}``; raises ``_Refused`` when the board
    edge is not understood."""
    outline = edge_loops.classify(root)
    if outline.outer is None or outline.problems:
        raise _Refused("the board edge is not understood: " + "; ".join(outline.problems or ("no outline",)))
    board = Polygon(outline.outer.points, [s.points for s in outline.slots]).buffer(-clearance)
    shapes, not_checked = silk_overlap._read(root)
    unmeasured = {n["layer"]: n for n in not_checked if n.get("layer")}
    for silk_layer, mask in ((s, m) for s, (_, m) in _SIDE_COPPER.items()):
        hit = _mask_item(root, mask)
        if hit and silk_layer not in unmeasured:
            unmeasured[silk_layer] = {"kind": hit, "footprint": "", "reason": f"a non-pad opening on {mask} is not measured"}
    copper = raw_geometry.board_copper_layers(root)
    fps = _footprints(root)
    by_ref: dict[str, int] = {}
    for i, fp in enumerate(fps):
        by_ref.setdefault(raw_geometry.reference_of(fp), i)
    silk = {layer: [(s, _geom(s)) for s in shapes if s["layer"] == layer] for layer in _SIDE_COPPER}
    pads: dict[str, list] = {}
    moved, clear, not_placed = [], [], []

    def skip(ref: str, reason: str) -> None:
        not_placed.append({"reference": ref, "reason": reason})

    for ref in dict.fromkeys(refs):
        index = by_ref.get(ref)
        if index is None:
            skip(ref, "footprint not found on the board")
            continue
        fp = fps[index]
        node = _ref_node(fp)
        layer = silk_overlap._layer(node) if node is not None else None
        if layer not in _SIDE_COPPER:
            skip(ref, "the reference text is not on a silk layer")
            continue
        if _locked(fp):
            skip(ref, "the footprint is locked")
            continue
        if silk_overlap._hidden(node):
            skip(ref, "the reference text is hidden")
            continue
        if layer in unmeasured:
            n = unmeasured[layer]
            skip(ref, f"silk on {layer} is not fully measured ({n['kind']} {n['footprint']}: {n['reason']})")
            continue
        try:
            fx, fy, fa = raw_geometry.at_of(fp, f"footprint {ref}")
            tx, ty, _ = raw_geometry.at_of(node, f"text of {ref}")
            local, angle, half = silk_overlap._text_outline(node, ref)
            if layer not in pads:
                pads[layer] = [g for f in fps for g in _pad_geoms(f, *raw_geometry.at_of(f, "footprint"), copper, layer)]
        except (raw_geometry.RawGeometryError, ValueError, TypeError) as exc:
            skip(ref, f"not measured: {exc}")
            continue

        def text_at(anchor: tuple, local=local, angle=angle, half=half) -> Any:
            return Polygon([raw_geometry.place(anchor, angle, p) for p in local]).buffer(half)

        anchor = raw_geometry.place((fx, fy), fa, (tx, ty))
        own = [raw_geometry.place(anchor, angle, p) for p in local]
        others = [(s, g) for s, g in silk[layer] if not (s["fp_index"] == index and s["text"] and s["pts"] == own)]
        silk[layer] = others
        obstacles = [g for _, g in others] + pads[layer]

        def free(geom: Any, obstacles=obstacles) -> bool:
            return board.contains(geom) and all(geom.distance(o) >= clearance + _EPS for o in obstacles)

        if free(text_at(anchor)):
            clear.append(ref)
            silk[layer].append(({"fp_index": index, "text": False, "pts": []}, text_at(anchor)))
            continue
        body = [g for s, g in others if s["fp_index"] == index] + _pad_geoms(fp, fx, fy, fa, copper, layer)
        bx0, by0, bx1, by1 = _union(body, anchor).bounds
        tx0, ty0, tx1, ty1 = text_at((0.0, 0.0)).bounds
        cx, cy = (bx0 + bx1) / 2, (by0 + by1) / 2
        found = None
        for k in range(_GAPS):
            g = clearance + 0.01 + 0.25 * k
            for cand in ((cx, by0 - g - ty1), (cx, by1 + g - ty0), (bx0 - g - tx1, cy), (bx1 + g - tx0, cy)):
                new_local = _to_local((fx, fy), fa, cand)
                geom = text_at(raw_geometry.place((fx, fy), fa, new_local))
                if free(geom):
                    found = (new_local, geom)
                    break
            if found:
                break
        if found is None:
            skip(ref, f"no free position: no slot around the footprint clears pads, silk and the board edge by {clearance} mm")
            silk[layer].append(({"fp_index": index, "text": False, "pts": []}, text_at(anchor)))
            continue
        silk[layer].append(({"fp_index": index, "text": False, "pts": []}, found[1]))
        moved.append({"reference": ref, "layer": layer, "before": [tx, ty], "after": list(found[0])})
    return {"moved": moved, "already_clear": clear, "not_placed": not_placed}


def _union(body: list, anchor: tuple) -> Any:
    from shapely.ops import unary_union

    return unary_union([Point(anchor), *body])


def _bad_input(refs: Any, clearance: Any) -> str | None:
    if not isinstance(refs, list) or not refs or not all(isinstance(r, str) and r for r in refs):
        return "refs must be a non-empty list of reference strings"
    if isinstance(clearance, bool) or not isinstance(clearance, (int, float)) or not math.isfinite(clearance) or clearance < 0:
        return f"clearance_mm must be a finite number >= 0, got {clearance!r}"
    return None


def propose_reference_text_placement(pcb_path: str | Path, refs: list[str], output_dir: str | Path | None = None,
                                     clearance_mm: float = DEFAULT_CLEARANCE_MM) -> dict:
    """Dry run: the planned move of each named reference text; writes nothing."""
    bad = _bad_input(refs, clearance_mm)
    if bad:
        return {"status": "error", "reason": bad}
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    try:
        plan = _plan(ip._parse(src), refs, float(clearance_mm))
    except _Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001 - unreadable means incomplete
        return {"status": "incomplete", "reason": f"failed to read board: {exc}"}
    if not plan["moved"]:
        return {"status": "nothing_to_do", **plan, "revision_token": None}
    out_dir = Path(output_dir) if output_dir else src.resolve().parent.parent / f"{src.resolve().parent.name}_refs"
    problem = checkpoint.output_dir_problem(src, out_dir, what="the new board revision")
    if problem:
        return {"status": "error", "reason": problem}
    try:
        token = _PENDING.issue(src, {"out_dir": str(out_dir), "refs": list(refs), "clearance": float(clearance_mm),
                                     "moved": plan["moved"]})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    return {"status": "proposed", **plan, "output_pcb": str(out_dir / src.name), "revision_token": token,
            "note": "creates a new board revision; the original is untouched. Call "
                    "confirm_reference_text_placement with this revision_token to apply."}


def _set_at(node: Any, x: float, y: float) -> None:
    at = next(c for c in node.children if not c.is_atom and c.name == "at")
    at.set_value(0, x)
    at.set_value(1, y)


def _ref_ats(root: Any) -> dict[str, list]:
    out = {}
    for fp in _footprints(root):
        node = _ref_node(fp)
        if node is not None:
            out[raw_geometry.reference_of(fp)] = list(raw_geometry.at_of(node, "reference text"))
    return out


def _write(src: Path, tmp: Path, entry: dict) -> dict:
    tmp_pcb = checkpoint.copy_project(src, tmp, outputs=(Path(entry["out_dir"]).name,), max_bytes=gate._MAX_COPY_BYTES)
    root = write_layer.load(tmp_pcb)
    before_counts = ip._tag_counts(root)
    expected = _ref_ats(root)
    fps = {raw_geometry.reference_of(fp): fp for fp in reversed(_footprints(root))}
    for move in entry["moved"]:
        x, y = move["after"]
        _set_at(_ref_node(fps[move["reference"]]), x, y)
        expected[move["reference"]][:2] = [x, y]
    write_layer.save(root, tmp_pcb)
    return {"pcb": tmp_pcb, "before_counts": before_counts, "expected": expected}


def _verify(state: dict, entry: dict) -> dict:
    """From a fresh parse: node counts kept, every reference text at exactly its expected (at), and each
    moved text found clear by the same planner (it would not move it again)."""
    name = state["pcb"].name
    fresh = ip._parse(state["pcb"])
    after_counts = ip._tag_counts(fresh)
    if after_counts != state["before_counts"]:
        raise checkpoint.NotVerified("CRITICAL: top-level node counts changed",
                                     [checkpoint.mismatch(name, "top-level counts", dict(state["before_counts"]), dict(after_counts))])
    actual = _ref_ats(fresh)
    wrong = [r for r in state["expected"] if actual.get(r) != state["expected"][r]]
    if wrong or set(actual) != set(state["expected"]):
        raise checkpoint.NotVerified("CRITICAL: a reference text is not at its expected (at) after save+reload",
                                     [checkpoint.mismatch(name, f"reference {r} (at)", state["expected"][r], actual.get(r)) for r in wrong])
    moved = [m["reference"] for m in entry["moved"]]
    again = _plan(fresh, moved, entry["clearance"])
    if again["already_clear"] != moved:
        raise checkpoint.NotVerified("CRITICAL: a moved reference text is not clear in the saved revision",
                                     [checkpoint.mismatch(name, "clear reference texts", moved, again["already_clear"])])
    return {"moved": entry["moved"]}


def confirm_reference_text_placement(pcb_path: str | Path, revision_token: str) -> dict:
    """Apply a proposal onto a new revision, verified from a fresh reload before it is moved into place."""
    src = Path(pcb_path)
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    out_dir = Path(entry["out_dir"])
    problem = checkpoint.output_dir_problem(src, out_dir, what="the new board revision")
    if problem:
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(
        out_dir, source_pcb=src, write=lambda tmp: _write(src, tmp, entry), verify=lambda tmp, state: _verify(state, entry),
        success="applied", before_verified="reference text move failed before a revision was verified")
    if built["status"] != "applied":
        return built
    _PENDING.spend(revision_token)
    return {"status": "applied", "output_pcb": str(out_dir / src.name), "moved": built["moved"],
            "note": "only the reference texts' (at x y) changed; run pcb_check_placement or verify_board on the revision."}
