"""check_vias_in_pads (src/boardproof/pad_vias.py; GitHub issue 467).

Boards are built through the write layer (tests/test_copper_width.py's helpers); the openings are real kicad-cli plots.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import gerber_openings, pad_vias, write_layer
from tests.test_copper_width import board, uid

PASTED = '"F.Cu" "F.Mask" "F.Paste"'


def part(ref: str, *pads: str, at="100 80", layer="F.Cu") -> str:
    return (f'(footprint "t:ep" (layer "{layer}") {uid()} (at {at}) (property "Reference" "{ref}" (at 0 0) '
            f'(layer "F.SilkS") {uid()}) {" ".join(pads)})')


def ep(size="4 4", layers=PASTED, at="0 0", number="9", extra="", shape="rect") -> str:
    return f'(pad "{number}" smd {shape} (at {at}) (size {size}) (layers {layers}) {extra} {uid()})'


def hole(x, y, number="9", drill=0.3, size=0.6, layers='"*.Cu"', extra="") -> str:
    return f'(pad "{number}" thru_hole circle (at {x} {y}) (size {size} {size}) (drill {drill}) (layers {layers}) {extra} {uid()})'


def via(x, y, extra="", drill=0.3, size=0.6, kind="", layers='"F.Cu" "B.Cu"') -> str:
    return f'(via {kind} (at {x} {y}) (size {size}) (drill {drill}) (layers {layers}) {extra} (net 0) {uid()})'


def check(pcb: Path, **kw) -> dict:
    return pad_vias.check_vias_in_pads(pcb, **kw)


def kinds(report: dict) -> dict[str, int]:
    return {f["kind"]: f["holes"] for f in report["findings"]}


def edit_setup(pcb: Path, *nodes: str, thickness: bool = True) -> None:
    root = write_layer.load(pcb)
    setup = next(c for c in root.children if c.name == "setup")
    for text in nodes:
        node = parse_string(text)
        for old in [c for c in setup.children if c.name == node.name]:
            setup.children.remove(old)
        setup.children.insert(0, node)
    if not thickness:
        general = next(c for c in root.children if c.name == "general")
        general.children.remove(general.find("thickness"))
    write_layer.save(root, pcb)


def test_open_holes_under_paste_are_found_with_their_volume(tmp_path: Path) -> None:
    grid = [hole(x, y) for x in (-1, 0, 1) for y in (-1, 0, 1)]
    report = check(board(tmp_path, part("U1", ep(), *grid)))
    assert report["status"] == "findings"
    assert kinds(report) == {"open_hole_under_paste": 9, "covered_on_far_side_only": 9, "hole_volume_exceeds_solder": 9}
    [row] = report["pads"]
    assert (row["pad"], row["side"], row["holes"], row["free_vias"]) == ("U1.9", "front", 9, 0)
    assert row["mask_state"] == {"front": {"open": 9}, "back": {"covered": 9}}
    assert row["hole_volume_mm3"] == pytest.approx(9 * math.pi * 0.15**2 * 1.6, rel=0.002)
    assert row["solder_volume_mm3"] == pytest.approx(16 * 0.12 * 0.5)
    assert row["smallest_pitch_mm"] == pytest.approx(1.0)
    assert row["smallest_hole_to_pad_edge_mm"] == pytest.approx(0.85, abs=0.001)
    assert row["barrel_copper_mm2"] == pytest.approx(9 * math.pi * 0.02 * 0.32, abs=0.001)


@pytest.mark.parametrize("extra, setup", [
    ("(filling yes)", ()),
])
def test_a_marked_hole_is_not_open_but_stays_unproven_without_a_fab(tmp_path: Path, extra: str, setup: tuple) -> None:
    pcb = board(tmp_path, part("R1", ep()), via(100, 80, extra))
    edit_setup(pcb, *setup)
    report = check(pcb)
    assert set(kinds(report)) == {"free_via_in_pad"}
    assert report["summary"]["holes_marked_filled_or_capped"] == 1
    assert report["summary"]["coverage_gaps"] == ["process_marks_without_a_manufacturer"]
    assert "coverage_gaps" in report["summary"] and not report["summary"]["coverage_complete"]
    fab = check(pcb, manufacturer="jlcpcb")
    assert fab["summary"]["coverage_complete"], fab["summary"]


def test_a_mark_the_reader_does_not_know_is_unmeasured_never_clean(tmp_path: Path, monkeypatch) -> None:
    pcb = board(tmp_path, part("R1", ep()), via(100, 80))
    root = write_layer.load(pcb)
    next(c for c in root.children if c.name == "via").append(parse_string("(filling maybe)"))
    monkeypatch.setattr(pad_vias.write_layer, "load", lambda _path: root)
    report = check(pcb)
    assert report["status"] == "incomplete"
    assert "maybe" in report["unmeasured"][0]["reason"]


def test_the_fab_process_limits(tmp_path: Path) -> None:
    pcb = board(tmp_path, part("R1", ep()), via(100, 80, "(filling yes) (capping yes)", drill=0.6, size=1.2))
    texts = [f["text"] for f in check(pcb, manufacturer="jlcpcb")["findings"] if f["kind"].startswith("fab_limit:")]
    assert any("filled_and_capped" in t and "0.5" in t for t in texts), texts
    unknown = check(pcb, manufacturer="eurocircuits", config_id="2layer_35um_pattern6_drillC")
    assert "filled_and_capped_not_in_fab_profile" in unknown["summary"]["coverage_gaps"]


def test_a_limit_the_fab_does_not_publish_is_a_gap_not_a_pass(tmp_path: Path) -> None:
    pcb = board(tmp_path, part("U1", ep(), hole(0, 0), hole(1, 0)))
    report = check(pcb, manufacturer="jlcpcb", layer_count=1)  # its 1-layer page gives no ring
    assert report["pads"][0]["fab_limits_not_published"] == ["min_annular_ring_mm"]
    assert "fab_limits_not_published" in report["summary"]["coverage_gaps"]


def test_a_via_inside_a_footprint_is_unmeasured(tmp_path: Path, monkeypatch) -> None:
    pcb = board(tmp_path, part("U1", ep()))
    root = write_layer.load(pcb)
    next(c for c in root.children if c.name == "footprint").append(parse_string(via(0, 0)))
    monkeypatch.setattr(pad_vias.write_layer, "load", lambda _path: root)
    report = check(pcb)
    assert report["status"] == "incomplete" and "via inside a footprint" in report["unmeasured"][0]["reason"]


def test_a_blind_via_does_not_reach_the_far_side_and_has_no_volume(tmp_path: Path) -> None:
    pcb = board(tmp_path, part("R1", ep()))
    root = write_layer.load(pcb)
    layers = next(c for c in root.children if c.name == "layers")
    for k, name in enumerate(("In1.Cu", "In2.Cu")):
        layers.children.insert(1 + k, parse_string(f'({4 + 2 * k} "{name}" signal)'))
    root.append(parse_string(via(100, 80, kind="blind", layers='"F.Cu" "In1.Cu"')))
    write_layer.save(root, pcb)
    report = check(pcb)
    assert report["pads"][0]["mask_state"]["back"] == {"not_reached": 1}
    assert report["pads"][0]["hole_volume_mm3"] is None
    assert "hole_volume_unknown" in report["summary"]["coverage_gaps"]
    assert "covered_on_far_side_only" not in kinds(report)


def test_a_failed_plot_judges_nothing(tmp_path: Path, monkeypatch) -> None:
    pcb = board(tmp_path, part("U1", ep(), hole(0, 0)))

    def broken(_path):
        raise gerber_openings.GerberError("cut off")

    monkeypatch.setattr(gerber_openings, "read_openings", broken)
    report = check(pcb)
    assert report["status"] == "incomplete" and "cut off" in report["reason"]
    assert report["summary"]["coverage_complete"] is False


def test_an_unmeasured_pad_counts_only_with_a_hole_near_it(tmp_path: Path) -> None:
    trapezoid = ep("4 4", extra="(rect_delta 0.5 0)", shape="trapezoid")
    near = check(board(tmp_path / "a", part("U1", trapezoid), via(100, 80)))
    assert near["status"] == "incomplete" and near["unmeasured"][0]["item"] == "U1.9 (front)"
    far = check(board(tmp_path / "b", part("U1", trapezoid), part("U2", ep(), at="120 80"), via(110, 80)))
    assert far["status"] == "none_found"


def test_nothing_to_check_is_not_clean(tmp_path: Path) -> None:
    assert check(board(tmp_path))["status"] == "incomplete"


def accept(pcb: Path, **change) -> None:
    entry = {"pad": "U1.9", "side": "front", "kinds": ["open_hole_under_paste", "covered_on_far_side_only"], "holes": 1,
             "max_drill_mm": 0.3, "reason": "heatsink below, the user accepts it"} | change
    path = pad_vias.accepted_path(pcb)
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"accepted": [entry]}), encoding="utf-8")


@pytest.mark.parametrize("change", [{"reason": " "}])
def test_a_decision_that_is_not_exact_is_an_error(tmp_path: Path, change: dict) -> None:
    pcb = board(tmp_path, part("U1", ep(), hole(0, 0)))
    accept(pcb, **change)
    assert check(pcb)["status"] == "error"


@pytest.mark.parametrize("kw", [{"stencil_mm": 0}])
def test_bad_input_is_an_error(tmp_path: Path, kw: dict) -> None:
    assert check(board(tmp_path, part("U1", ep(), hole(0, 0))), **kw)["status"] == "error"


def test_the_check_never_writes(tmp_path: Path) -> None:
    pcb = board(tmp_path, part("U1", ep(), hole(0, 0)))
    before = {p: p.read_bytes() for p in pcb.parent.rglob("*") if p.is_file()}
    check(pcb, detail=True)
    assert {p: p.read_bytes() for p in pcb.parent.rglob("*") if p.is_file()} == before


# --- findings of the first review -----------------------------------------------------------------------------------


def test_a_non_plated_hole_in_a_pad_is_found_and_held_to_its_own_limit(tmp_path: Path) -> None:
    npth = f'(pad "" np_thru_hole circle (at 0 0) (size 0.3 0.3) (drill 0.3) (layers "*.Cu" "*.Mask") {uid()})'
    report = check(board(tmp_path, part("U1", ep(), npth)), manufacturer="jlcpcb")
    assert kinds(report)["open_hole_under_paste"] == 1
    assert kinds(report)["fab_limit:min_npth_drill_mm"] == 1
    assert report["pads"][0]["barrel_copper_mm2"] == 0


def test_a_decision_on_one_fab_figure_or_drill_does_not_cover_another(tmp_path: Path) -> None:
    pcb = board(tmp_path / "a", part("U1", ep(), hole(0, 0), hole(0.5, 0)))
    ring = "fab_limit:min_annular_ring_mm"
    accept(pcb, kinds=[ring], holes=2)
    accepted = {f["kind"] for f in check(pcb, manufacturer="jlcpcb")["findings"] if "accepted_reason" in f}
    assert accepted == {ring}
    accept(pcb, kinds=["fab_limit"], holes=2)
    assert check(pcb)["status"] == "error"
    wide = board(tmp_path / "b", part("U1", ep(), hole(0, 0, drill=1.2, size=1.6)))
    accept(wide)
    assert check(wide)["summary"]["accepted"] == 0 and len(check(wide)["accepted_but_changed"]) == 2


@pytest.mark.parametrize("token", ['(backdrill (size 1.6) (layers "F.Cu" "In1.Cu"))'])
def test_a_machined_hole_that_can_reach_an_opening_is_unmeasured(tmp_path: Path, monkeypatch, token: str) -> None:
    windows = [ep("1.6 4", '"F.Mask" "F.Paste"', f"{x} 0", number="") for x in (-1.2, 1.2)]
    pcb = board(tmp_path, part("U1", ep(layers='"F.Cu"'), *windows, hole(0, 0)), via(110, 90))
    assert check(pcb)["status"] == "none_found"
    root = write_layer.load(pcb)
    pads = next(c for c in root.children if c.name == "footprint").children
    next(c for c in pads if c.name == "pad" and c.children[1].value == "thru_hole").append(parse_string(token))
    next(c for c in root.children if c.name == "via").append(parse_string(token))  # far from every opening: no matter
    monkeypatch.setattr(pad_vias.write_layer, "load", lambda _path: root)
    report = check(pcb)
    assert report["status"] == "incomplete" and len(report["unmeasured"]) == 1
    assert "wider than its drill" in report["unmeasured"][0]["reason"]


@pytest.mark.parametrize("web, found", [(0.0001, True)])
def test_a_mask_web_too_thin_to_rely_on_is_a_finding(tmp_path: Path, web: float, found: bool) -> None:
    edge = 0.15 + web
    window = ep(f"{2 - edge} 4", '"F.Mask" "F.Paste"', f"{(2 + edge) / 2} 0", number="")
    report = check(board(tmp_path, part("U1", ep(layers='"F.Cu"'), window, hole(0, 0))))
    assert ("thin_mask_beside_hole" in kinds(report)) is found, report["pads"]
    assert report["status"] == ("findings" if found else "none_found")


def test_a_plugged_vias_gap_counts_on_the_far_side_too(tmp_path: Path) -> None:
    plugged = "(plugging (front yes) (back yes))"
    windows = [ep("1.4 4", '"F.Mask" "F.Paste"', f"{x} 0", number="") for x in (-1.3, 1.3)]  # 0.45 mm in front
    near = part("C1", ep("1 1", '"B.Cu" "B.Mask"', number="1"), at="100.75 80", layer="B.Cu")  # 0.1 mm on the back
    pcb = board(tmp_path, part("U1", ep(layers='"F.Cu"'), *windows), near, via(100, 80, plugged))
    assert "fab_limit:plugged_gap" in kinds(check(pcb, manufacturer="jlcpcb", references=["U1"]))


# --- findings of delta review 1 -------------------------------------------------------------------------------------


def test_a_thin_web_beside_an_unmeasured_pad_is_told(tmp_path: Path) -> None:
    poly = "(options (clearance outline) (anchor rect)) (primitives (gr_poly (pts (xy -2 -0.2) (xy 2 -0.2) (xy 2 0.2) (xy -2 0.2)) (width 0) (fill yes)))"
    custom = ep("0.4 0.4", extra=poly, shape="custom")
    far = part("U2", ep(), at="120 80")
    x = 100 + math.hypot(2, 0.2) + 0.15 + 0.03  # 0.03 mm beyond the pad's bounding circle
    report = check(board(tmp_path / "a", part("U1", custom), far, via(x, 80)))
    assert report["status"] == "incomplete" and report["unmeasured"][0]["item"] == "U1.9 (front)"
    assert check(board(tmp_path / "b", part("U1", custom), far, via(x + 0.1, 80)))["status"] == "none_found"


def test_a_plated_hole_of_the_pads_own_number_beside_it_is_judged(tmp_path: Path) -> None:
    own = hole(1.7, 0, number="1", drill=0.9, size=1.5, layers='"*.Cu" "*.Mask"')
    report = check(board(tmp_path, part("J1", ep("2 2", number="1"), own)))
    assert "hole_beside_pad_in_opening" in kinds(report)
    assert any("another pad number" in n for n in report["not_checked"])
