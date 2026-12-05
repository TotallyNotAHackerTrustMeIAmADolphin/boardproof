"""Keepout zones embedded in a footprint move with it, at whole nanometres (issue 349).

KiCad 10 stores a footprint zone's points board-absolute; kicad_tools' position setter re-places
them. Checked on the raw (pts (xy ...)) tokens against the raw footprint (at ...) (hard rule 2):
every writer must keep each point's offset from the anchor and write no float noise.
"""

from __future__ import annotations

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
        out[ref] = (at, re.findall(r"\(xy ([^)]*)\)", block.split("(zone", 1)[1]) if "(zone" in block else [])
    return out


@pytest.fixture
def ecc83(kicad_demo):
    pcb = kicad_demo("ecc83") / "ecc83-pp.kicad_pcb"
    root = write_layer.load(pcb)
    for fp in (c for c in root.children if not c.is_atom and c.name == "footprint"):
        ref = next(p.children[1].value for p in fp.children if not p.is_atom and p.name == "property" and p.children[0].value == "Reference")
        if ref not in REFS:
            continue
        at = fp.find("at")
        x, y = float(str(at.children[0].value)), float(str(at.children[1].value))
        pts = " ".join(f"(xy {write_layer.format_number(round(x + dx, 6))} {write_layer.format_number(round(y + dy, 6))})" for dx, dy in OFFSETS)
        fp.append(parse_string(
            f'(zone (net 0) (net_name "") (layer "F.Cu") (uuid "z349-{ref}") (hatch edge 0.5) '
            f"(connect_pads (clearance 0)) (min_thickness 0.25) "
            f"(keepout (tracks not_allowed) (vias not_allowed) (pads allowed) (copperpour not_allowed) (footprints allowed)) "
            f"(fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon (pts {pts})))"
        ))
    write_layer.save(root, pcb)
    return pcb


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
