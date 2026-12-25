"""report_zone_corners (GitHub issue 630) on simple_led, read-only: no kicad-cli."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from boardproof import zone_corners as zc, zone_outline_edit as zo
from tests.test_zone_outline_edit import A, B, LEFT, RIGHT, _board, _zone

VCC = (1, "VCC")
KEEP = "(keepout (tracks not_allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed))"


def _hole(ref: str, x: float, y: float, *, lib: str = "MountingHole:MountingHole_3.2mm_M3", pads: str = "") -> str:
    pads = pads or '(pad "" np_thru_hole circle (at 0 0) (size 3.2 3.2) (drill 3.2) (layers "*.Cu" "*.Mask"))'
    return f'(footprint "{lib}" (layer "F.Cu") (uuid "fp-{ref}") (at {x} {y}) (property "Reference" "{ref}" (at 0 0) (layer "F.SilkS")) {pads})'


def _part(x: float, y: float, turn: float = 0, ref: str = "U9", uid: str = "u9") -> str:
    """Pad 1 (1 x 2 mm) at the origin and the round pad 2 (diameter 1) 4 mm to the right of it, turned with the part."""
    return (f'(footprint "Test:Two" (layer "B.Cu") (uuid "{uid}") (at {x} {y} {turn}) (property "Reference" "{ref}" (at 0 0) (layer "B.SilkS")) '
            f'(pad "1" smd rect (at 0 0 {turn}) (size 1 2) (layers "B.Cu") (net 3 "GND")) (pad "2" smd circle (at 4 0 {turn}) (size 1 1) (layers "B.Cu"))'
            f'(pad "" smd rect (at 0 6 {turn}) (size 1 1) (layers "B.Paste")))')


def _poly(*points: tuple) -> str:
    return "(polygon (pts " + " ".join(f"(xy {x} {y})" for x, y in points) + "))"


def _round(pcb: Path, **kw) -> dict:
    result = zc.report_zone_corners(pcb, **kw)
    assert result["status"] == "measured", result
    return result["round_holes"]


# a corner notch round (141, 83): straight lines at x = 145 and y = 87, 4 mm from the middle, a bevel between them
CRUDE = _poly((145, 79), (147, 79), (147, 96), (137, 96), (137, 87), (144, 87), (145, 86))


def test_a_crude_cut_out_is_found_with_its_distances(tmp_path: Path) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT, name="left", polygon=CRUDE), extra=(_hole("H1", 141, 83),))
    before = pcb.read_bytes()
    found = _round(pcb)
    [row] = found["not_concentric"]
    bevel = 7 / math.sqrt(2)  # from (141, 83) to the line x + y = 231
    assert row == {"hole": "H1", "middle": [141, 83], "zone": A, "name": "left", "net": "GND", "layers": ["B.Cu"], "corner_count": 4, "corners_off_count": 4,
                   "smallest_mm": 4.0, "largest_mm": round(math.hypot(4, 4), 4), "next_corner_mm": round(math.hypot(6, 4), 4)}
    assert bevel > 4 and found["holes"] == 1 and found["not_concentric_count"] == 1 and pcb.read_bytes() == before
    full = _round(pcb, detail=True)["not_concentric"][0]["corners"]
    assert sorted(c[:2] for c in full) == [[137, 87], [144, 87], [145, 79], [145, 86]] and full[0][2] == round(math.hypot(4, 4), 4)


def test_the_middle_of_a_straight_line_counts_not_only_the_corners(tmp_path: Path) -> None:
    """A square cut-out: its four corners lie at one distance from the middle."""
    slit = _poly((137, 79), (147, 79), (147, 96), (137, 96), (137, 89), (139, 89), (139, 90), (145, 90), (145, 84), (139, 84), (139, 88.9), (137, 88.9))
    [row] = _round(_board(tmp_path, _zone(A, LEFT, polygon=slit), extra=(_hole("H1", 142, 87),)), within_mm=4.5)["not_concentric"]
    assert row["smallest_mm"] == 3 and row["largest_mm"] == round(math.hypot(3, 3), 4)


def test_a_circle_cut_by_the_edit_tool_lies_within_the_tolerance(tmp_path: Path) -> None:
    ring = zo._with_circle([(137, 79), (147, 79), (147, 96), (137, 96)], "cut_circle", {"x": 140, "y": 80, "radius": 4})
    pcb = _board(tmp_path, _zone(A, LEFT, polygon=_poly(*ring)), extra=(_hole("H1", 140, 80),))
    found = _round(pcb, within_mm=4.1, tolerance_mm=0.02)
    assert found["not_concentric_count"] == 0 and found["within_tolerance_count"] == 1, found
    assert _round(pcb, within_mm=4.1, tolerance_mm=0.005)["not_concentric_count"] == 1
    [row] = _round(pcb, within_mm=7.1)["not_concentric"]  # the corner of the zone at (147, 79) is in range too
    assert row["corners_off_count"] == 1 and row["corner_count"] > 10, row


def test_an_arc_is_measured_along_its_way(tmp_path: Path) -> None:
    """Both ends lie 4 mm from the middle, the arc between them bulges to 5 mm."""
    arc = "(polygon (pts (xy 137 79) (arc (start 137 83) (mid 142 87) (end 147 83)) (xy 147 79)))"
    [row] = _round(_board(tmp_path, _zone(A, LEFT, polygon=arc), extra=(_hole("H1", 142, 91.5),)))["not_concentric"]
    assert row["smallest_mm"] == pytest.approx(4.5, abs=0.006) and row["has_arcs"] is True


def test_which_holes_and_zones_are_read(tmp_path: Path) -> None:
    ring = ('(pad "1" thru_hole circle (at 0 0) (size 6 6) (drill 3.2) (layers "*.Cu") (net 3 "GND"))'
            '(pad "1" thru_hole circle (at 2.4 0) (size 0.8 0.8) (drill 0.5) (layers "*.Cu") (net 3 "GND"))')
    free = '(pad "7" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 1) (layers "*.Cu"))'
    tied = free.replace(")) ", ")").replace('(layers "*.Cu")', '(layers "*.Cu") (net 3 "GND")')
    pcb = _board(tmp_path, _zone(A, LEFT, polygon=CRUDE), _zone(B, RIGHT, VCC, extra=KEEP), extra=(
        _hole("H1", 141, 83, pads=ring), _hole("J8", 141, 83, lib="Test:Pin", pads=free), _hole("J9", 141, 83, lib="Test:Pin", pads=tied)))
    found = _round(pcb)
    assert [r["hole"] for r in found["not_concentric"]] == ["J8.7"]  # H1.1 is on the zone's net, J9.7 no hole of its own
    assert found["holes"] == 2 and found["pairs_on_the_same_net"] == 1 and found["small_holes_of_mounting_holes_left_out"] == 1
    assert zc.report_zone_corners(pcb)["left_out"]["rule_areas"] == 1


def test_the_nearly_round_cut_out_comes_first(tmp_path: Path) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT, polygon=CRUDE), extra=(_hole("H1", 141.5, 84.5), _hole("H2", 141, 83)))
    rows = _round(pcb)["not_concentric"]
    gaps = [r["largest_mm"] - r["smallest_mm"] for r in rows]
    assert len(rows) == 2 and gaps == sorted(gaps) and gaps[0] < gaps[1], rows


def test_a_covered_hole_and_a_line_without_a_corner_are_counted_as_such(tmp_path: Path) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT), extra=(_hole("H1", 139, 81), _hole("H2", 150, 87.5), _hole("H3", 158, 87.5)))
    found = _round(pcb, detail=True)
    assert [r["hole"] for r in found["not_cut_out"]] == ["H1"] and [r["hole"] for r in found["no_corner_in_range"]] == ["H2"]
    assert found["pairs_out_of_range"] == 1  # H3
    assert found["no_corner_in_range"][0]["smallest_mm"] == 3 and found["not_concentric_count"] == found["within_tolerance_count"] == 0


# the part stood at (141, 83): corners 0.5 mm beside pad 1, 0.5 mm beside pad 2 and far away from both
ROUND_PADS = _poly((140, 81.5), (146, 83), (146, 95), (137, 95))


def _behind(result: dict) -> list[tuple]:
    assert result["status"] == "measured", result
    return [(g["reference"], g["zone"], c["at"], c["pad"], c["old_mm"], c["now_mm"]) for g in result["left_behind"]["zones"] for c in g["corners"]]


def test_corners_round_the_old_pads_are_named(tmp_path: Path) -> None:
    zone = _zone(A, LEFT, polygon=ROUND_PADS)
    old, new = (_board(tmp_path / n, zone, extra=(_part(*at),)) for n, at in (("old", (141, 83)), ("new", (143, 83))))
    want = [("U9", A, [140, 81.5], "1", round(math.hypot(0.5, 0.5), 4), round(math.hypot(2.5, 0.5), 4)), ("U9", A, [146, 83], "2", 0.5, 0.5)]
    by_board = zc.report_zone_corners(new, before_pcb_path=old)
    assert _behind(by_board) == want and by_board["left_behind"]["corner_count"] == 2
    assert by_board["left_behind"]["footprints"] == [{"reference": "U9", "from": [141, 83, 0], "to": [143, 83, 0]}]
    assert by_board["left_behind"]["zones"][0]["corners"][0]["offset"] == [-1, -1.5]
    assert _behind(zc.report_zone_corners(new, moved=[{"reference": "U9", "x": 141, "y": 83}])) == want
    assert _behind(zc.report_zone_corners(new, moved=[{"reference": "U9", "x": 141, "y": 83}], pad_distance_mm=0.6)) == want[1:]
    assert _behind(zc.report_zone_corners(old, before_pcb_path=old)) == []


def test_a_turned_part_is_put_back_as_the_board_before_has_it(tmp_path: Path) -> None:
    zone = _zone(A, LEFT, polygon=_poly((141, 78), (142, 80), (142.5, 83), (146, 95), (137, 95)))
    old, new = (_board(tmp_path / n, zone, extra=(_part(141, 83, turn),)) for n, turn in (("old", 90), ("new", 0)))
    by_board, given = (zc.report_zone_corners(new, **kw) for kw in ({"before_pcb_path": old}, {"moved": [{"reference": "U9", "x": 141, "y": 83, "rotation": 90}]}))
    assert _behind(by_board) == _behind(given) and [r[2:5] for r in _behind(given)] == [([141, 78], "2", 0.5), ([142, 80], "2", round(math.hypot(1, 1) - 0.5, 4)), ([142.5, 83], "1", 0.5)]


def test_a_corner_moved_since_is_counted_and_a_part_that_is_gone_is_kept(tmp_path: Path) -> None:
    old = _board(tmp_path / "old", _zone(A, LEFT, polygon=ROUND_PADS), extra=(_part(141, 83),))
    moved = _board(tmp_path / "new", _zone(A, LEFT, polygon=ROUND_PADS.replace("(xy 146 83)", "(xy 146.2 83)")))
    result = zc.report_zone_corners(moved, before_pcb_path=old)
    assert [r[2:] for r in _behind(result)] == [([140, 81.5], "1", round(math.hypot(0.5, 0.5), 4), None)]
    assert result["left_behind"]["corners_new_since_before"] == 1 and result["left_behind"]["footprints"][0]["to"] is None


def test_parts_that_cannot_be_told_apart_make_it_incomplete(tmp_path: Path) -> None:
    zone = _zone(A, LEFT, polygon=ROUND_PADS)
    old = _board(tmp_path / "old", zone, extra=(_part(141, 83), _part(143, 90)))
    new = _board(tmp_path / "new", zone, extra=(_part(143, 83), _part(143, 90)))
    result = zc.report_zone_corners(new, before_pcb_path=old)
    assert result["status"] == "incomplete" and "U9, U9" in result["reason"]


@pytest.mark.parametrize(("kw", "reason"), [
    ({"within_mm": 0}, "within_mm must be a finite number above 0"), ({"tolerance_mm": -1}, "tolerance_mm must be a number from 0"),
    ({"tolerance_mm": "1"}, "tolerance_mm must be a finite number"), ({"moved": []}, "non-empty list"), ({"moved": [{"reference": "U9", "x": 1}]}, "'y'"),
    ({"moved": [{"reference": "U7", "x": 1, "y": 1}]}, "0 footprints have the reference 'U7'"),
    ({"moved": [{"reference": "U9", "x": 141, "y": 83}]}, "is at the place given as its old one"),
    ({"moved": [{"reference": "U9", "x": 1, "y": 1}, {"reference": "U9", "x": 2, "y": 1}]}, "named twice in moved: U9"),
    ({"moved": [{"reference": "U9", "x": 1, "y": 1}], "before_pcb_path": "x"}, "not both"),
])
def test_an_argument_is_refused_with_its_reason(tmp_path: Path, kw: dict, reason: str) -> None:
    result = zc.report_zone_corners(_board(tmp_path, _zone(A, LEFT), extra=(_part(141, 83),)), **kw)
    assert result["status"] == "error" and reason in result["reason"], result


def test_a_board_that_is_not_read_whole_is_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """KiCad does not load such a zone, so the write layer writes no such file: the reader's own refusal is raised here."""
    good, bad = _board(tmp_path / "1", _zone(A, LEFT)), _board(tmp_path / "2", _zone(B, LEFT))
    real = zc.raw_geometry.read_zones

    def read(root):
        zones = real(root)
        if any(z.uuid == B for z in zones):
            raise zc.raw_geometry.RawGeometryError("zone b1: unknown point token")
        return zones

    monkeypatch.setattr(zc.raw_geometry, "read_zones", read)
    for kw in ({"pcb_path": bad}, {"pcb_path": good, "before_pcb_path": bad}, {"pcb_path": tmp_path / "none.kicad_pcb"}):
        assert zc.report_zone_corners(**kw)["status"] == "incomplete"


def test_a_pin_on_a_net_of_its_own_is_an_unconnected_hole(tmp_path: Path) -> None:
    """KiCad gives an unconnected pin the net unconnected-(J8-Pad7)."""
    pads = '(pad "7" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 1) (layers "*.Cu") (net 9 "unconnected-(J8-Pad7)"))'
    pcb = _board(tmp_path, _zone(A, LEFT, polygon=CRUDE), extra=('(net 9 "unconnected-(J8-Pad7)")', _hole("J8", 141, 83, lib="Test:Pin", pads=pads)))
    found = _round(pcb)
    assert found["holes"] == 1 and [row["hole"] for row in found["not_concentric"]] == ["J8.7"]


def test_a_smaller_unplated_hole_of_a_mounting_hole_footprint_is_read(tmp_path: Path) -> None:
    pads = "".join(f'(pad "" np_thru_hole circle (at {x} 0) (size {d} {d}) (drill {d}) (layers "*.Cu"))' for x, d in ((-3, 3.2), (0, 2)))
    found = _round(_board(tmp_path, _zone(A, LEFT, polygon=CRUDE), extra=(_hole("H1", 141, 83, pads=pads),)))
    assert found["holes"] == 2 and [141, 83] in [row["middle"] for row in found["not_concentric"]]


def test_a_smaller_plated_hole_beside_the_pad_of_a_mounting_hole_is_read(tmp_path: Path) -> None:
    """Only a hole in the copper of the larger pad belongs to it; both pads here have no number."""
    pads = "".join(f'(pad "" thru_hole circle (at {x} 0) (size {d + 1} {d + 1}) (drill {d}) (layers "*.Cu"))' for x, d in ((-3.5, 3.2), (0, 2)))
    found = _round(_board(tmp_path, _zone(A, LEFT, polygon=CRUDE), extra=(_hole("H1", 141, 83, pads=pads),)))
    assert found["holes"] == 2 and [141, 83] in [row["middle"] for row in found["not_concentric"]]


def test_a_hole_in_the_box_of_a_pad_that_is_not_read_exactly_is_kept(tmp_path: Path) -> None:
    """The small hole lies in the box round the curve, not in its copper."""
    pads = ('(pad "1" thru_hole custom (at -4 0) (size 3.6 3.6) (drill 3.2) (layers "*.Cu") (options (clearance outline) (anchor circle)) '
            '(primitives (gr_curve (pts (xy 0 0) (xy 0 6) (xy 6 6) (xy 6 0)) (width 0.2))))'
            '(pad "1" thru_hole circle (at 0 1) (size 0.8 0.8) (drill 0.5) (layers "*.Cu"))')
    found = _round(_board(tmp_path, _zone(A, LEFT, polygon=CRUDE), extra=(_hole("H1", 141, 83, pads=pads),)))
    assert found["holes"] == 2 and [141, 84] in [row["middle"] for row in found["not_concentric"]]


def test_a_cut_out_drawn_as_a_second_polygon_is_measured(tmp_path: Path) -> None:
    inner = _poly((139, 84), (145, 84), (145, 90), (139, 90))
    outer = _poly((137, 79), (147, 79), (147, 96), (137, 96))
    [row] = _round(_board(tmp_path, _zone(A, LEFT, polygon=outer + " " + inner), extra=(_hole("H1", 142, 87),)), within_mm=4.5)["not_concentric"]
    assert row["smallest_mm"] == 3 and row["largest_mm"] == round(math.hypot(3, 3), 4) and row["corner_count"] == 4


def test_a_teardrop_is_left_out_and_counted(tmp_path: Path) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT, polygon=CRUDE, extra="(attr (teardrop (type padvia)))"), extra=(_hole("H1", 141, 83),))
    result = zc.report_zone_corners(pcb)
    assert result["left_out"]["teardrops"] == 1 and result["zones"] == 0 and result["round_holes"]["not_concentric"] == []


def test_a_part_flipped_in_place_has_moved(tmp_path: Path) -> None:
    zone = _zone(A, LEFT, polygon=ROUND_PADS)
    old, new = (_board(tmp_path / n, zone, extra=(text,)) for n, text in (("old", _part(141, 83)), ("new", _part(141, 83).replace('"B.', '"F.'))))
    result = zc.report_zone_corners(new, before_pcb_path=old)["left_behind"]
    assert result["corner_count"] == 2 and result["footprints"] == [{"reference": "U9", "from": [141, 83, 0], "to": [141, 83, 0], "flipped": True}]


def _one_pad(pad: str, x: float) -> str:
    return f'(footprint "Test:One" (layer "F.Cu") (uuid "u9") (at {x} 83) (property "Reference" "U9" (at 0 0) (layer "F.SilkS")) {pad})'


def test_a_pad_reaches_from_its_copper_not_from_its_hole(tmp_path: Path) -> None:
    pad = '(pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5 (offset 5 0)) (layers "*.Cu"))'
    zone = _zone(A, LEFT, polygon=_poly((146.7, 83), (146.7, 95), (137, 95)))
    old, new = (_board(tmp_path / n, zone, extra=(_one_pad(pad, x),)) for n, x in (("old", 141), ("new", 138)))
    assert [r[2:] for r in _behind(zc.report_zone_corners(new, before_pcb_path=old))] == [([146.7, 83], "1", 0.2, 3.2)]


def test_a_distance_to_a_pad_known_only_by_a_box_is_marked(tmp_path: Path) -> None:
    pad = ('(pad "1" smd custom (at 0 0) (size 0.5 0.5) (layers "F.Cu") (options (clearance outline) (anchor circle)) '
           '(primitives (gr_curve (pts (xy 0 0) (xy 0 3) (xy 3 3) (xy 3 0)) (width 0.2))))')
    pcb = _board(tmp_path, _zone(A, LEFT, polygon=_poly((145, 85.5), (146.7, 95), (137, 95))), extra=(_one_pad(pad, 138),))
    [corner] = zc.report_zone_corners(pcb, moved=[{"reference": "U9", "x": 141, "y": 83}])["left_behind"]["zones"][0]["corners"]
    assert corner["old_at_least"] is True and corner["now_at_least"] is True


def test_a_footprint_that_two_old_ones_match_is_unclear(tmp_path: Path) -> None:
    zone = _zone(A, LEFT, polygon=ROUND_PADS)
    old = _board(tmp_path / "old", zone, extra=(_part(141, 83, 0, "R71", "u1"), _part(141, 90, 0, "R72", "u2")))
    new = _board(tmp_path / "new", zone, extra=(_part(141, 83, 0, "R72", "u1"),))
    result = zc.report_zone_corners(new, before_pcb_path=old)
    assert result["status"] == "incomplete" and "R72" in result["reason"]


def test_the_text_states_what_an_arc_and_a_box_do_to_a_distance() -> None:
    for words in ("has_arcs", "0.005 mm", "old_at_least", "small_holes_of_mounting_holes_left_out"):
        assert words in zc.DESCRIPTION
