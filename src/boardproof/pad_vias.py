"""Holes in soldered SMD pads: open vias under solder paste, their mask state per side, and the thermal array
itself (GitHub issue 467). Read-only and batch: one call looks at every SMD pad of the board.

DRC and ``verify_board`` do not look at this: a board with open 0.3 mm holes under the paste of an exposed pad passes
both, and the holes then drain the solder away from the joint.

Sources, so that nothing is guessed (hard rule 2):
  * holes and pad copper: the raw board tokens (``raw_geometry``), never a convenience property;
  * openings: the mask and paste plots kicad-cli itself makes (``gerber_openings``), so margins, tenting defaults and
    overrides, paste ratios, mask zones and graphics count exactly as KiCad applies them;
  * filled, capped, plugged: the via's own token, else the board default in ``(setup ...)``. The marks do not appear in
    a mask or paste plot: the fab only knows them if the order says so, so a marked hole is checked against the fab
    profile and stays unproven without one.

One row is one connected piece of a footprint's SMD copper with one pad number on one side (KiCad's library splits an
exposed pad into several pad nodes). A hole belongs to a row when it cuts that copper, or lies beside it in a mask or
paste opening that reaches the copper.
"""

from __future__ import annotations

import json
import math
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from boardproof import gerber_openings, raw_geometry, write_layer
from boardproof.copper_width import _drill_sizes, _pad_hole, _pad_shape
from boardproof.kicad_cli import KicadCliError
from boardproof.output_detail import capped
from boardproof.raw_geometry import RawGeometryError

DEFAULT_MIN_PAD_AREA_MM2 = 4.0
DEFAULT_STENCIL_MM = 0.12
DEFAULT_METAL_FRACTION = 0.5
DEFAULT_PLATING_MM = 0.02
_JOIN_MM = 0.0005
ACCEPTED_DIR = ".boardproof"
MIN_COVER_MM = 0.05  # less mask between a hole and an opening cannot be relied on (this project's judgement, no fab figure)

KINDS = (
    "open_hole_under_paste", "open_hole_in_solder_opening", "open_hole_in_bare_opening", "covered_on_far_side_only",
    "hole_volume_exceeds_solder", "hole_crosses_pad_edge", "hole_beside_pad_in_opening",
    "thin_mask_beside_hole", "free_via_in_pad", "plugged_hole_open", "fab_limit",
)  # fmt: skip
FAB_LIMITS = (  # a fab_limit finding names its figure: "fab_limit:min_annular_ring_mm"
    "min_via_drill_mm", "min_via_diameter_mm", "min_via_annular_ring_mm", "min_pth_drill_mm", "min_annular_ring_mm",
    "min_npth_drill_mm", "min_pad_hole_to_hole_mm", "min_via_hole_to_hole_mm", "filled_and_capped_hole_size",
    "filled_and_capped_gap", "plugged_hole_size", "plugged_gap",
)  # fmt: skip
ACCEPTABLE = (*KINDS[:-1], *(f"fab_limit:{name}" for name in FAB_LIMITS))
_MACHINED = ("front_post_machining", "back_post_machining", "backdrill", "tertiary_drill")

NOT_CHECKED = [
    "Not verify_board and not DRC: nets, shorts and clearances of these holes are not judged here.",
    "The solder volume is an estimate: paste opening on the pad x stencil_mm x metal_fraction. Wicking, voiding and heat "
    "flow are not simulated.",
    "Filled, capped and plugged are marks in the board file. The mask and paste plots do not carry them, so the fab order "
    "must state the process; this tool cannot see the order.",
    "A covered hole is one the mask plot does not open. Whether the mask really closes a hole of that size is the fab's process.",
    "A component's plated hole of another pad number beside an SMD pad, with a mask opening of its own on that side, is not "
    "listed, unless it lies under this pad's paste and has no paste layer itself.",
    "Only SMD pads are looked at: copper graphics with a mask or paste opening, and holes inside a through-hole pad that has "
    "paste, are not.",
]


def _error(reason: str) -> dict:
    return {"status": "error", "reason": reason}


@dataclass
class _Hole:
    owner: str  # "" for a free via, else "REF.pad"
    owner_uuid: str  # the footprint's uuid, "" for a free via
    uuid: str
    at: tuple[float, float]
    drill: float  # the smaller dimension
    diameter: float | None  # copper, None when not read
    shape: Any  # never smaller than the real hole
    round: bool
    plated: bool
    sides: frozenset[str]  # outer copper sides the hole reaches: front, back
    filled: bool
    capped: bool
    plugged: frozenset[str]
    own_opening: frozenset[str] = frozenset()  # sides on which a footprint hole's own pad opens the mask
    own_paste: frozenset[str] = frozenset()  # sides on which that pad has paste (pin in paste)
    machined: float = 0.0  # the largest diameter of a counterbore or backdrill; infinite when it is not stated

    @property
    def closed(self) -> bool:
        return self.filled or self.capped


_SIDES = {"front": ("F.Cu", "F.Mask", "F.Paste"), "back": ("B.Cu", "B.Mask", "B.Paste")}


def _flag(node: Any, name: str, default: bool | None, what: str) -> bool:
    """``(name yes|no|none)``; none or no token means ``default``."""
    found = [c for c in node.children if c.name == name]
    if not found:
        return bool(default)
    values = [str(v) for v in found[0].values]
    if len(found) > 1 or len(values) != 1 or values[0] not in ("yes", "no", "none"):
        raise RawGeometryError(f"{what}: ({name} {' '.join(values)}) is not one yes, no or none")
    return bool(default) if values[0] == "none" else values[0] == "yes"


def _sided(node: Any, name: str, default: frozenset[str], what: str) -> frozenset[str]:
    """The sides on which ``(name (front yes|no|none) (back ...))`` is yes."""
    found = [c for c in node.children if c.name == name]
    if not found:
        return default
    if len(found) > 1 or any(c.is_atom or c.name not in _SIDES for c in found[0].children):
        raise RawGeometryError(f"{what}: a ({name} ...) form that is not (front ...) and (back ...)")
    return frozenset(s for s in _SIDES if _flag(found[0], s, s in default, f"{what} {name}"))


def _machined(node: Any) -> float:
    """KiCad 10's counterbore, countersink and backdrill widen the hole at the surface beyond its drill."""
    sizes = [0.0]
    for c in node.children:
        if not c.is_atom and c.name in _MACHINED:
            size = c.find("size")
            sizes.append(raw_geometry.num(size.values[0], c.name) if size is not None and size.values else math.inf)
    return max(sizes)


def _via(node: Any, setup: dict, index: int) -> _Hole:
    x, y, _angle = raw_geometry.at_of(node, f"via {index}")
    what = f"via at ({x}, {y})"

    def size(name: str) -> float:
        child = node.find(name)
        if child is None or not child.values:
            raise RawGeometryError(f"{what} has no ({name} ...)")
        value = raw_geometry.num(child.values[0], f"{what} {name}")
        if value <= 0:
            raise RawGeometryError(f"{what}: ({name} {value}) is not positive")
        return value

    layers = raw_geometry.child(node, "layers")
    names = {str(v) for v in layers.values} if layers is not None else set()
    if len(names) != 2 or any(n not in ("F.Cu", "B.Cu") and not raw_geometry._is_inner(n) for n in names):
        raise RawGeometryError(f"{what}: its layers {sorted(names)} are not two copper layers")
    drill = size("drill")
    return _Hole(
        owner="", owner_uuid="", uuid=raw_geometry.direct_uuid(node), at=(x, y), drill=drill, diameter=size("size"),
        shape=_round_hole((x, y), drill), round=True, plated=True,
        sides=frozenset(s for s, (copper, _m, _p) in _SIDES.items() if copper in names),
        filled=_flag(node, "filling", setup["filling"], what), capped=_flag(node, "capping", setup["capping"], what),
        plugged=_sided(node, "plugging", setup["plugging"], what), machined=_machined(node),
    )  # fmt: skip


def _round_hole(at: tuple[float, float], drill: float) -> Any:
    from shapely.geometry import Point

    return Point(at).buffer(drill / 2 / math.cos(math.pi / 128), quad_segs=32)  # never smaller than the real hole


def _read(root: Any) -> dict:
    """Holes, SMD copper pieces and what could not be read."""
    from shapely.ops import unary_union

    setup_node = next((c for c in root.children if c.name == "setup"), None)
    setup: dict[str, Any] = {"filling": False, "capping": False, "plugging": frozenset()}
    if setup_node is not None:
        setup = {
            "filling": _flag(setup_node, "filling", False, "board setup"),
            "capping": _flag(setup_node, "capping", False, "board setup"),
            "plugging": _sided(setup_node, "plugging", frozenset(), "board setup"),
        }
    holes: list[_Hole] = []
    unmeasured: list[dict] = []
    for index, node in enumerate(c for c in root.children if c.name == "via"):
        try:
            holes.append(_via(node, setup, index))
        except RawGeometryError as exc:
            unmeasured.append({"item": f"via {raw_geometry.direct_uuid(node) or index}", "reason": str(exc)})

    footprints = raw_geometry.read_footprints(root)
    nodes = [c for c in root.children if c.name == "footprint"]
    pieces: list[dict] = []
    unread_copper: list[dict] = []
    for fp, node in zip(footprints, nodes, strict=True):
        name = fp.reference or fp.uuid or fp.lib_id or "?"
        if any(c.name == "via" for c in node.children):
            unmeasured.append({"item": name, "reference": fp.reference, "reason": "a via inside a footprint is not read"})
        copper: dict[tuple[str, str], list[Any]] = {}
        for pad, raw in zip(fp.pads, [c for c in node.children if c.name == "pad"], strict=True):
            label = f"{name}.{pad.number or '(unnumbered)'}"
            if pad.kind in ("thru_hole", "np_thru_hole"):
                try:
                    shape = _pad_hole(raw, pad)
                    sizes = _drill_sizes(raw)
                    holes.append(_Hole(
                        owner=label, owner_uuid=fp.uuid or name, uuid=pad.uuid, at=pad.at_mm, drill=min(sizes),
                        diameter=min(pad.size_mm), shape=shape, round=min(sizes) == max(sizes),
                        plated=pad.kind == "thru_hole", sides=frozenset(_SIDES),
                        filled=_flag(raw, "filling", False, label), capped=_flag(raw, "capping", False, label),
                        plugged=_sided(raw, "plugging", frozenset(), label), machined=_machined(raw),
                        own_opening=frozenset(s for s, (_c, m, _p) in _SIDES.items() if {m, "*.Mask", "F&B.Mask"} & set(pad.layers)),
                        own_paste=frozenset(s for s, (_c, _m, p) in _SIDES.items() if {p, "*.Paste", "F&B.Paste"} & set(pad.layers)),
                    ))  # fmt: skip
                except ValueError as exc:  # RawGeometryError is one
                    unmeasured.append({"item": label, "reference": fp.reference, "reason": f"its hole cannot be read: {exc}"})
                continue
            for side, (layer, _mask, _paste) in _SIDES.items():
                try:
                    if layer not in pad._on_copper(label):
                        continue
                    copper.setdefault((pad.number, side), []).append(_pad_shape(pad, layer))
                except RawGeometryError as exc:
                    centre, reach = raw_geometry.front_centre(pad), raw_geometry.pad_reach(pad)
                    unread_copper.append({
                        "item": f"{label} ({side})", "reference": fp.reference, "side": side, "centre": centre, "reach": reach,
                        "reason": str(exc),
                    })  # fmt: skip
        for (number, side), shapes in copper.items():
            # pad nodes that share an edge (an exposed pad and its ears) are one piece, also when turned (float noise)
            union = unary_union([s.buffer(_JOIN_MM, join_style="mitre") for s in shapes]).buffer(-_JOIN_MM, join_style="mitre")
            for part in getattr(union, "geoms", [union]):
                pieces.append({
                    "pad": f"{name}.{number or '(unnumbered)'}", "side": side, "copper": part, "footprint": fp.lib_id,
                    "owner_uuid": fp.uuid or name, "reference": fp.reference,
                })  # fmt: skip
    return {
        "holes": holes, "pieces": pieces, "unmeasured": unmeasured, "unread_copper": unread_copper, "references": [fp.reference for fp in footprints],
    }  # fmt: skip


def _thickness(root: Any) -> float | None:
    general = next((c for c in root.children if c.name == "general"), None)
    node = general.find("thickness") if general is not None else None
    value = raw_geometry.num(node.values[0], "board thickness") if node is not None and node.values else None
    return value if value is not None and value > 0 else None


class _Openings:
    """The separate openings of one layer, indexed: a board can have thousands."""

    def __init__(self, area: Any) -> None:
        from shapely import STRtree

        self.parts = [g for g in getattr(area, "geoms", [area]) if not g.is_empty]
        self.tree = STRtree(self.parts) if self.parts else None

    def touching(self, shape: Any) -> list[Any]:
        return [] if self.tree is None else [self.parts[k] for k in sorted(self.tree.query(shape, predicate="intersects"))]

    def distance(self, shape: Any) -> float:
        """To the nearest opening; infinite on a layer without any."""
        return math.inf if self.tree is None else self.parts[int(self.tree.nearest(shape))].distance(shape)

    def contains(self, shape: Any) -> bool:
        return any(part.contains(shape) for part in self.touching(shape))  # the parts are disjoint


def _state(hole: _Hole, side: str, mask: _Openings) -> str:
    """open, partly_open, covered or not_reached on ``side``."""
    if side not in hole.sides:
        return "not_reached"
    if mask.contains(hole.shape):
        return "open"
    return "partly_open" if mask.distance(hole.shape) <= 1e-6 else "covered"


def accepted_path(pcb_path: str | Path) -> Path:
    pcb_path = Path(pcb_path)
    return pcb_path.parent / ACCEPTED_DIR / f"{pcb_path.stem}.accepted_pad_vias.json"


def _load_accepted(path: Path) -> list[dict]:
    """The recorded decisions; raises ``ValueError`` for a file that does not say exactly what is accepted and why."""
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"{path.name} cannot be read: {exc}") from exc
    entries = data.get("accepted") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise ValueError(f"{path.name} must be an object with a list 'accepted'")
    for k, e in enumerate(entries):
        ok = (
            isinstance(e, dict) and set(e) == {"pad", "side", "kinds", "holes", "max_drill_mm", "reason"}
            and isinstance(e["pad"], str) and e["side"] in _SIDES
            and isinstance(e["kinds"], list) and e["kinds"] and all(isinstance(v, str) and v in ACCEPTABLE for v in e["kinds"])
            and type(e["holes"]) is int and e["holes"] > 0
            and type(e["max_drill_mm"]) in (int, float) and math.isfinite(e["max_drill_mm"]) and e["max_drill_mm"] > 0
            and isinstance(e["reason"], str) and e["reason"].strip()
        )  # fmt: skip
        if not ok:
            raise ValueError(
                f"{path.name} entry {k}: needs exactly pad (REF.number), side (front or back), kinds (from {list(ACCEPTABLE)}), "
                "holes (the accepted number, at least 1), max_drill_mm (the largest accepted drill) and a reason"
            )
    return entries


def _fab_checks(row: dict, holes: list[_Hole], rules: Any, processes: dict, add: Any, gaps: Counter) -> None:
    """The array against the fab's published figures: via figures for free vias, plated-pad figures for footprint holes."""
    limits = {
        False: {"drill": "min_via_drill_mm", "diameter": "min_via_diameter_mm", "ring": "min_via_annular_ring_mm"},
        True: {"drill": "min_pth_drill_mm", "diameter": None, "ring": "min_annular_ring_mm"},
    }
    broken: dict[tuple[str, float], tuple[list[float], dict[int, _Hole]]] = {}
    unknown: set[str] = set()

    def compare(field: str, value: float, *which: _Hole) -> None:
        limit = getattr(rules, field)
        if limit is None:
            unknown.add(field)
        elif value < limit - 1e-6:
            values, concerned = broken.setdefault((field, limit), ([], {}))
            values.append(value)
            concerned.update({id(h): h for h in which})

    for h in holes:
        if not h.plated:
            compare("min_npth_drill_mm", h.drill, h)
            continue
        fields = limits[bool(h.owner)]
        compare(fields["drill"], h.drill, h)
        if h.diameter is not None:
            if fields["diameter"]:
                compare(fields["diameter"], h.diameter, h)
            compare(fields["ring"], (h.diameter - h.drill) / 2, h)
    for i, a in enumerate(holes):
        for b in holes[i + 1:]:
            field = "min_pad_hole_to_hole_mm" if a.owner or b.owner else "min_via_hole_to_hole_mm"
            apart = math.dist(a.at, b.at) - (a.drill + b.drill) / 2 if a.round and b.round else a.shape.distance(b.shape)
            compare(field, max(apart, 0.0), a, b)
    for (field, limit), (values, concerned) in sorted(broken.items(), key=lambda item: item[0]):
        add(f"fab_limit:{field}", list(concerned.values()), f"{field} is {limit}, smallest here {round(min(values), 4)}")
    if unknown:
        row["fab_limits_not_published"] = sorted(unknown)
        gaps["fab_limits_not_published"] += 1

    def process(name: str, marked: list[_Hole]) -> None:
        if not marked:
            return
        rule = processes.get(name)
        if rule is None:
            gaps[f"{name}_not_in_fab_profile"] += 1
            return
        low, high = rule["min_hole_mm"], rule["max_hole_mm"]
        out = [h for h in marked if (low is not None and h.drill < low - 1e-6) or h.drill > high + 1e-6]
        if out:
            add(f"fab_limit:{name}_hole_size", out, f"the fab's {name} process takes holes of {low or 0} to {high} mm")
        gap = rule.get("min_gap_to_opening_mm")
        if gap is not None:
            near = [h for h in marked if row["_mask_gap"][id(h)] < gap - 0.001]
            if near:
                add(f"fab_limit:{name}_gap", near, f"the fab's {name} process needs {gap} mm from hole to mask opening")

    process("filled_and_capped", [h for h in holes if h.closed])
    process("plugged", [h for h in holes if h.plugged and not h.closed])


def check_vias_in_pads(
    pcb_path: str | Path,
    *,
    references: list[str] | None = None,
    manufacturer: str | None = None,
    layer_count: int | None = None,
    copper_weight_oz: float | None = None,
    config_id: str | None = None,
    min_pad_area_mm2: float = DEFAULT_MIN_PAD_AREA_MM2,
    stencil_mm: float = DEFAULT_STENCIL_MM,
    metal_fraction: float = DEFAULT_METAL_FRACTION,
    plating_mm: float = DEFAULT_PLATING_MM,
    detail: bool = False,
    board_root: Any = None,
) -> dict:
    """``board_root``: a tree of ``pcb_path`` already read; it is only read."""
    from fnmatch import fnmatchcase

    from shapely import STRtree

    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    for name, value, top in (("min_pad_area_mm2", min_pad_area_mm2, None), ("stencil_mm", stencil_mm, 1.0),
                             ("metal_fraction", metal_fraction, 1.0), ("plating_mm", plating_mm, 0.2)):
        if (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0
                or (top is not None and value > top)):
            return _error(f"{name} must be a number above 0" + (f" and at most {top}" if top is not None else ""))
    if references is not None and not (isinstance(references, list) and references and all(isinstance(r, str) for r in references)):
        return _error("references must be a non-empty list of patterns, or omitted")
    if not isinstance(detail, bool):
        return _error("detail must be true or false")
    if manufacturer is None and any(v is not None for v in (layer_count, copper_weight_oz, config_id)):
        return _error("layer_count, copper_weight_oz and config_id need a manufacturer")
    rules = profile = None
    try:
        root = write_layer.load(src) if board_root is None else board_root
        if manufacturer is not None:
            from boardproof.manufacturing_profiles.registry import get_profile

            profile = get_profile(manufacturer)
            copper = raw_geometry.board_copper_layers(root)
            if layer_count is None and config_id is None:
                if copper is None:
                    return _error("the board has no layer table: pass layer_count or config_id")
                layer_count = len(copper)
            rules = profile.get_rules(layer_count, copper_weight_oz, config_id)
        accepted = _load_accepted(accepted_path(src))
        board = _read(root)
        thickness = _thickness(root)
    except Exception as exc:  # noqa: BLE001 - the message names the file, token or profile
        return _error(f"could not read the input: {exc}")
    try:
        openings = {layer: _Openings(area) for layer, area in gerber_openings.read_openings(src).items()}
    except (KicadCliError, gerber_openings.GerberError, OSError) as exc:
        return {
            "status": "incomplete", "reason": f"the mask and paste openings could not be read, so nothing is judged: {exc}",
            "summary": {"coverage_complete": False, "coverage_gaps": ["openings_not_read"]}, "not_checked": NOT_CHECKED,
        }  # fmt: skip

    holes: list[_Hole] = board["holes"]
    pieces = board["pieces"]
    unknown_patterns: list[str] = []
    if references is not None:
        names = set(board["references"])
        unknown_patterns = sorted(p for p in references if not any(fnmatchcase(n, p) for n in names))

    def wanted(reference: str) -> bool:
        return references is None or any(fnmatchcase(reference, r) for r in references)

    pieces = [p for p in pieces if wanted(p["reference"])]
    tree = STRtree([h.shape for h in holes]) if holes else None
    copies = Counter(board["references"])

    from shapely.ops import unary_union

    unmeasured = [u for u in board["unmeasured"] if "reference" not in u or wanted(u["reference"])]
    for pad in board["unread_copper"]:  # an unread pad matters only where a hole can be in it or in its opening
        layers = _SIDES[pad["side"]][1:]
        known = math.isfinite(pad["reach"])  # else every hole of its side may be near it
        disc = _round_hole(pad["centre"], 2 * pad["reach"] if known else 1.0)
        zone = unary_union([disc, *(o for layer in layers for o in openings[layer].touching(disc))]).buffer(MIN_COVER_MM)
        if wanted(pad["reference"]) and tree is not None and any(
                pad["side"] in holes[k].sides for k in (tree.query(zone, predicate="intersects") if known else range(len(holes)))):
            unmeasured.append({"item": pad["item"], "reason": f"its copper cannot be measured and a hole is near it: {pad['reason']}"})
    for h in holes:
        if h.machined > h.drill and (math.isinf(h.machined) or any(
                o.distance(_round_hole(h.at, h.machined)) < MIN_COVER_MM for o in openings.values())):
            unmeasured.append({
                "item": h.owner or f"via at {h.at}",
                "reason": "a counterbore, countersink or backdrill makes the hole wider than its drill at the surface, and it reaches an opening",
            })  # fmt: skip
    for u in unmeasured:
        u.pop("reference", None)

    rows: list[dict] = []
    findings: list[dict] = []
    gaps: Counter = Counter()
    bare_large: list[str] = []
    marked_total = unopened = 0
    closed_pads: set[str] = set()
    used: set[int] = set()
    for piece in pieces:
        side, copper = piece["side"], piece["copper"]
        _cu, mask_layer, paste_layer = _SIDES[side]
        other = "back" if side == "front" else "front"
        mask_here, paste_here = openings[mask_layer].touching(copper), openings[paste_layer].touching(copper)
        if not mask_here and not paste_here:  # nothing is soldered here: a heat spreader patch under the mask
            unopened += 1
            closed_pads.add(piece["pad"])
            continue
        opening_here = unary_union([*mask_here, *paste_here])
        reach = unary_union([copper, opening_here.buffer(MIN_COVER_MM)])
        candidates = [holes[k] for k in sorted(tree.query(reach, predicate="intersects"))] if tree is not None else []
        inside = [h for h in candidates if side in h.sides and h.shape.intersection(copper).area > 1e-9]
        beside = [
            h for h in candidates
            if side in h.sides and h not in inside and opening_here.distance(h.shape) < MIN_COVER_MM - 0.001
            # a component's own pin has its own solder joint; a hole of this very pad never counts as one
            and not (h.plated and side in h.own_opening
                     and (side in h.own_paste or openings[paste_layer].distance(h.shape) > 1e-6)
                     and (h.owner_uuid, h.owner) != (piece["owner_uuid"], piece["pad"]))
        ]  # fmt: skip
        area = copper.area
        if not inside and not beside:
            if area >= min_pad_area_mm2 and mask_here:
                bare_large.append(f"{piece['pad']} ({side}, {round(area, 2)} mm2)")
            continue
        mask = unary_union(mask_here) if mask_here else None
        listed = inside + beside
        paste_on_pad = unary_union(paste_here).intersection(copper).area if paste_here else 0.0
        row: dict[str, Any] = {
            "pad": piece["pad"], "side": side, "footprint": piece["footprint"], "pad_area_mm2": round(area, 4),
            "mask_opening_mm2": round(mask.intersection(copper).area, 4) if mask is not None else 0.0,
            "paste_opening_mm2": round(paste_on_pad, 4), "holes": len(listed),
        }  # fmt: skip
        states: dict[int, tuple[str, str]] = {}
        gap_to_opening: dict[int, float | None] = {}
        for h in listed:
            states[id(h)] = (_state(h, side, openings[mask_layer]), _state(h, other, openings[_SIDES[other][1]]))
            nearest = min(openings[mask_layer].distance(h.shape), openings[paste_layer].distance(h.shape))
            gap_to_opening[id(h)] = nearest if math.isfinite(nearest) else None
        row["_mask_gap"] = {id(h): min(openings[_SIDES[s][1]].distance(h.shape) for s in _SIDES) for h in listed}
        marked = [h for h in listed if h.closed]
        marked_total += len(marked)
        judged = [h for h in listed if not h.closed]
        under_paste = [h for h in judged if openings[paste_layer].distance(h.shape) <= 1e-6]
        opened = [h for h in judged if states[id(h)][0] in ("open", "partly_open") or h in under_paste]
        far_covered = [h for h in opened if states[id(h)][1] == "covered"]
        row["free_vias"] = sum(not h.owner for h in listed)
        row["marked_filled_or_capped"] = len(marked)
        row["under_paste"] = len(under_paste)
        row["mask_state"] = {
            side: dict(sorted(Counter(states[id(h)][0] for h in listed).items())),
            other: dict(sorted(Counter(states[id(h)][1] for h in listed).items())),
        }
        covered_gaps = [
            g for h in judged if h not in opened and (g := gap_to_opening[id(h)]) is not None
        ]
        row["smallest_gap_covered_hole_to_opening_mm"] = round(min(covered_gaps), 4) if covered_gaps else None
        row["drills_mm"] = sorted({round(h.drill, 4) for h in listed})
        centres = [h.at for h in listed]
        pitches = [math.dist(a, b) for i, a in enumerate(centres) for b in centres[i + 1:]]
        row["smallest_pitch_mm"] = round(min(pitches), 4) if pitches else None
        crossing = [h for h in inside if not copper.contains(h.shape)]
        whole = [copper.exterior.distance(h.shape) for h in inside if h not in crossing]
        row["smallest_hole_to_pad_edge_mm"] = 0.0 if crossing else round(min(whole), 4) if whole else None
        row["barrel_copper_mm2"] = round(
            sum(math.pi * plating_mm * (h.drill + plating_mm) for h in listed if h.plated), 4)

        def add(kind: str, which: list[_Hole], text: str, row: dict = row, reference: str = piece["reference"]) -> None:
            findings.append({
                "pad": row["pad"], "side": row["side"], "kind": kind, "holes": len(which),
                "max_drill_mm": round(max(h.drill for h in which), 4), "text": text,
                "line": f"{row['pad']}\t{row['side']}\t{kind}\t{len(which)}\t{text}", "_reference": reference,
            })  # fmt: skip

        if under_paste:
            add("open_hole_under_paste", under_paste, "a paste opening lies over the hole: solder runs into it")
        rest = [h for h in opened if h not in under_paste]
        if rest:
            add("open_hole_in_solder_opening" if paste_on_pad > 0 else "open_hole_in_bare_opening", rest,
                "in the mask opening of the pad, not under paste" if paste_on_pad > 0
                else "in the mask opening of a pad without paste")
        if far_covered and paste_on_pad > 0:
            add("covered_on_far_side_only", far_covered,
                f"open on the {side}, covered on the {other}: closing only the far side is a known cause of voids")
        blind = [h for h in opened if h.sides != frozenset(_SIDES)]
        if opened:
            if thickness is None or blind:
                gaps["hole_volume_unknown"] += 1
                row["hole_volume_mm3"] = None
            else:
                volume = sum(h.shape.area for h in opened) * thickness
                solder = paste_on_pad * stencil_mm * metal_fraction
                row["hole_volume_mm3"], row["solder_volume_mm3"] = round(volume, 4), round(solder, 4)
                if paste_on_pad > 0 and volume > solder:
                    add("hole_volume_exceeds_solder", opened,
                        f"the open holes hold {round(volume, 2)} mm3, the paste brings {round(solder, 2)} mm3 of solder")
        if crossing:
            add("hole_crosses_pad_edge", crossing, "the hole cuts the edge of the pad copper")
        in_opening = [h for h in beside if h in opened or (h.closed and states[id(h)][0] != "covered")]
        if in_opening:
            add("hole_beside_pad_in_opening", in_opening, "beside the copper, in an opening that reaches the pad")
        thin = [h for h in judged if h not in opened and gap_to_opening[id(h)] is not None and gap_to_opening[id(h)] < MIN_COVER_MM - 0.001]
        if thin:
            add("thin_mask_beside_hole", thin,
                f"covered, but less than {MIN_COVER_MM} mm of mask lies between the hole and an opening: expect it to be open")
        free = [h for h in inside if not h.owner]
        if free:
            add("free_via_in_pad", free, "board vias the footprint does not know: a library update or a copy loses them")
        plugged_open = [h for h in judged if h.plugged and "open" in " ".join(states[id(h)])]
        if plugged_open:
            add("plugged_hole_open", plugged_open, "marked plugged, but the mask is open over it on at least one side")
        if rules is not None:
            _fab_checks(row, listed, rules, profile.via_processes, add, gaps)
        elif marked or any(h.plugged for h in listed):
            gaps["process_marks_without_a_manufacturer"] += 1
        del row["_mask_gap"]
        if detail:
            row["hole_list"] = [
                {
                    "at_mm": [round(v, 4) for v in h.at], "drill_mm": round(h.drill, 4), "owner": h.owner or "free via",
                    side: states[id(h)][0], other: states[id(h)][1], "under_paste": h in under_paste, "filled": h.filled,
                    "capped": h.capped, "plugged": sorted(h.plugged),
                    "gap_to_opening_mm": None if gap_to_opening[id(h)] is None else round(gap_to_opening[id(h)], 4),
                }
                for h in listed
            ]  # fmt: skip
        rows.append(row)

    changed: list[str] = []
    totals: dict[tuple, tuple[int, float]] = {}  # a pad can be several pieces: a decision counts the holes of all of them
    for f in findings:
        key = (f["pad"], f["side"], f["kind"])
        count, drill = totals.get(key, (0, 0.0))
        totals[key] = (count + f["holes"], max(drill, f["max_drill_mm"]))
    for f in findings:
        count, drill = totals[(f["pad"], f["side"], f["kind"])]
        single = copies[f.pop("_reference")] == 1
        for k, entry in enumerate(accepted):
            if (entry["pad"], entry["side"]) != (f["pad"], f["side"]) or f["kind"] not in entry["kinds"]:
                continue
            used.add(k)
            if count > entry["holes"] or drill > entry["max_drill_mm"] + 1e-6 or not single:
                changed.append(
                    f"{f['pad']} {f['side']} {f['kind']}: {entry['holes']} holes up to {entry['max_drill_mm']} mm accepted, now {count} up to "
                    f"{drill} mm" + ("" if single else "; the reference is used more than once"))
            else:
                f["accepted_reason"] = entry["reason"]
                break
    unused = [accepted[k] for k in range(len(accepted)) if k not in used] if references is None else []
    findings.sort(key=lambda f: ("accepted_reason" in f, KINDS.index(f["kind"].split(":")[0]), f["pad"], f["side"]))
    open_findings = [f for f in findings if "accepted_reason" not in f]
    if len(pieces) == unopened:
        gaps["nothing_checked"] += 1
    if unmeasured:
        gaps["unmeasured"] += len(unmeasured)
    if unknown_patterns:
        gaps["unknown_patterns"] += len(unknown_patterns)
    status = ("findings" if open_findings else "incomplete" if gaps else "findings_accepted" if findings else "none_found")
    # nothing at all that could be an SMD pad: not one that was read, not one whose copper could not be (issue 842)
    pasted = any(openings[paste].parts for _cu, _mask, paste in _SIDES.values())  # paste solders something, pad or not
    no_smd = {} if board["pieces"] or board["unread_copper"] or unmeasured or pasted else {"no_smd_pad": True}
    if "nothing_checked" in gaps and not no_smd:  # named, for a person who looks instead (issue 842)
        pasted_pins = {h.owner for h in holes if h.owner and h.own_paste and wanted(h.owner.rsplit(".", 1)[0])}
        unread = {u["item"] for u in board["unread_copper"] if wanted(u["reference"])}
        no_smd = {"pads_not_judged": sorted(closed_pads | pasted_pins | unread)}
    return {
        "status": status,
        "summary": {
            **no_smd,
            "smd_pads_checked": len(pieces) - unopened, "copper_without_an_opening": unopened, "pads_with_holes": len(rows), "findings": len(open_findings),
            "accepted": len(findings) - len(open_findings), "holes_marked_filled_or_capped": marked_total,
            "coverage_complete": not gaps, "coverage_gaps": sorted(gaps),
        },
        **capped("findings", findings, detail),
        **capped("pads", sorted(rows, key=lambda r: (-r["under_paste"], -r["holes"], r["pad"])), detail, None),
        "large_pads_without_holes": {"min_pad_area_mm2": min_pad_area_mm2, "count": len(bare_large), "pads": sorted(bare_large)},
        "unmeasured": unmeasured,
        "unknown_patterns": unknown_patterns,
        "accepted_file": str(accepted_path(src)),
        "accepted_but_changed": sorted(set(changed)),
        "accepted_without_a_finding": unused,
        "assumptions": {
            "board_thickness_mm": thickness, "stencil_mm": stencil_mm, "metal_fraction": metal_fraction, "plating_mm": plating_mm,
        },
        "fab": None if rules is None else {
            "manufacturer": profile.id, "config_id": rules.config_id, "via_processes": profile.via_processes,
            "source_url": profile.source_url, "source_fetched_date": profile.source_fetched_date,
        },
        "not_checked": NOT_CHECKED,
    }  # fmt: skip
