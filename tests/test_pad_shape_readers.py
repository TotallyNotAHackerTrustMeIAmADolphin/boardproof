"""The readers that drew a pad by its ``(size)`` round its ``(at)`` take its copper instead (issue 613).

Each case goes through the tool's function. What KiCad draws is asked from ``pcbnew`` (``tests/_pcbnew_pad_outlines.py``) for the pad
forms used here: ``test_kicad_draws_the_pads_where_the_cases_below_say``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from shapely.geometry import Polygon, box
from shapely.ops import unary_union

from boardproof import (
    board_outline, changed_copper, krt_decoupling_placement, part_adoption, pour_step, pre_order_check, raw_geometry, write_layer, zone_fill_pieces,
    zone_islands,
)  # fmt: skip
from tests import test_board_outline as outlines
from tests import test_copper_path_check as paths
from tests import test_courtyard_pad_forms as forms
from tests import test_decoupling_check as decoupling
from tests import test_pour_step as pours
from tests import test_track_jogs as tracks
from tests import test_zone_fill_pieces as fills
from tests import test_zone_islands as islands

U1_PAD = '(pad "1" smd rect (at -10 0 0) (size 1.5 1.5)'
# name -> (pad up to its layers, the boxes KiCad's copper fills, relative to the pad's own (at))
PADS = {
    "offset": ('smd rect (at 0 0) (size 1.5 1.5) (drill (offset 3 0))', [(2.25, -0.75, 3.75, 0.75)]),
    "polygon": ('smd custom (at 0 0) (size 0.5 0.5) (options (clearance outline) (anchor rect)) '
                '(primitives (gr_poly (pts (xy 0 -0.25) (xy 5 -0.25) (xy 5 1) (xy 0 1)) (width 0) (fill yes)))', [(-0.25, -0.25, 0, 0.25), (0, -0.25, 5, 1)]),
    "field": ('smd custom (at 0 0) (size 0.5 0.5) (options (clearance outline) (anchor rect)) '
              '(primitives (gr_poly (pts (xy -4 -4) (xy 4 -4) (xy 4 4) (xy -4 4)) (width 0) (fill yes)))', [(-4, -4, 4, 4)]),
    "wide": ('smd rect (at 0 0) (size 1 6)', [(-0.5, -3, 0.5, 3)]),
}  # fmt: skip
CURVE = ('smd custom (at 0 0) (size 0.5 0.5) (options (clearance outline) (anchor rect)) '
         '(primitives (gr_curve (pts (xy 0 0) (xy 2 0) (xy 4 1) (xy 5 0.5)) (width 0.4)))')  # fmt: skip
# KiCad loads it and takes the last size; the readers do not measure its back
TWICE = 'thru_hole rect (at 0 0) (size 1 1) (drill 0.4) (padstack (mode custom) (layer "B.Cu" (shape rect) (size 1 1) (size 2 2)))'


def _spec(form: str, at: str = "0 0", number: str = "1") -> str:
    text = PADS[form][0] if form in PADS else form
    return f'(pad "{number}" ' + text.replace("(at 0 0)", f"(at {at})")


def _replace_pad(root, ref: str, number: str, text: str) -> None:
    """Exchange the shape tokens of a pad; its layers, net and uuid stay."""
    fp = next(c for c in root.children if c.name == "footprint" and raw_geometry.reference_of(c) == ref)
    old = next(c for c in fp.children if c.name == "pad" and str(c.values[0]) == number)
    new = parse_string(text + ")")
    keep = [c for c in old.children if not c.is_atom and c.name in ("layers", "net", "uuid", "pinfunction", "pintype")]
    old.children[:] = [*new.children, *keep]


def test_kicad_draws_the_pads_where_the_cases_below_say(tmp_path: Path) -> None:
    library = tmp_path / "l.pretty"
    library.mkdir()
    footprint = forms._footprint("F")
    for name in PADS:
        footprint.append(parse_string(_spec(name, number=name) + ' (layers "F.Cu"))'))
    write_layer.save(footprint, library / "F.kicad_mod")
    script = Path(__file__).with_name("_pcbnew_pad_outlines.py")
    found = forms._kicad_oracle._run_pcbnew_script(forms._kicad_python(), script, [library, "F"], library)
    for name, (_text, boxes) in PADS.items():
        [outline] = found[name]["F.Cu"]
        real = Polygon([(x / 1e6, y / 1e6) for x, y in outline[0]])
        assert real.symmetric_difference(unary_union([box(*b) for b in boxes])).area < 1e-3, name


# --- check_ground_copper_paths ----------------------------------------------------------------------------------------


def _path_row(tmp_path: Path, pad: str) -> dict:
    """U1's pads at (110, 100) and (130, 100); a via at (110, 100.3) joins the first to the pour on the back."""
    return paths.ic_row(paths.check(paths.build(tmp_path, paths.WHOLE, u1=paths._U1.replace(U1_PAD, pad))))


def test_a_via_at_the_pads_at_is_no_path_when_the_copper_is_elsewhere(tmp_path: Path) -> None:
    assert _path_row(tmp_path, _spec("offset", "-10 0"))["status"] == "no_copper_path"  # its copper starts 1.85 mm from the via


def test_a_via_on_a_custom_pads_polygon_is_a_path(tmp_path: Path) -> None:
    row = _path_row(tmp_path, _spec("polygon", "-14 0"))  # the anchor at x 106, the polygon to x 111
    assert row["status"] == "ok" and row["worst"]["straight_mm"] == pytest.approx(18.25)


@pytest.mark.parametrize(("form", "why"), [(CURVE, "not drawn"), (TWICE, "repeated size")], ids=["curve", "size twice"])
def test_a_missing_path_from_a_pad_that_is_not_fully_known_is_incomplete(tmp_path: Path, form: str, why: str) -> None:
    row = _path_row(tmp_path, _spec(form, "-14 0"))
    assert row["status"] == "incomplete" and any(why in r for r in row["reasons"]), row


@pytest.mark.parametrize("more", ["", ' (remove_unused_layers yes) (zone_layer_connections "F.Cu")'], ids=["", "back not flashed"])
def test_a_path_from_a_pad_with_an_unmeasured_layer_is_not_called_missing(tmp_path: Path, more: str) -> None:
    row = _path_row(tmp_path, _spec(TWICE, "-10 0") + more)
    assert row["status"] == row["worst"]["status"] == "incomplete" and row["worst"]["path_mm"] is not None and row["reasons"]


def test_a_capacitor_beside_an_ic_whose_supply_pad_is_not_measured_is_skipped(tmp_path: Path) -> None:
    ic = _footprint("U2", "135 103", _spec(TWICE) + ' (layers "*.Cu") (net 1 "VCC"))')
    report = paths.check(paths.build(tmp_path, paths.WHOLE, extra=(ic,)))
    assert [s["reference"] for s in report["skipped"] if s["reason"] == "supply_pad_copper_not_measured"] == ["C1"]
    assert report["capacitors"]["items"] == []


# --- find_cut_off_zone_areas, find_zone_fill_pieces -------------------------------------------------------------------


def _footprint(ref: str, at: str, *pads: str) -> str:
    return f'(footprint "L:F" (layer "F.Cu") (uuid "00000000-0000-4000-8000-00000000{ref}") (at {at}) (property "Reference" "{ref}" (at 0 0) (layer "F.SilkS")) {" ".join(pads)})'


def test_the_copper_of_a_foreign_custom_pad_is_no_cut_off_area(tmp_path: Path) -> None:
    """No via may be proposed on another net's copper."""
    pad = _spec("field") + ' (layers "F.Cu") (net 1 "VCC"))'
    report = islands.find(islands.island_board(tmp_path, ring=None, extra=(_footprint("0007", "148 86", pad),)), nets=["GND"])
    assert report["status"] == "none_found" and report["areas"] == [], report["areas"]


def test_only_copper_that_is_surely_there_is_a_target_for_a_via(tmp_path: Path) -> None:
    pad = _spec(CURVE) + ' (layers "F.Cu") (net 3 "GND"))'
    pcb = islands.island_board(tmp_path, ring=None, refill=False, extra=(_footprint("0007", "148 86", pad),))
    scene = zone_islands._Scene(write_layer.load(pcb), ["F.Cu", "B.Cu"])

    def right(items) -> float:
        return max(x for la, net, s in items if (la, net) == ("F.Cu", "GND") for x, y in s[1] if 147 < x < 153.5 and 85 < y < 88)

    assert right(scene.sure) == pytest.approx(148.25) and right(scene.items) == pytest.approx(153.2)
    assert any("0007 pad 1 on F.Cu" in r for r in scene.reasons)
    twice = islands.island_board(tmp_path / "twice", ring=None, extra=(_footprint("0007", "148 86", _spec(TWICE) + ' (layers "F.Cu") (net 1 "VCC"))'),), refill=False)
    assert any("repeated size" in r for r in islands.find(twice)["unreadable"])


def test_a_via_is_not_proposed_onto_copper_that_only_may_be_there(tmp_path: Path) -> None:
    curve = ('smd custom (at 0 0) (size 0.1 0.1) (options (clearance outline) (anchor rect)) '
             '(primitives (gr_curve (pts (xy -3 -3) (xy 3 -3) (xy 3 3) (xy -3 3)) (width 0.1)))')  # fmt: skip
    pad = _spec(curve) + ' (layers "F.Cu") (net 3 "GND"))'
    [area] = islands.find(islands.island_board(tmp_path, front=False, extra=(_footprint("0007", "149 86", pad),)), nets=["GND"])["areas"]
    assert area["layer"] == "B.Cu" and area["proposed_via"] is None


def test_an_area_under_a_ring_kicad_may_not_draw_is_never_none_found(tmp_path: Path) -> None:
    pad = '(pad "1" thru_hole circle (at 0 0) (size 3 3) (drill 0.6) (remove_unused_layers yes) (layers "*.Cu") (net 1 "VCC"))'
    report = islands.find(islands.island_board(tmp_path, ring=(145.5, 83.5, 150.5, 88.5), extra=(_footprint("0007", "148 86", pad),)), nets=["GND"])
    assert report["status"] != "none_found" and report["summary"]["coverage_complete"] is False
    assert any("remove_unused_layers" in r and "0007 pad 1" in r for r in report["unreadable"])


@pytest.mark.parametrize(("form", "x", "status", "count"), [("offset", 175, "listed", 0), ("offset", 178, "listed", 1), (CURVE, 179.5, "incomplete", 0)], ids=["none", "one", "unclear"])
def test_a_pad_counts_on_the_piece_its_copper_touches(tmp_path: Path, form: str, x: float, status: str, count: int) -> None:
    piece = fills.zone(("F.Cu", fills.rect(x - 0.5, 60, x + 0.5, 61)))
    pcb = tracks.board(tmp_path, piece, _footprint("0007", "175 60.5", _spec(form) + ' (layers "F.Cu") (net 3 "GND"))'))
    report = zone_fill_pieces.find_zone_fill_pieces(pcb)
    assert (report["status"], report["pieces"][0]["pads"]) == (status, count), report


# --- the pour step ----------------------------------------------------------------------------------------------------


def _pour_board(tmp_path: Path, form: str) -> Path:
    pcb = pours.build_board(tmp_path / "proj")
    root = write_layer.load(pcb)
    _replace_pad(root, "C1", "2", _spec(form, "0.95 0", "2"))
    write_layer.save(root, pcb)
    pours.detach_pads(pcb, {("J1", "2")})
    return pcb


def test_a_pour_that_reaches_only_the_offset_copper_is_accepted_as_kicad_connects_it(tmp_path: Path) -> None:
    """C1 pad 2 has its (at) at x 150.95 and its copper from x 153.2: the zone starts at x 153."""
    zone = {"net_id": 3, "net": "GND", "layer": "F.Cu", "polygon": [(153.0, 78.5), (160.0, 78.5), (160.0, 97.0), (153.0, 97.0)]}
    result = pours.real_refill_confirm(_pour_board(tmp_path, "offset"), tmp_path, zone)
    assert result["status"] == "poured", result


def test_the_pour_step_measures_from_the_copper(tmp_path: Path, monkeypatch) -> None:
    pcb = _pour_board(tmp_path, "offset")
    root = write_layer.load(pcb)
    root.append(parse_string(tracks.seg(153.95, 92, 153.95, 95, net=3)))  # on the copper, 3 mm from the (at)
    write_layer.save(root, pcb)
    records = pour_step._pad_records(root, ["F.Cu", "B.Cu"])
    index = next(i for i, p in enumerate(records) if (p["ref"], p["pad"]) == ("C1", "2"))
    assert records[index]["at"] == pytest.approx((150.95, 92.0)) and records[index]["copper_at"] == pytest.approx((153.95, 92.0))
    kept = write_layer.load(pour_step._variant(pcb, tmp_path / "v", "v", records, {index}, {}, {"GND": "F.Cu"}, set()))
    assert len([c for c in kept.children if c.name == "segment"]) == 1  # the track stays with its pad

    seen = []
    monkeypatch.setattr(pour_step, "_anchor_point", lambda rings, avoid: seen.extend(avoid))
    pour_step._connectivity(pcb, tmp_path, records, {"GND": "F.Cu"}, {}, set(), lambda _p: {})
    assert any(at == pytest.approx((153.95, 92.0)) and r == pytest.approx(0.75 * 2**0.5 + 0.8) for at, r in seen)


def test_a_plane_pad_that_is_not_measured_makes_the_connectivity_incomplete(tmp_path: Path) -> None:
    records = pour_step._pad_records(write_layer.load(_pour_board(tmp_path, TWICE)), ["F.Cu", "B.Cu"])
    out = pour_step._connectivity(tmp_path, tmp_path, records, {"GND": "F.Cu"}, {}, set(), lambda _p: pytest.fail("a run"))
    assert "repeated size" in out["incomplete"]


# --- propose_board_outline --------------------------------------------------------------------------------------------


def _outlined(tmp_path: Path, form: str, outline: dict, **kw) -> dict:
    """The golden board with C1 pad 1, its (at) at (133.02, 93), in another form."""
    outlines.copy_fixture(outlines.GOLDEN_DIR, tmp_path / "proj")
    pcb = tmp_path / "proj" / outlines.GOLDEN_NAME
    root = write_layer.load(pcb)
    _replace_pad(root, "C1", "1", _spec(form, "-0.48 0"))
    write_layer.save(root, pcb)
    return board_outline.propose_board_outline(pcb, outline, output_dir=tmp_path / "out", **kw)


def test_a_mounting_hole_on_the_copper_of_a_pad_is_refused(tmp_path: Path) -> None:
    hole = {"reference": "H1", "x": 133.02 - 6.5, "y": 93.0, "footprint": outlines.HOLE, "keepout_radius_mm": 3.0}
    left = PADS["offset"][0].replace("(offset 3 0)", "(offset -4 0)")  # copper from x 128.27 to 129.77; the keepout ends at x 129.52
    found = _outlined(tmp_path, left, {"x": 100, "y": 70, "width": 100, "height": 70}, mounting_holes=[hole])
    assert found["status"] == "refused" and {"hole": "H1", "kind": "footprint", "item": "C1", "via": "pad"} in found["overlaps"], found


def test_a_long_pad_inside_the_outline_is_not_reported_outside(tmp_path: Path) -> None:
    """1 mm wide and 6 mm tall: its left edge is at x 132.52, the board's at 132."""
    found = _outlined(tmp_path, "wide", {"x": 132, "y": 70, "width": 100, "height": 70})
    assert [o for o in found["outside_outline"] if o["reference"] == "C1"] == []


def test_offset_copper_outside_the_outline_is_reported_and_unmeasured_copper_is_incomplete(tmp_path: Path) -> None:
    outline = {"x": 132, "y": 70, "width": 4, "height": 70}  # to x 136; the copper of the pad reaches x 136.77
    found = _outlined(tmp_path / "a", "offset", outline, detail=True)
    assert [(o["origin_outside"], o["points_outside"]) for o in found["outside_outline"] if o["reference"] == "C1"] == [(False, 2)]
    found = _outlined(tmp_path / "b", TWICE, outline)
    assert found["status"] == "incomplete" and found["revision_token"] is None and "repeated size" in found["reason"]


# --- check_decoupling_placement ---------------------------------------------------------------------------------------


def _decoupled(tmp_path: Path, form: str, **kw) -> dict:
    """C3 (turned by 180 degrees), whose supply pad 1 is next to U1 pin 4, with the pad in another form."""
    root = write_layer.load(decoupling.BOARD)
    _replace_pad(root, "C3", "1", _spec(form, "-0.775 0 180"))
    pcb = tmp_path / "b.kicad_pcb"
    write_layer.save(root, pcb)
    return decoupling.check(pcb, **kw)


def test_the_gap_is_measured_from_the_offset_copper(tmp_path: Path) -> None:
    """The copper lies 3 mm further from the pin than the (at)."""
    before = decoupling.row(_decoupled(tmp_path, "smd rect (at 0 0) (size 1.5 1.5)"), "C3")
    after = decoupling.row(_decoupled(tmp_path, "offset"), "C3")
    assert before["status"] == "ok" and after["status"] == "too_far"
    assert after["nearest"]["gap_mm"] == pytest.approx(before["nearest"]["gap_mm"] + 3, abs=0.05)


def test_a_gap_that_hangs_on_an_unknown_outline_is_incomplete(tmp_path: Path) -> None:
    away = CURVE.replace("(xy 0 0)", "(xy 5 0)", 1)  # drawn away from the pin; the anchor alone is near it
    assert decoupling.row(_decoupled(tmp_path, away), "C3")["status"] == "ok"
    near = decoupling.row(_decoupled(tmp_path, away.replace("(size 0.5 0.5)", "(size 0.01 0.01)")), "C3")["nearest"]["gap_mm"]
    far = CURVE.replace("(xy 0 0)", "(xy -1 0)", 1)  # its box reaches nearer to the pin than the anchor surely does
    report = _decoupled(tmp_path, far, max_pad_gap_mm=near - 0.4)
    assert decoupling.row(report, "C3")["reasons"] == ["pad_outline_not_exact"]
    assert decoupling.row(report, "C3")["status"] == "incomplete" and "incomplete_rows" in report["summary"]["coverage_gaps"]


def test_a_supply_pad_that_is_not_measured_is_skipped_by_name(tmp_path: Path) -> None:
    report = _decoupled(tmp_path, TWICE)
    [skip] = [s for s in report["skipped"] if s["reason"] == "pad_copper_not_measured"]
    assert skip["reference"] == "C3" and "C3 pad 1" in skip["details"][0] and report["summary"]["coverage_complete"] is False


def test_a_capacitor_that_is_not_decided_is_neither_far_nor_near_in_any_tool(tmp_path: Path, monkeypatch) -> None:
    """C1 is too far from the pins that are measured; U9 has a supply pin on its net that is not."""
    outlines.copy_fixture(decoupling.BOARD.parent, tmp_path / "p")
    pcb = tmp_path / "p" / decoupling.BOARD.name
    root = write_layer.load(pcb)
    net = decoupling.row(decoupling.check(pcb), "C1")["net"]
    node = next(n for f in root.children if f.name == "footprint" and raw_geometry.reference_of(f) == "C1" for n in f.children
                if n.name == "pad" and raw_geometry.net_name(n, raw_geometry.net_table(root)) == net).find("net")
    root.append(parse_string(_footprint("U9", "160 120", _spec(TWICE) + f' (layers "*.Cu") {node.to_string()})')))
    write_layer.save(root, pcb)
    report = decoupling.check(pcb)
    row = decoupling.row(report, "C1")
    assert row["status"] == "incomplete" and row["reasons"] == ["too_far", "pad_copper_not_measured"]
    counts = report["summary"]["counts_by_status"]
    item = pre_order_check._decoupling(pcb, None, None)
    assert item["state"] == "incomplete"
    assert any(f"{counts['incomplete']} of 3 capacitor supply pad(s) could not be decided" in r for r in item["reasons"]), item["reasons"]
    assert not any(f"{report['summary']['flagged']} of 3 capacitor supply pad(s) too far" in r for r in item["reasons"])
    monkeypatch.setattr(krt_decoupling_placement, "_placer_problem", lambda: None)
    found = krt_decoupling_placement.propose_decoupling_placement(pcb, output_dir=tmp_path / "out")
    assert found.get("code") == "parse_gap" and "U9 pad 1" in found["reason"], found


def test_the_placer_pair_refuses_a_capacitor_whose_outline_would_decide(tmp_path: Path, monkeypatch) -> None:
    """The anchor of C3 pad 1 is over 3 mm from the pin; only the box of its curve comes near."""
    outlines.copy_fixture(decoupling.BOARD.parent, tmp_path / "p")
    pcb = tmp_path / "p" / decoupling.BOARD.name
    root = write_layer.load(pcb)
    curve = CURVE.replace("(xy 2 0) (xy 4 1) (xy 5 0.5)", "(xy -1 0) (xy -2 1) (xy -3 0.5)")
    _replace_pad(root, "C3", "1", _spec(curve, "2.225 0 180"))
    write_layer.save(root, pcb)
    assert decoupling.row(decoupling.check(pcb), "C3")["reasons"] == ["pad_outline_not_exact"]
    monkeypatch.setattr(krt_decoupling_placement, "_placer_problem", lambda: None)
    found = krt_decoupling_placement.propose_decoupling_placement(pcb, capacitors=["C3"], output_dir=tmp_path / "out")
    assert found.get("code") == "parse_gap" and "could not decide ['C3']" in found["reason"], found


# --- adopting a part --------------------------------------------------------------------------------------------------


def test_the_scratch_board_holds_copper_that_a_drill_offset_moves_away(tmp_path: Path) -> None:
    footprint = forms._footprint("F")
    footprint.append(parse_string('(pad "1" smd rect (at 0 0) (size 1 1) (drill (offset 12 -14)) (layers "F.Cu"))'))
    assert part_adoption._pad_extent(footprint) == pytest.approx((12.5, 14.5))
    assert part_adoption._board_width_mm(footprint) == 35  # 20 mm before, with the copper outside
    file = tmp_path / "F.kicad_mod"
    write_layer.save(footprint, file)
    board, _ = part_adoption._scratch_board(tmp_path, file, "s.kicad_pcb", with_model=False)
    found = board_outline._outside_footprints(write_layer.load(board), {"x": 0, "y": 0, "width": 35, "height": 39}, 0.0, set())
    assert found == []


def test_an_unmeasured_pad_is_no_kicad_cli_failure(tmp_path: Path) -> None:
    footprint = forms._footprint("F")
    footprint.append(parse_string(_spec(TWICE) + ' (layers "*.Cu"))'))
    write_layer.save(footprint, tmp_path / "F.kicad_mod")
    check, _ = part_adoption._render_check(tmp_path, "C1", tmp_path / "F.kicad_mod", lambda *_a: pytest.fail("rendered"))
    assert check["status"] == "incomplete" and "repeated size" in check["detail"] and "kicad-cli" not in check["detail"]


# --- check_changed_copper ---------------------------------------------------------------------------------------------


def _changed(tmp_path: Path, pad: str, track: str) -> dict:
    """A VCC pad at (170, 60) beside a GND track, the changed item."""
    pcb = tracks.board(tmp_path, _footprint("0007", "170 60", pad), track)
    root = write_layer.load(pcb)
    uuid = next(raw_geometry.direct_uuid(c) for c in root.children if c.name == "segment")
    return changed_copper.check_changed_copper(pcb, uuids=[uuid])


def test_a_padstack_layer_is_measured_at_its_own_offset(tmp_path: Path) -> None:
    """The front's copper is moved by 2 mm, the back's is not: its left edge is at x 169.5."""
    pad = ('(pad "1" thru_hole rect (at 0 0) (size 1 1) (drill 0.4 (offset 2 0)) (layers "*.Cu") (net 1 "VCC") '
           '(padstack (mode custom) (layer "B.Cu" (shape rect) (size 1 1))))')  # fmt: skip
    out = _changed(tmp_path / "near", pad, tracks.seg(169.275, 59, 169.275, 61, layer="B.Cu", net=3))
    assert [(v["layer"], v["distance_mm"]) for v in out["violations"] if v["kind"] == "clearance"] == [("B.Cu", 0.1)], out
    out = _changed(tmp_path / "clear", pad, tracks.seg(172, 59, 172, 61, layer="B.Cu", net=3))
    assert out["violations"] == []


def test_a_custom_pad_reaches_only_where_its_polygon_is(tmp_path: Path) -> None:
    pad = _spec("polygon") + ' (layers "F.Cu") (net 1 "VCC"))'  # to x 175 on the right, to x 169.75 on the left
    assert _changed(tmp_path / "left", pad, tracks.seg(167, 59, 167, 61, net=3))["violations"] == []
    out = _changed(tmp_path / "right", pad, tracks.seg(175.225, 59, 175.225, 61, net=3))
    assert [v["distance_mm"] for v in out["violations"]] == [0.1]


def test_a_large_round_pad_with_a_primitive_gives_no_violation_at_a_legal_gap(tmp_path: Path) -> None:
    pad = ('(pad "1" smd custom (at 0 0) (size 8 8) (options (clearance outline) (anchor circle)) '
           '(primitives (gr_line (start 0 0) (end 1 0) (width 0.2))) (layers "F.Cu") (net 1 "VCC"))')  # fmt: skip
    x = 170 - 4 - 0.202 - 0.125  # 0.202 mm, 0.2 needed
    assert _changed(tmp_path, pad, tracks.seg(x, 59, x, 61, net=3))["violations"] == []


def test_a_pad_known_by_a_box_is_rule_dependent_and_one_not_measured_is_incomplete(tmp_path: Path) -> None:
    out = _changed(tmp_path / "box", _spec(CURVE) + ' (layers "F.Cu") (net 1 "VCC"))', tracks.seg(175.4, 59, 175.4, 61, net=3))
    assert out["violations"] == [] and "box round its copper" in out["rule_dependent"][0]["reason"]
    out = _changed(tmp_path / "twice", _spec(TWICE) + ' (layers "F.Cu") (net 1 "VCC"))', tracks.seg(175.4, 59, 175.4, 61, net=3))
    assert out["status"] == "incomplete" and "repeated size" in out["reason"]
