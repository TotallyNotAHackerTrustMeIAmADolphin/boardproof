"""Eurocircuits fab-capability profile (2-layer, pattern class x drill class).

SOURCE OF RECORD
----------------
Values transcribed from section 8 of the research file
``docs/research/EUROCIRCUITS-FERTIGUNG.md`` in the downstream project
single-cell-battery-emulator (commit 8b20cb9), which read Eurocircuits'
classification chart and guideline pages on 2026-12-03 (build ticket 324).
The pattern and drill class limits below were compared again on 2026-12-29
(issue 763) with the chart "EC-classification-ENGLISH-5-2024-V3", dated
07/05/2024, linked from the classification page.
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

from .models import FabDesignRules, ManufacturerProfile

_GUIDE = "https://www.eurocircuits.com/technical-guidelines/pcb-design-guidelines/"
_URL = _GUIDE + "classification/"
_DRILLED = _GUIDE + "drilled-holes/"
_COPPER = _GUIDE + "copper-layers/"
_LEGEND = _GUIDE + "legend-print/"
_MASK = _GUIDE + "soldermask/"
_POOL = "https://www.eurocircuits.com/services/standard-pool/"
_FETCHED = "2026-12-03"

_MECH = _GUIDE + "mechanical-layer/"
# verbatim: "The smallest slot width is 0.50mm finished size (ENDSIZE)." (mechanical layer page, read 2026-12-29).
# The page gives no other rule for a slot's size, for plated and unplated alike; the ring of a plated slot is a
# plated hole's ("Slots with a copper on the top and bottom layer will treated as PTH").
SLOT_MIN_WIDTH_MM = 0.50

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
