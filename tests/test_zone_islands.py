"""find_cut_off_zone_areas (src/boardproof/zone_islands.py; GitHub issue 294).

Fixture: the ``test_copper_path_check`` board (GND pads and vias, one IC) with a GND pour on F.Cu and on B.Cu and a
closed ring of VCC track on B.Cu. kicad-cli refills the copy (``--refill-zones --save-board``), so the stored fill
is KiCad's own: it removes the B.Cu pour inside the ring (no connection) while F.Cu stays filled there.
"""

from __future__ import annotations

import math
import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import kicad_cli, raw_geometry, write_layer, zone_islands

FIXTURES = Path(__file__).parent / "fixtures"
_SEG = '(segment (start {x1} {y1}) (end {x2} {y2}) (width 0.4) (layer "B.Cu") (net 1) (uuid "00000000-0000-4000-8000-{n:012d}"))'
RING = (145.0, 81.0, 153.0, 91.0)  # a closed VCC track on B.Cu, 8 x 10 mm, inside the board outline (136..161 x 77.5..97.5)


def _pour(layer: str, n: int, net=(3, "GND")) -> str:
    """A pour over most of the board outline; the stored fill comes from kicad-cli's refill."""
    return (
        f'(zone (net {net[0]}) (net_name "{net[1]}") (layer "{layer}") (uuid "00000000-0000-4000-8000-0000000000e{n}") (hatch edge 0.5) '
        "(connect_pads (clearance 0.5)) (min_thickness 0.25) (fill yes (thermal_gap 0.5) (thermal_bridge_width 0.5)) "
        "(polygon (pts (xy 137 79) (xy 160 79) (xy 160 96) (xy 137 96))))"
    )


def _ring(x1, y1, x2, y2, n=100) -> list[str]:
    pts = [(x1, y1), (x2, y1), (x2, y2), (x1, y2), (x1, y1)]
    return [_SEG.format(x1=a[0], y1=a[1], x2=b[0], y2=b[1], n=n + i) for i, (a, b) in enumerate(zip(pts, pts[1:], strict=False))]


def island_board(tmp_path: Path, *, ring=RING, refill: bool = True, extra: tuple = (), front: bool = True) -> Path:
    """simple_led (GND through-hole pads at 141,88.8 and 154.7,87.5) with GND pours on F.Cu and B.Cu and a VCC ring on B.Cu."""
    dest = tmp_path / "board"
    dest.mkdir(parents=True)
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_prl"):
        shutil.copy(FIXTURES / f"simple_led{suffix}", dest / f"simple_led{suffix}")
    pcb = dest / "simple_led.kicad_pcb"
    root = write_layer.load(pcb)
    for text in (*((_pour("F.Cu", 1),) if front else ()), _pour("B.Cu", 2), *(_ring(*ring) if ring else ()), *extra):
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    if refill:
        kicad_cli.refill_and_save(pcb)
    return pcb


def find(pcb: Path, **kw) -> dict:
    return zone_islands.find_cut_off_zone_areas(pcb, **kw)


def test_the_area_inside_the_ring_is_found_with_a_via_point(tmp_path: Path) -> None:
    report = find(island_board(tmp_path), nets=["GND"])
    assert report["status"] == "findings", report
    [area] = report["areas"]
    assert area["layer"] == "B.Cu" and area["net"] == "GND"
    assert 30 < area["area_mm2"] < 80  # inside the 8 x 10 ring, less the clearance on every side
    via = area["proposed_via"]
    assert via and 145 < via["x"] < 153 and 81 < via["y"] < 91 and via["connects_to_layer"] == "F.Cu"
    assert report["approximate"] is True and report["summary"]["coverage_complete"] is True


def test_a_board_with_no_enclosure_has_none_found_and_complete_coverage(tmp_path: Path) -> None:
    report = find(island_board(tmp_path, ring=None), nets=["GND"])
    assert report["status"] == "none_found" and report["areas"] == []
    assert report["summary"]["coverage_complete"] is True and report["summary"]["net_layers_checked"] == 2


def test_the_found_area_is_inside_the_ring_and_the_ring_sits_where_the_raw_tokens_say(tmp_path: Path) -> None:
    pcb = island_board(tmp_path)
    [area] = find(pcb)["areas"]  # nets omitted: every zone net
    x1, y1, x2, y2 = area["bbox"]
    rx1, ry1, rx2, ry2 = RING
    assert rx1 + 0.2 + 0.5 - 0.3 < x1 and x2 < rx2 - 0.2 - 0.5 + 0.3  # ring half width, zone clearance, one cell
    assert ry1 + 0.2 + 0.5 - 0.3 < y1 and y2 < ry2 - 0.2 - 0.5 + 0.3
    root = write_layer.load(pcb)  # cross-check against the raw (start ..) tokens of the ring segments
    starts = {(float(c.find("start").values[0]), float(c.find("start").values[1])) for c in root.children if not c.is_atom and c.name == "segment"}
    assert {(rx1, ry1), (rx2, ry1), (rx2, ry2), (rx1, ry2)} <= starts


def test_a_zone_with_no_stored_fill_is_incomplete_never_none_found(tmp_path: Path) -> None:
    report = find(island_board(tmp_path, refill=False), nets=["GND"])
    assert report["status"] == "incomplete" and report["areas"] == []
    assert report["summary"]["coverage_complete"] is False and "incomplete_zones" in report["summary"]["coverage_gaps"]
    assert all(r["status"] == "incomplete" and "no stored fill" in r["reasons"][0] for r in report["net_layers"])


def test_min_area_filters_small_areas(tmp_path: Path) -> None:
    pcb = island_board(tmp_path)
    assert find(pcb, min_area_mm2=47)["status"] == "findings"
    assert find(pcb, min_area_mm2=50)["status"] == "none_found"


def test_an_unknown_net_is_named_and_nothing_checked_is_not_none_found(tmp_path: Path) -> None:
    report = find(island_board(tmp_path), nets=["NOPE"])
    assert report["status"] == "nothing_checked" and report["unknown_nets"] == ["NOPE"]
    assert "unknown_nets" in report["summary"]["coverage_gaps"] and report["summary"]["coverage_complete"] is False


_KEEPOUT = (
    '(zone (net 0) (net_name "") (layers "F.Cu" "B.Cu") (uuid "00000000-0000-4000-8000-0000000000f1") (hatch edge 0.5) '
    "(connect_pads (clearance 0)) (min_thickness 0.25) "
    "(keepout (tracks allowed) (vias allowed) (pads allowed) (copperpour not_allowed) (footprints allowed)) "
    "(fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon (pts (xy 146 86) (xy 154 86) (xy 154 92) (xy 146 92))))"
)


def test_a_rule_area_that_forbids_copper_pour_is_not_a_cut_off_area(tmp_path: Path) -> None:
    pcb = island_board(tmp_path, ring=None, extra=(_KEEPOUT,))
    assert find(pcb)["status"] == "none_found"


def test_an_outline_with_an_arc_is_incomplete(tmp_path: Path) -> None:
    arc_zone = (
        '(zone (net 1) (net_name "VCC") (layer "B.Cu") (uuid "00000000-0000-4000-8000-0000000000f2") (hatch edge 0.5) '
        "(connect_pads (clearance 0.5)) (min_thickness 0.25) (fill yes (thermal_gap 0.5) (thermal_bridge_width 0.5)) "
        "(polygon (pts (xy 140 80) (xy 146 80) (arc (start 146 80) (mid 147 81) (end 146 82)) (xy 140 82))))"
    )
    report = find(island_board(tmp_path, ring=None, extra=(arc_zone,)), nets=["VCC"])
    assert report["status"] == "incomplete" and "arc" in report["net_layers"][0]["reasons"][0]


def test_bad_parameters_and_missing_file_are_errors(tmp_path: Path) -> None:
    pcb = island_board(tmp_path, refill=False)
    for kw in ({"min_area_mm2": 0}, {"grid_mm": 5}, {"margin_mm": -1}, {"via_size_mm": 0.3, "via_drill_mm": 0.3}, {"nets": []}, {"nets": [1]}):
        assert find(pcb, **kw)["status"] == "error", kw
    assert find(tmp_path / "missing.kicad_pcb")["status"] == "error"


def test_the_board_is_not_changed(tmp_path: Path) -> None:
    pcb = island_board(tmp_path)
    before = pcb.read_bytes()
    find(pcb)
    assert pcb.read_bytes() == before


def test_no_same_net_copper_under_the_area_on_another_layer_gives_no_via_point(tmp_path: Path) -> None:
    [area] = find(island_board(tmp_path, front=False), nets=["GND"])["areas"]
    assert area["proposed_via"] is None and "another layer" in area["reason"]


def test_a_pour_outline_beyond_the_board_edge_is_not_read_as_missing_copper(tmp_path: Path) -> None:
    wide = _pour("F.Cu", 1).replace("(xy 137 79) (xy 160 79) (xy 160 96) (xy 137 96)", "(xy 125 70) (xy 175 70) (xy 175 105) (xy 125 105)")
    pcb = island_board(tmp_path, ring=None, extra=(wide.replace("F.Cu", "B.Cu").replace("e1", "e9"),))
    assert find(pcb, nets=["GND"])["status"] == "none_found"


def test_a_cut_out_in_the_board_is_not_read_as_missing_copper(tmp_path: Path) -> None:
    slot = '(gr_rect (start 146 86) (end 152 90) (stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts") (uuid "00000000-0000-4000-8000-0000000000f3"))'
    assert find(island_board(tmp_path, ring=None, extra=(slot,)), nets=["GND"])["status"] == "none_found"


def _widen_top(pcb: Path, width: float) -> None:
    """Move the top edge of the B.Cu pour outline up by ``width`` mm (the stored fill stays) and the board edge far away: a candidate
    strip of that width next to the fill's edge."""
    root = write_layer.load(pcb)
    for zone in [n for n in root.children if not n.is_atom and n.name == "zone" and n.find("layer").values[0] == "B.Cu"]:
        for xy in zone.find("polygon").find("pts").find_all("xy"):
            if float(xy.values[1]) == 79.0:
                write_layer.set_number(xy, 1, 79.0 - width)
    write_layer.set_number(next(n for n in root.children if not n.is_atom and n.name == "gr_rect").find("start"), 1, 70.0)
    write_layer.save(root, pcb)


def test_a_fill_edge_off_the_grid_is_not_read_as_an_area(tmp_path: Path) -> None:
    """A 0.75 mm strip between the fill and the outline: the one-cell dilation of the covered cells keeps it out (17 mm2 without it)."""
    pcb = island_board(tmp_path, ring=None)
    _widen_top(pcb, 0.75)
    assert find(pcb, nets=["GND"])["status"] == "none_found"


def test_a_strip_one_millimetre_wide_next_to_the_fill_is_an_area(tmp_path: Path) -> None:
    pcb = island_board(tmp_path, ring=None)
    _widen_top(pcb, 1.0)
    [area] = find(pcb, nets=["GND"])["areas"]
    assert 10 < area["area_mm2"] < 25 and area["layer"] == "B.Cu"


def test_a_narrow_strip_is_removed_by_the_opening(tmp_path: Path) -> None:
    """0.5 mm is two cells: the dilation alone leaves 5.8 mm2 of strip, the morphological opening drops it."""
    pcb = island_board(tmp_path, ring=None)
    _widen_top(pcb, 0.5)
    assert find(pcb, nets=["GND"])["status"] == "none_found"


_TEXT = (
    '(gr_text "TEST" (at 150 88 0) (layer "B.Cu") (uuid "00000000-0000-4000-8000-0000000000f4") '
    "(effects (font (size 1.5 1.5) (thickness 0.3))))"
)


def test_copper_text_in_a_pour_is_foreign_copper_not_a_gap(tmp_path: Path) -> None:
    """KiCad clears the pour around a copper text; the cleared band is no cut-off area."""
    assert find(island_board(tmp_path, ring=None, extra=(_TEXT,)), nets=["GND"])["status"] == "none_found"


def _gr_text(text: str, at: str, size: float, justify: str = "", n: int = 40) -> str:
    j = f"(justify {justify})" if justify else ""
    return (f'(gr_text "{text}" (at {at}) (layer "B.Cu") (uuid "00000000-0000-4000-8000-0000000000{n:02d}") '
            f"(effects (font (size {size} {size}) (thickness 0.3)) {j}))")


# One case per way the text box can be wrong: KiCad clears the pour around the real text, so a box that is too small, turned or
# shifted leaves a cleared band that reads as a cut-off area (each line of the geometry has a mutant that turns one case red).
TEXT_CASES = {
    "long": _gr_text("LONGTEXT", "150 88 0", 1.5),
    "rotated_90": _gr_text("LONGTEXT", "150 88 90", 1.5),
    "right_bottom_justified": _gr_text("LONGTEXT", "154 90 0", 1.5, "right bottom"),
    "mirrored_left_justified": _gr_text("LONGTEXT", "144 88 0", 1.5, "left mirror"),
    "bottom_justified_tall": _gr_text("ABC\nABC\nABC", "150 92 0", 3.0, "bottom"),
    "top_justified_tall": _gr_text("ABC\nABC\nABC", "150 82 0", 3.0, "top"),
    "three_lines": _gr_text("ABC\nABC\nABC", "150 88 0", 3.0),
}


@pytest.mark.parametrize("case", sorted(TEXT_CASES))
def test_the_text_box_covers_what_kicad_clears_around_a_copper_text(tmp_path: Path, case: str) -> None:
    report = find(island_board(tmp_path, ring=None, extra=(TEXT_CASES[case],)), nets=["GND"])
    assert report["status"] == "none_found", (case, [a["area_mm2"] for a in report["areas"]])


def test_copper_graphics_in_a_pour_are_foreign_copper_not_a_gap(tmp_path: Path) -> None:
    line = '(gr_line (start 143 85) (end 153 85) (stroke (width 0.4) (type default)) (layer "B.Cu") (uuid "00000000-0000-4000-8000-0000000000f5"))'
    line2 = '(gr_line (start 144 90) (end 152 91) (stroke (width 0.4) (type default)) (layer "B.Cu") (uuid "00000000-0000-4000-8000-0000000000f6"))'
    assert find(island_board(tmp_path, ring=None, extra=(line, line2)), nets=["GND"])["status"] == "none_found"


def test_copper_graphics_this_reader_does_not_take_make_coverage_incomplete(tmp_path: Path) -> None:
    box = '(gr_text_box "x" (start 143 85) (end 150 90) (layer "B.Cu") (uuid "00000000-0000-4000-8000-0000000000f7"))'
    report = find(island_board(tmp_path, ring=None, extra=(box,)), nets=["GND"])
    assert report["status"] in ("incomplete", "findings") and "unreadable_items" in report["summary"]["coverage_gaps"]
    assert report["summary"]["coverage_complete"] is False and "gr_text_box" in report["unreadable"][0]


def test_areas_come_largest_first_and_numbers_are_plain_floats(tmp_path: Path) -> None:
    small = _ring(139.0, 81.0, 143.0, 86.0, n=200)
    areas = find(island_board(tmp_path, extra=tuple(small)), nets=["GND"])["areas"]
    assert len(areas) == 2 and areas[0]["area_mm2"] > areas[1]["area_mm2"]
    assert areas[0]["bbox"][0] > 144 and areas[1]["bbox"][2] < 143  # the 8 x 10 ring's area first, the 4 x 5 one second
    for a in areas:
        assert all(type(v) is float for v in [*a["bbox"], *a["centre"], a["proposed_via"]["x"], a["proposed_via"]["y"]])


def test_a_second_unfilled_zone_of_the_same_net_and_layer_is_incomplete(tmp_path: Path) -> None:
    pcb = island_board(tmp_path)
    root = write_layer.load(pcb)
    extra = _pour("B.Cu", 8).replace("(xy 137 79) (xy 160 79) (xy 160 96) (xy 137 96)", "(xy 138 94) (xy 142 94) (xy 142 95.5) (xy 138 95.5)")
    root.append(parse_string(extra))  # no stored fill
    write_layer.save(root, pcb)
    report = find(pcb, nets=["GND"])
    assert [r for r in report["net_layers"] if r["layer"] == "B.Cu"][0]["status"] == "incomplete"
    assert "incomplete_zones" in report["summary"]["coverage_gaps"] and report["summary"]["coverage_complete"] is False


def test_every_footprint_with_copper_items_is_named_in_the_unreadable_reason(tmp_path: Path) -> None:
    def fp(n: int) -> str:
        return (f'(footprint "X:Y" (layer "F.Cu") (uuid "00000000-0000-4000-8000-0000000001{n:02d}") (at 140 {80 + n} 0) '
                '(fp_line (start 0 0) (end 1 0) (layer "F.Cu") (stroke (width 0.1) (type default)) '
                f'(uuid "00000000-0000-4000-8000-0000000002{n:02d}")))')

    report = find(island_board(tmp_path, ring=None, extra=(fp(1), fp(2))), nets=["GND"])
    [reason] = report["unreadable"]
    assert "2 footprint(s)" in reason and "0000000001" in reason and reason.count("00000000-0000-4000-8000-00000000010") == 2
    assert "unreadable_items" in report["summary"]["coverage_gaps"] and report["summary"]["coverage_complete"] is False


# --- a pad's own clearance (issue 850) -------------------------------------------------------------------------------


def _hole(*, footprint: str | None = None, pad: str | None = None, at=(149, 86)) -> str:
    """A footprint with a 2 mm non-plated hole; ``footprint``/``pad``: the value of its (clearance ...)."""
    of_footprint = f"(clearance {footprint}) " if footprint is not None else ""
    of_pad = f"(clearance {pad}) " if pad is not None else ""
    return (f'(footprint "t:H" (layer "F.Cu") (uuid "00000000-0000-4000-8000-00000000f001") (at {at[0]} {at[1]}) {of_footprint}'
            '(pad "" np_thru_hole circle (at 0 0) (size 2 2) (drill 2) (layers "F&B.Cu" "*.Mask") '
            f'{of_pad}(uuid "00000000-0000-4000-8000-00000000a001")))')


@pytest.mark.parametrize("clearance", [{"footprint": "2.5"}, {"pad": "2.5"}, {"footprint": "2.5", "pad": "0"}])
def test_the_ring_kicad_leaves_round_a_pad_with_its_own_clearance_is_not_cut_off(tmp_path: Path, clearance: dict) -> None:
    report = find(island_board(tmp_path, ring=None, extra=(_hole(**clearance),)))
    assert report["status"] == "none_found" and report["areas"] == [], report["areas"]


def test_a_clearance_that_cannot_be_read_is_incomplete_not_cut_off_and_not_clean(tmp_path: Path) -> None:
    report = find(island_board(tmp_path, ring=None, extra=(_hole(pad="-1"),)))
    assert report["status"] == "incomplete" and report["areas"] == []
    assert "incomplete_zones" in report["summary"]["coverage_gaps"]
    assert [r["status"] for r in report["net_layers"]] == ["incomplete", "incomplete"]
    assert "clearance" in report["net_layers"][0]["reasons"][0]


def test_a_proposed_via_keeps_the_clearance_of_the_pad(tmp_path: Path) -> None:
    hole = (147, 86)  # inside the ring, left of its middle
    [area] = find(island_board(tmp_path, extra=(_hole(pad="2.5", at=hole),)))["areas"]
    via = area["proposed_via"]
    assert via and math.dist((via["x"], via["y"]), hole) - 1 >= 2.5 + via["size"] / 2, via


@pytest.mark.parametrize(("footprint", "pad", "expected"), [
    ("", "", None), ("(clearance 1.7)", "", 1.7), ("(clearance 3)", "(clearance 1)", 1.0), ("(clearance 2)", "(clearance 0)", 2.0),
    ("", "(options (clearance outline) (anchor circle))", None), ("(clearance x)", "(clearance 1)", 1.0),
])
def test_the_clearance_kicad_takes_for_a_pad(footprint: str, pad: str, expected: float | None) -> None:
    node = parse_string(f'(footprint "t:F" {footprint} (pad "1" smd rect {pad}))')
    assert zone_islands._local_clearance(node.find("pad"), node) == expected


@pytest.mark.parametrize("token", ["(clearance x)", "(clearance)", "(clearance -1)", "(clearance 1) (clearance 2)"])
def test_a_clearance_token_that_says_nothing_sure_is_refused(token: str) -> None:
    node = parse_string(f'(footprint "t:F" (pad "1" smd rect {token}))')
    with pytest.raises(raw_geometry.RawGeometryError):
        zone_islands._local_clearance(node.find("pad"), node)


def test_no_via_is_proposed_inside_the_clearance_of_a_pad_on_another_layer(tmp_path: Path) -> None:
    """The pad is on F.Cu and the area on B.Cu, so only the via search can keep the pad's clearance."""
    track = ('(segment (start 144 86) (end 154 86) (width 1.2) (layer "F.Cu") (net 3) '
             '(uuid "00000000-0000-4000-8000-00000000a010"))')
    part = ('(footprint "t:P" (layer "F.Cu") (uuid "00000000-0000-4000-8000-00000000f002") (at 149 87.4) '
            '(pad "1" smd circle (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "VCC") (clearance 2.5) '
            '(uuid "00000000-0000-4000-8000-00000000a002")))')
    [area] = find(island_board(tmp_path, front=False, extra=(track, part)))["areas"]
    via = area["proposed_via"]
    assert via is None or math.dist((via["x"], via["y"]), (149, 87.4)) - 0.5 >= 2.5 + via["size"] / 2, via


def test_many_unreadable_clearances_are_one_reason_with_their_number(tmp_path: Path) -> None:
    holes = tuple(_hole(pad="-1", at=(140 + n, 93)).replace("f001", f"f{n:03d}").replace("a001", f"b{n:03d}") for n in range(8))
    [row, _other] = find(island_board(tmp_path, ring=None, extra=holes))["net_layers"]
    [reason] = row["reasons"]
    assert "8 pad(s)" in reason and "3 more" in reason, reason
