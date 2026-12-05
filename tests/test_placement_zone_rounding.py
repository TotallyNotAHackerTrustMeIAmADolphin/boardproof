"""Keepout zones embedded in a footprint move with it, at whole nanometres (issue 349).

KiCad 10 stores a footprint zone's points board-absolute; kicad_tools' position setter re-places
them. Checked on the raw (pts (xy ...)) tokens against the raw footprint (at ...) (hard rule 2):
every writer must keep each point's offset from the anchor and write no float noise.
"""

from __future__ import annotations

import math
import re

import pytest
from kicad_tools.sexp import parse_string

from boardproof import write_layer
from tests.test_placement_nm_rounding import LONG_DECIMALS, _tools

REFS = ("C1", "C2", "P5", "P6", "R1", "R2")
OFFSETS = ((-1.111111, -2.222222), (3.333333, -2.222222), (3.333333, 4.444444), (-1.111111, 4.444444))


def _footprints(text: str) -> dict[str, str]:
    out = {}
    for m in re.finditer(r"\n\t\(footprint .*?(?=\n\t\(|\n\)\s*$)", text, re.S):
        ref = re.search(r'\(property "Reference" "([^"]*)"', m.group(0))
        if ref:
            out[ref.group(1)] = m.group(0)
    return out


def _raw(pcb) -> dict[str, tuple[str, list[str]]]:
    """reference -> (raw anchor text, raw zone point texts)."""
    out = {}
    for ref, block in _footprints(pcb.read_text(encoding="utf-8")).items():
        at = re.search(r"\n\t\t\(at ([^)]*)\)", block).group(1)
        out[ref] = (at, re.findall(r"\((?:xy|start|mid|end) ([^)]*)\)", block.split("(zone", 1)[1]) if "(zone" in block else [])
    return out


def _pts(x: float, y: float, offsets) -> str:
    return " ".join(f"(xy {write_layer.format_number(round(x + dx, 6))} {write_layer.format_number(round(y + dy, 6))})" for dx, dy in offsets)


def _add_zones(pcb, refs=REFS, extra=lambda x, y: "", outline=lambda x, y: f"(polygon (pts {_pts(x, y, OFFSETS)}))") -> None:
    """A keepout zone per footprint in ``refs``, built through the write layer; ``extra`` and
    ``outline`` give the zone's tail tokens from the footprint's raw anchor."""
    root = write_layer.load(pcb)
    for fp in (c for c in root.children if not c.is_atom and c.name == "footprint"):
        ref = next(p.children[1].value for p in fp.children if not p.is_atom and p.name == "property" and p.children[0].value == "Reference")
        if ref not in refs:
            continue
        at = fp.find("at")
        x, y = float(str(at.children[0].value)), float(str(at.children[1].value))
        fp.append(parse_string(
            f'(zone (net 0) (net_name "") (layer "F.Cu") (uuid "z349-{ref}") (hatch edge 0.5) '
            f"(connect_pads (clearance 0)) (min_thickness 0.25) "
            f"(keepout (tracks not_allowed) (vias not_allowed) (pads allowed) (copperpour not_allowed) (footprints allowed)) "
            f"(fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) {outline(x, y)} {extra(x, y)})"
        ))
    write_layer.save(root, pcb)


@pytest.fixture
def ecc83_bare(kicad_demo):
    return kicad_demo("ecc83") / "ecc83-pp.kicad_pcb"


@pytest.fixture
def ecc83(ecc83_bare):
    _add_zones(ecc83_bare)
    return ecc83_bare


def _check(pcb, before) -> dict[str, tuple[str, list[str]]]:
    after = _raw(pcb)
    moved = {r: v for r, v in after.items() if r in REFS and v[0] != before[r][0]}
    assert moved, "the call moved nothing"
    print({r: (before[r], v) for r, v in moved.items()})  # the measurement, quoted in issue 349
    for ref, (at, pts) in moved.items():
        assert before[ref][0].split()[2:] == at.split()[2:], f"{ref} rotated; this test checks translation"
        assert len(pts) == len(OFFSETS), (ref, pts)
        ax, ay = map(float, at.split()[:2])
        bx, by = map(float, before[ref][0].split()[:2])
        for text, old in zip(pts, before[ref][1], strict=True):
            assert not LONG_DECIMALS.search(text), (ref, text)
            px, py = map(float, text.split())
            ox, oy = map(float, old.split())
            # the zone moved with the anchor, to the nanometre
            assert abs((px - ax) - (ox - bx)) < 1.5e-6 and abs((py - ay) - (oy - by)) < 1.5e-6, (ref, at, text, before[ref])
    return moved


def test_place_footprints_moves_zone_at_whole_nanometres(ecc83):
    before = _raw(ecc83)
    result = _tools()["place_footprints"](str(ecc83), [{"reference": "C1", "x": 0.1, "y": 16.3}])
    assert result["status"] == "ok", result
    assert set(_check(ecc83, before)) == {"C1"}


def test_snap_footprints_to_grid_moves_zone_at_whole_nanometres(ecc83):
    before = _raw(ecc83)
    result = _tools()["snap_footprints_to_grid"](str(ecc83), list(REFS), 0.1)
    assert result["status"] == "ok", result
    _check(ecc83, before)


def test_align_footprints_moves_zone_at_whole_nanometres(ecc83):
    before = _raw(ecc83)
    result = _tools()["align_footprints"](str(ecc83), ["P5", "P6", "R1", "R2"], "x", "min")
    assert result["status"] == "ok", result
    _check(ecc83, before)


def test_distribute_footprints_moves_zone_at_whole_nanometres(ecc83):
    before = _raw(ecc83)
    result = _tools()["distribute_footprints"](str(ecc83), ["P5", "R1", "R2", "P6"], "x")
    assert result["status"] == "ok", result
    _check(ecc83, before)


def test_pack_footprints_densely_moves_zone_at_whole_nanometres(ecc83):
    before = _raw(ecc83)
    result = _tools()["pack_footprints_densely"](str(ecc83), ["P5", "R1", "R2", "P6", "C1"], 0.2)
    assert result["status"] in ("ok", "partial"), result
    _check(ecc83, before)


def _check_c1(pcb, before, delta_deg: float = 0.0) -> None:
    """Every raw zone point of C1 kept its old offset from the anchor, turned by ``delta_deg``
    the way KiCad's RotatePoint does (Y-down), to 1.5 nm and with no float noise."""
    at, pts = _raw(pcb)["C1"]
    old_at, old_pts = before["C1"]
    print({"before": before["C1"], "after": (at, pts)})  # the measurement
    assert at != old_at and len(pts) == len(old_pts) > 0
    ax, ay = map(float, at.split()[:2])
    bx, by = map(float, old_at.split()[:2])
    a = math.radians(delta_deg)
    for text, old in zip(pts, old_pts, strict=True):
        assert not LONG_DECIMALS.search(text), text
        px, py = map(float, text.split())
        ox, oy = map(float, old.split())
        dx, dy = ox - bx, oy - by
        ex, ey = dx * math.cos(a) + dy * math.sin(a), -dx * math.sin(a) + dy * math.cos(a)
        assert abs(px - ax - ex) < 1.5e-6 and abs(py - ay - ey) < 1.5e-6, (at, text, old_at, old)


def test_filled_polygon_points_move_at_whole_nanometres(ecc83_bare):
    _add_zones(ecc83_bare, ("C1",), extra=lambda x, y: f'(filled_polygon (layer "F.Cu") (pts {_pts(x, y, OFFSETS[::-1])}))')
    before = _raw(ecc83_bare)
    assert len(before["C1"][1]) == 8
    result = _tools()["snap_footprints_to_grid"](str(ecc83_bare), ["C1"], 0.1)
    assert result["status"] == "ok", result
    _check_c1(ecc83_bare, before)


def _arc_outline(x: float, y: float) -> str:
    arc = " ".join(
        f"({k} {write_layer.format_number(round(x + dx, 6))} {write_layer.format_number(round(y + dy, 6))})"
        for k, (dx, dy) in zip(("start", "mid", "end"), OFFSETS[1:], strict=True)
    )
    return f"(polygon (pts {_pts(x, y, OFFSETS[:1])} (arc {arc})))"


def test_arc_points_of_a_zone_outline_move_at_whole_nanometres(ecc83_bare):
    _add_zones(ecc83_bare, ("C1",), outline=_arc_outline)
    before = _raw(ecc83_bare)
    assert len(before["C1"][1]) == 4
    result = _tools()["snap_footprints_to_grid"](str(ecc83_bare), ["C1"], 0.1)
    assert result["status"] == "ok", result
    _check_c1(ecc83_bare, before)


def test_rotating_a_footprint_turns_its_zone_about_the_anchor(ecc83):
    before = _raw(ecc83)
    assert before["C1"][0].endswith(" 90")
    result = _tools()["place_footprints"](str(ecc83), [{"reference": "C1", "x": 0.1, "y": 16.3, "rotation": 45}])
    assert result["status"] == "ok", result
    assert _raw(ecc83)["C1"][0] == "121.385 106.47 45"
    _check_c1(ecc83, before, delta_deg=45 - 90)
