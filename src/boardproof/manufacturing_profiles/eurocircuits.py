"""Eurocircuits fab-capability profile (2-layer, pattern class x drill class).

SOURCE OF RECORD
----------------
Values transcribed from section 8 of the research file
``docs/research/EUROCIRCUITS-FERTIGUNG.md`` in the downstream project
single-cell-battery-emulator (commit 8b20cb9), which read Eurocircuits'
classification chart and guideline pages on 2026-12-03 (build ticket 324).
Values the pages do not publish are ``None`` with a ``NOT STATED`` note.

config_id: ``2layer_<18um|35um|70um>_pattern<3..9>_drill<A..E>``. There is no
default class: a missing config_id is refused, and so is a combination
Eurocircuits does not make (with the reason).

Annular ring: Eurocircuits measures the outer annular ring (OAR) against the
drill TOOLSIZE, which is the finished hole + 0.10 mm for a PTH. This project
compares ``min_annular_ring_mm`` against the finished hole, so the stored value
is the published OAR + 0.05 mm (half the tool oversize).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .models import FabDesignRules, ManufacturerProfile

_GUIDE = "https://www.eurocircuits.com/technical-guidelines/pcb-design-guidelines/"
_URL = _GUIDE + "classification/"
_DRILLED = _GUIDE + "drilled-holes/"
_COPPER = _GUIDE + "copper-layers/"
_LEGEND = _GUIDE + "legend-print/"
_MASK = _GUIDE + "soldermask/"
_POOL = "https://www.eurocircuits.com/services/standard-pool/"
_FETCHED = "2026-12-03"

# PTH tool size = finished hole + this; the ring radius therefore grows by half.
TOOL_OVERSIZE_MM = 0.10

COPPER_OZ = {"18um": 0.5, "35um": 1.0, "70um": 2.0}
# pattern -> (trace width, spacing, OAR against TOOLSIZE), classification chart.
PATTERN = {
    3: (0.250, 0.250, 0.200),
    4: (0.200, 0.200, 0.150),
    5: (0.175, 0.175, 0.150),
    6: (0.150, 0.150, 0.125),
    7: (0.125, 0.125, 0.125),
    8: (0.100, 0.100, 0.100),
    9: (0.090, 0.090, 0.100),
}
# drill -> (min finished PTH = via drill, min NPTH).
DRILL = {
    "A": (0.50, 0.60),
    "B": (0.35, 0.45),
    "C": (0.25, 0.35),
    "D": (0.15, 0.25),
    "E": (0.10, 0.20),
}
# Board thickness limit per drill class: not a FabDesignRules field, noted only.
DRILL_MAX_THICKNESS_MM = {"A": 3.20, "B": 3.20, "C": 2.40, "D": 2.00, "E": 1.60}


def _not_stated(url: str) -> str:
    return f"NOT STATED on {url} (fetched {_FETCHED}) - recorded as None, not guessed"


def finished_hole_ring(oar_against_tool_mm: float) -> float:
    """OAR measured against TOOLSIZE -> the same ring measured against the finished hole."""
    return round(oar_against_tool_mm + TOOL_OVERSIZE_MM / 2, 4)


def _trace_and_space(copper: str, pattern: int) -> tuple[float, float, str]:
    width, space, _ = PATTERN[pattern]
    if copper == "35um" and pattern >= 8:
        return 0.125, 0.125, "35 um copper limits track and gap to >= 0.125 (the class value is not reachable)"
    if copper == "18um" and pattern == 9:
        return 0.090, 0.100, "18 um copper: minimum pattern 0.100 (OTT) / 0.090 (OTW), so gap >= 0.100"
    return width, space, "class value"


def _rules(copper: str, pattern: int, drill: str) -> FabDesignRules:
    width, space, ts_note = _trace_and_space(copper, pattern)
    oar_tool = PATTERN[pattern][2]
    ring = finished_hole_ring(oar_tool)
    pth, npth = DRILL[drill]
    via_diameter = round(pth + 2 * ring, 4)
    config_id = f"2layer_{copper}_pattern{pattern}_drill{drill}"
    ring_note = (
        f"DERIVED: chart OAR for pattern {pattern} is {oar_tool} mm measured against the drill "
        f"TOOLSIZE (finished hole + {TOOL_OVERSIZE_MM} mm for PTH, {_DRILLED}); stored against the "
        f"finished hole as {oar_tool} + {TOOL_OVERSIZE_MM / 2} = {ring} mm ({_URL})"
    )
    return FabDesignRules(
        config_id=config_id,
        description=(
            f"2-layer, {copper} base copper, pattern class {pattern}, drill class {drill} "
            f"(board thickness at most {DRILL_MAX_THICKNESS_MM[drill]} mm)"
        ),
        copper_weight_oz=COPPER_OZ[copper],
        min_trace_width_mm=width,
        min_trace_spacing_mm=space,
        min_via_diameter_mm=via_diameter,
        min_via_drill_mm=pth,
        min_annular_ring_mm=ring,
        min_via_annular_ring_mm=ring,
        min_pth_drill_mm=pth,
        min_npth_drill_mm=npth,
        min_via_hole_to_hole_mm=0.35,
        min_pad_hole_to_hole_mm=0.35,
        min_copper_to_edge_mm=0.25,
        min_copper_to_vcut_edge_mm=0.45,
        min_silkscreen_width_mm=0.10,
        min_silkscreen_text_height_mm=1.00,
        min_silkscreen_to_pad_mm=0.10,
        min_solder_mask_dam_mm=0.130,
        min_solder_mask_to_trace_mm=0.100,
        max_board_width_mm=580.0,
        max_board_height_mm=425.0,
        min_board_width_mm=5.0,
        min_board_height_mm=5.0,
        field_notes={
            "min_trace_width_mm": f'chart row "OTW", pattern {pattern}: {ts_note} ({_URL})',
            "min_trace_spacing_mm": f'chart row "OTT-OTP-OPP", pattern {pattern}: {ts_note} ({_URL})',
            "min_annular_ring_mm": ring_note,
            "min_via_annular_ring_mm": (
                f'DERIVED, equal to min_annular_ring_mm: "All Via Holes are Plated Through Holes" '
                f"({_DRILLED}); no separate via row. {ring_note}"
            ),
            "min_via_diameter_mm": (
                f"DERIVED: finished hole {pth} + 2 x ring {ring} = TOOLSIZE {round(pth + TOOL_OVERSIZE_MM, 4)} "
                f"+ 2 x OAR {oar_tool}"
            ),
            "min_via_drill_mm": f"DERIVED, equal to min_pth_drill_mm (vias are PTH, {_DRILLED})",
            "min_pth_drill_mm": f"chart drill class {drill}, finished hole ({_URL})",
            "min_npth_drill_mm": f"chart drill class {drill} ({_URL})",
            "max_pth_drill_mm": _not_stated(_DRILLED),
            "min_via_hole_to_hole_mm": (
                'verbatim: "The minimum drill hole to drill hole distance is 0.25mm (10mil), this is '
                'measured edge to edge of the drill TOOLSIZE." DERIVED finished 0.35 (two PTH, +0.05 '
                f"radius each); no separate via and pad value ({_DRILLED})"
            ),
            "min_pad_hole_to_hole_mm": f"as min_via_hole_to_hole_mm ({_DRILLED})",
            "min_copper_to_edge_mm": (
                f'verbatim: "0.25mm (10mil) on outer layers and 0.40mm (16mil) on inner layers", milled ({_COPPER})'
            ),
            "min_copper_to_vcut_edge_mm": f"0.450 for V-cut ({_COPPER})",
            "min_silkscreen_width_mm": f'verbatim: "0.10mm (4mil)" ({_LEGEND})',
            "min_silkscreen_text_height_mm": f'verbatim: "1.00mm (39.5mil)" ({_LEGEND})',
            "min_silkscreen_to_pad_mm": (
                f'verbatim: "Exposed copper (or surface finished copper): 0.100mm" ({_LEGEND})'
            ),
            "min_solder_mask_dam_mm": (
                f'"0.075mm" (DI) / "0.130mm" (PI); the larger PI value is stored because the '
                f"process is the fab's choice ({_MASK})"
            ),
            "min_solder_mask_to_trace_mm": (
                f"mask opening to copper 0.030 (DI) / 0.100 (PI); the PI value is stored ({_MASK})"
            ),
            "min_pad_size_mm": _not_stated(_POOL) + " (PCB proto states a relative pad size only)",
            "recommended_annular_ring_mm": _not_stated(_URL),
            "max_board_width_mm": f"standard pool 580 x 425 mm, 2 layers ({_POOL})",
            "max_board_height_mm": f"standard pool 580 x 425 mm, 2 layers ({_POOL})",
            "min_board_width_mm": f"standard pool 5 x 5 mm; PCB proto 20 x 20 mm ({_POOL})",
            "min_board_height_mm": f"standard pool 5 x 5 mm; PCB proto 20 x 20 mm ({_POOL})",
        },
    )


def _offered(copper: str, pattern: int) -> bool:
    return not (copper == "70um" and pattern >= 5)


_CONFIGS = {
    r.config_id: r
    for r in (
        _rules(c, p, d) for c in COPPER_OZ for p in PATTERN for d in DRILL if _offered(c, p)
    )
}


def _refused() -> dict[str, str]:
    refused = {}
    for c in COPPER_OZ:
        for p in (*PATTERN, 10):
            for d in (*DRILL, "F"):
                cid = f"2layer_{c}_pattern{p}_drill{d}"
                if p == 10:
                    refused[cid] = "pattern class 10 is not made"
                elif d == "F":
                    refused[cid] = "drill class F is not offered"
                elif not _offered(c, p):
                    refused[cid] = "70 um copper needs pattern 0.200 or wider (pattern 3 or 4 only)"
    return refused


EUROCIRCUITS_PROFILE = ManufacturerProfile(
    id="eurocircuits",
    display_name="Eurocircuits",
    website="https://www.eurocircuits.com",
    source_url=_URL,
    source_fetched_date=_FETCHED,
    aliases=("eurocircuits.com", "euro-circuits"),
    supported_layer_count_min=2,
    supported_layer_count_max=2,
    supported_layer_counts_note=(
        "Only 2-layer rule sets are modelled. Every request needs an explicit config_id "
        "2layer_<18um|35um|70um>_pattern<3..9>_drill<A..E>; there is no default class."
    ),
    configs=_CONFIGS,
    refused_configs=_refused(),
    notes=(
        "min_annular_ring_mm is stored against the finished hole: Eurocircuits' OAR "
        "(measured against TOOLSIZE = finished PTH + 0.10 mm) plus 0.05 mm.",
        "Drill class limits board thickness (A/B 3.20, C 2.40, D 2.00, E 1.60 mm); pooled "
        "thicknesses 1.00/1.55/2.40, with D and E only 1.00/1.55.",
        "PCB proto: 18 um outer copper only, no pattern 7 to 9, no drill D or E, board "
        "20 x 20 to 580 x 425 mm; values here are the standard pool ones.",
    ),
)

_DRILL_ORDER = ("A", "B", "C", "D", "E")
_EPS = 1e-9
_PCB_PROTO_MAX_PATTERN = 6
_PCB_PROTO_DRILLS = frozenset({"A", "B", "C"})


def _pattern_for_width(copper: str, width_mm: float) -> int | None:
    for p in sorted(PATTERN):
        if _offered(copper, p) and width_mm + _EPS >= _trace_and_space(copper, p)[0]:
            return p
    return None


def _pattern_for_spacing(copper: str, spacing_mm: float) -> int | None:
    for p in sorted(PATTERN):
        if _offered(copper, p) and spacing_mm + _EPS >= _trace_and_space(copper, p)[1]:
            return p
    return None


def _pattern_for_ring(copper: str, ring_mm: float) -> int | None:
    for p in sorted(PATTERN):
        if _offered(copper, p) and ring_mm + _EPS >= finished_hole_ring(PATTERN[p][2]):
            return p
    return None


def _drill_for(drill_mm: float, *, npth: bool) -> str | None:
    idx = 1 if npth else 0
    for d in _DRILL_ORDER:
        if drill_mm + _EPS >= DRILL[d][idx]:
            return d
    return None


def _node_nums(node: Any) -> list[float] | None:
    from boardproof import raw_geometry

    vals = list(node.values)
    if not vals:
        return None
    try:
        return [float(raw_geometry.num(v, node.name)) for v in vals]
    except Exception:
        return None


def _parse_pad_drill(drill_node: Any) -> tuple[float, float] | None:
    from boardproof import raw_geometry

    vals = [str(v).strip('"') for v in drill_node.values]
    if not vals:
        return None
    try:
        if vals[0] == "oval":
            if len(vals) < 3:
                return None
            return float(raw_geometry.num(vals[1], "drill")), float(raw_geometry.num(vals[2], "drill"))
        d = float(raw_geometry.num(vals[0], "drill"))
        return d, d
    except Exception:
        return None


def _copper_layer_count(root: Any) -> int | None:
    from boardproof import raw_geometry

    layers_node = raw_geometry.child(root, "layers")
    if layers_node is None:
        return None
    count = 0
    for child in layers_node.children:
        if child.is_atom:
            continue
        vals = [str(v).strip('"') for v in child.values]
        if vals and vals[0].endswith(".Cu"):
            count += 1
    return count


def _safe_int_net(net_node: Any) -> int | None:
    if net_node is None or not net_node.values:
        return None
    try:
        return int(str(net_node.values[0]).strip('"'))
    except (TypeError, ValueError):
        return None


def _drill_offset(drill_node: Any) -> tuple[float, float]:
    from boardproof import raw_geometry

    offset_node = raw_geometry.child(drill_node, "offset")
    vals = _node_nums(offset_node) if offset_node is not None else None
    if vals and len(vals) >= 2:
        return abs(vals[0]), abs(vals[1])
    return 0.0, 0.0


def _board_clearance_rule(pcb_path: Path) -> tuple[float | None, str | None, str | None]:
    """Return ``(clearance_mm, source_label, error_reason)`` from the board's declared rules.

    Takes the **minimum** positive clearance across ``project_rules_raw``, ``netclasses``, and
    ``custom_rules`` (not ``effective_rules``, which resolves most-restrictive-wins via ``max``),
    because the tightest spacing permitted anywhere on the board governs the fab pattern class.
    Fails closed whenever ``read_board_design_rules`` returns a status other than ``"complete"``.
    """
    from .board_rules import read_board_design_rules

    rules = read_board_design_rules(pcb_path)
    if rules.get("status") != "complete":
        return None, None, str(rules.get("reason") or f"board design rules status is {rules.get('status')!r}")

    candidates: list[tuple[float, str]] = []

    def _add(val: Any, source: str) -> None:
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
            candidates.append((float(val), source))

    project_rules = rules.get("project_rules_raw") or {}
    if isinstance(project_rules, dict):
        _add(project_rules.get("min_clearance"), "board_project_rules")

    for nc in rules.get("netclasses") or []:
        if isinstance(nc, dict):
            _add(nc.get("clearance_mm"), f"board_netclass:{nc.get('name') or '?'}")

    for rule in rules.get("custom_rules") or []:
        if isinstance(rule, dict) and rule.get("constraint_type") == "clearance":
            label = rule.get("name") or rule.get("constraint_type")
            _add(rule.get("min_mm"), f"board_custom_rule:{label}")

    if not candidates:
        return None, None, None
    best = min(candidates, key=lambda pair: pair[0])
    return best[0], best[1], None


def derive_eurocircuits_class(
    pcb_path: str | Path,
    *,
    copper: str = "35um",
) -> dict[str, Any]:
    """Derive the Eurocircuits 2-layer pattern class and drill class from raw board S-expressions.

    Reads tracks/arcs (``width``), vias (``drill`` and finished-hole annular ring
    ``(size - drill) / 2``), through-hole/NPTH pads (raw ``size`` and ``drill``), and the
    board's declared clearance rule (never geometric copper-to-copper spacing, which is
    explicitly listed in ``not_measured``). Names every governing item in ``causes``.
    """
    from pathlib import Path as _Path

    from boardproof import raw_geometry, write_layer

    if copper not in COPPER_OZ:
        return {"status": "error", "reason": f"unsupported copper {copper!r}; expected one of {sorted(COPPER_OZ)}"}
    path = _Path(pcb_path)
    if not path.is_file():
        return {"status": "error", "reason": f"board file not found: {path}"}

    try:
        root = write_layer.load(path)
    except Exception as exc:
        return {"status": "incomplete", "reason": f"could not parse board file: {exc}"}

    layer_count = _copper_layer_count(root)
    if layer_count != 2:
        return {
            "status": "incomplete",
            "reason": f"Eurocircuits profile models 2-layer boards only (found {layer_count} copper layers)",
            "copper": copper,
            "layer_count": layer_count,
        }

    pattern_reqs: list[dict[str, Any]] = []
    drill_reqs: list[dict[str, Any]] = []
    unparsed: list[str] = []

    def _add_pattern(kind: str, value_mm: float, req_cls: int | None, detail: dict[str, Any]) -> None:
        pattern_reqs.append({"kind": kind, "value_mm": round(value_mm, 6), "pattern_class": req_cls, **detail})

    def _add_drill(kind: str, value_mm: float, req_cls: str | None, detail: dict[str, Any]) -> None:
        drill_reqs.append({"kind": kind, "value_mm": round(value_mm, 6), "drill_class": req_cls, **detail})

    # Tracks and arcs: width
    for node in root.children:
        if node.is_atom or node.name not in ("segment", "arc"):
            continue
        w_node = raw_geometry.child(node, "width")
        w_vals = _node_nums(w_node) if w_node is not None else None
        if not w_vals:
            unparsed.append(f"{node.name} missing readable (width ...)")
            continue
        width = w_vals[0]
        layer_node = raw_geometry.child(node, "layer")
        net_node = raw_geometry.child(node, "net")
        start_node = raw_geometry.child(node, "start")
        _add_pattern(
            f"{node.name}_width",
            width,
            _pattern_for_width(copper, width),
            {
                "layer": str(layer_node.values[0]).strip('"') if layer_node and layer_node.values else None,
                "net": _safe_int_net(net_node),
                "at_mm": _node_nums(start_node) if start_node is not None else None,
            },
        )

    # Vias: drill and finished-hole annular ring
    for node in root.children:
        if node.is_atom or node.name != "via":
            continue
        s_node = raw_geometry.child(node, "size")
        d_node = raw_geometry.child(node, "drill")
        at_node = raw_geometry.child(node, "at")
        net_node = raw_geometry.child(node, "net")
        s_vals = _node_nums(s_node) if s_node is not None else None
        d_vals = _node_nums(d_node) if d_node is not None else None
        if not s_vals or not d_vals:
            unparsed.append("via missing readable (size ...) or (drill ...)")
            continue
        size, drill = s_vals[0], d_vals[0]
        ring = (size - drill) / 2.0
        info = {
            "at_mm": _node_nums(at_node)[:2] if at_node is not None and _node_nums(at_node) else None,
            "net": _safe_int_net(net_node),
            "size_mm": round(size, 6),
            "drill_mm": round(drill, 6),
        }
        _add_drill("via_drill", drill, _drill_for(drill, npth=False), info)
        _add_pattern("via_annular_ring", ring, _pattern_for_ring(copper, ring), info)

    # Footprints: thru_hole and np_thru_hole pads
    for fp in root.children:
        if fp.is_atom or fp.name != "footprint":
            continue
        ref = raw_geometry.reference_of(fp)
        for pad in fp.children:
            if pad.is_atom or pad.name != "pad" or len(pad.values) < 2:
                continue
            pad_num = str(pad.values[0]).strip('"')
            pad_type = str(pad.values[1]).strip('"')
            if pad_type not in ("thru_hole", "np_thru_hole"):
                continue
            d_node = raw_geometry.child(pad, "drill")
            parsed_d = _parse_pad_drill(d_node) if d_node is not None else None
            if parsed_d is None:
                unparsed.append(f"{ref}.{pad_num} ({pad_type}) missing readable (drill ...)")
                continue
            dx, dy = parsed_d
            min_drill = min(dx, dy)
            info = {"pad": f"{ref}.{pad_num}", "pad_type": pad_type}
            _add_drill(f"{pad_type}_drill", min_drill, _drill_for(min_drill, npth=(pad_type == "np_thru_hole")), info)
            if pad_type == "thru_hole":
                s_node = raw_geometry.child(pad, "size")
                s_vals = _node_nums(s_node) if s_node is not None else None
                if not s_vals or len(s_vals) < 2:
                    unparsed.append(f"{ref}.{pad_num} (thru_hole) missing readable (size ...)")
                    continue
                ox, oy = _drill_offset(d_node)
                ring = min((s_vals[0] - dx) / 2.0 - ox, (s_vals[1] - dy) / 2.0 - oy)
                _add_pattern("pad_annular_ring", ring, _pattern_for_ring(copper, ring), {**info, "size_mm": s_vals[:2]})

    # Declared clearance rule (not geometric spacing)
    clr_mm, clr_src, clr_err = _board_clearance_rule(path)
    if clr_err:
        unparsed.append(f"clearance_rule: {clr_err}")
    elif clr_mm is not None:
        _add_pattern("clearance_rule", clr_mm, _pattern_for_spacing(copper, clr_mm), {"source": clr_src})

    pattern_oob = [r for r in pattern_reqs if r["pattern_class"] is None]
    drill_oob = [r for r in drill_reqs if r["drill_class"] is None]
    valid_patterns = [r["pattern_class"] for r in pattern_reqs if r["pattern_class"] is not None]
    valid_drills = [r["drill_class"] for r in drill_reqs if r["drill_class"] is not None]
    pattern_class = max(valid_patterns) if valid_patterns else 3
    drill_class = max(valid_drills, key=_DRILL_ORDER.index) if valid_drills else "A"

    pattern_causes = pattern_oob or [r for r in pattern_reqs if r["pattern_class"] == pattern_class]
    drill_causes = drill_oob or [r for r in drill_reqs if r["drill_class"] == drill_class]

    incomplete_reasons: list[str] = []
    if unparsed:
        incomplete_reasons.append(f"{len(unparsed)} unreadable item(s)")
    if pattern_oob:
        incomplete_reasons.append(f"{len(pattern_oob)} item(s) require a pattern class tighter than Eurocircuits offers for {copper}")
    if drill_oob:
        incomplete_reasons.append(f"{len(drill_oob)} item(s) require a drill class tighter than Eurocircuits offers (class E)")

    status = "incomplete" if incomplete_reasons else "ok"
    config_id = f"2layer_{copper}_pattern{pattern_class}_drill{drill_class}" if status == "ok" else None
    pcb_proto_eligible = (
        status == "ok"
        and copper == "18um"
        and pattern_class <= _PCB_PROTO_MAX_PATTERN
        and drill_class in _PCB_PROTO_DRILLS
    )
    return {
        "status": status,
        "copper": copper,
        "layer_count": layer_count,
        "pattern_class": None if pattern_oob else pattern_class,
        "drill_class": None if drill_oob else drill_class,
        "config_id": config_id,
        "pcb_proto_eligible": pcb_proto_eligible,
        "causes": {
            "pattern": pattern_causes,
            "drill": drill_causes,
        },
        "unparsed_items": unparsed,
        "incomplete_reasons": incomplete_reasons,
        "not_measured": [
            "Copper-to-copper spacing is taken from the board's declared clearance rule, not re-measured geometrically.",
            "Copper zone min_thickness, thermal_bridge_width, and zone clearance are not checked.",
            "Eurocircuits generic R/C part numbers (GPR/GPC), MPN spelling and rotation offsets require Eurocircuits' published tables.",
        ],
    }
