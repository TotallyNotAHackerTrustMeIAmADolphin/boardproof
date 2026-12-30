"""check_vias_in_pads (src/boardproof/pad_vias.py; GitHub issue 467).

Boards are built through the write layer (tests/test_copper_width.py's helpers); the openings are real kicad-cli plots.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.client.client import Client

from boardproof import gerber_openings, pad_vias, write_layer
from boardproof.server import build_server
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


def test_the_volume_finding_follows_the_assumptions(tmp_path: Path) -> None:
    pcb = board(tmp_path, part("U1", ep(), hole(0, 0)))
    assert "hole_volume_exceeds_solder" not in kinds(check(pcb))  # 0.11 mm3 against 0.96
    assert "hole_volume_exceeds_solder" in kinds(check(pcb, metal_fraction=0.05))


def test_vias_in_covered_strips_between_mask_windows_are_not_a_finding(tmp_path: Path) -> None:
    """The layout the field report used: whole copper, split mask and paste, holes in the covered strip."""
    windows = [ep("1.7 4", '"F.Mask" "F.Paste"', f"{x} 0", number="") for x in (-1.15, 1.15)]
    report = check(board(tmp_path, part("U1", ep(layers='"F.Cu"'), *windows, hole(0, 1), hole(0, -1))))
    assert report["status"] == "none_found", report["findings"]
    [row] = report["pads"]
    assert row["mask_state"] == {"front": {"covered": 2}, "back": {"covered": 2}}
    assert row["smallest_gap_covered_hole_to_opening_mm"] == pytest.approx(0.15, abs=0.001)
    assert row["mask_opening_mm2"] == pytest.approx(13.6)


def test_a_hole_reaching_into_an_opening_is_partly_open(tmp_path: Path) -> None:
    window = ep("1.9 4", '"F.Mask" "F.Paste"', "1.05 0", number="")  # its edge at x = 0.1
    report = check(board(tmp_path, part("U1", ep(layers='"F.Cu"'), window, hole(0, 0))))
    assert report["pads"][0]["mask_state"]["front"] == {"partly_open": 1}
    assert kinds(report)["open_hole_under_paste"] == 1


def test_open_beside_the_paste_is_its_own_kind_and_so_is_a_pad_without_paste(tmp_path: Path) -> None:
    beside = part("U1", ep(layers='"F.Cu" "F.Mask"'), ep("1 4", '"F.Paste"', "1.5 0", number=""), hole(-1, 0))
    assert kinds(check(board(tmp_path / "a", beside)))["open_hole_in_solder_opening"] == 1
    bare = part("U1", ep(layers='"F.Cu" "F.Mask"'), hole(-1, 0))
    assert kinds(check(board(tmp_path / "b", bare))) == {"open_hole_in_bare_opening": 1}


def test_the_far_side_state_is_told(tmp_path: Path) -> None:
    both = part("U1", ep(), hole(0, 0, layers='"*.Cu" "*.Mask"'))
    report = check(board(tmp_path, both))
    assert report["pads"][0]["mask_state"] == {"front": {"open": 1}, "back": {"open": 1}}
    assert "covered_on_far_side_only" not in kinds(report)


def test_a_free_via_in_a_pad_and_one_on_its_edge(tmp_path: Path) -> None:
    report = check(board(tmp_path, part("R1", ep("2 3")), via(100, 80), via(101, 80.5)))
    assert kinds(report)["free_via_in_pad"] == 2
    assert kinds(report)["hole_crosses_pad_edge"] == 1
    assert report["pads"][0]["smallest_hole_to_pad_edge_mm"] == 0.0


def test_an_untented_via_beside_the_pad_in_a_shared_opening(tmp_path: Path) -> None:
    extra = "(tenting (front no) (back yes))"
    report = check(board(tmp_path, part("R1", ep("2 2")), via(101.2, 80, extra, size=0.5)))
    assert kinds(report)["hole_beside_pad_in_opening"] == 1
    assert check(board(tmp_path / "b", part("R1", ep("2 2")), via(101.2, 80, size=0.5)))["status"] == "none_found"


def test_a_turned_back_side_part_is_read_on_its_own_side(tmp_path: Path) -> None:
    pads = (ep("4 2", '"B.Cu" "B.Mask" "B.Paste"', "0 0 30"), hole(1.6, 0.0))
    [row] = check(board(tmp_path, part("U2", *pads, at="105 85 30", layer="B.Cu")))["pads"]
    assert (row["side"], row["under_paste"]) == ("back", 1)
    assert row["mask_state"] == {"back": {"open": 1}, "front": {"covered": 1}}


def test_pads_that_share_an_edge_are_one_piece_also_when_turned(tmp_path: Path) -> None:
    def turned(angle: int) -> dict:
        pads = (ep("2 2", at=f"0 0 {angle}"), ep("0.5 0.5", at=f"0 1.25 {angle}"), hole(0, 0))
        [row] = check(board(tmp_path / str(angle), part("U1", *pads, at=f"105 85 {angle}")))["pads"]
        return row["pad_area_mm2"]

    assert turned(0) == turned(30) == pytest.approx(4.25, abs=0.001)


@pytest.mark.parametrize("extra, setup", [
    ("(filling yes)", ()), ("(capping yes)", ()), ("(filling none)", ("(filling yes)",)), ("", ("(capping yes)",)),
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


@pytest.mark.parametrize("extra, setup", [("(filling no)", ("(filling yes)",)), ("", ("(filling no)",))])
def test_a_via_that_is_not_marked_is_judged(tmp_path: Path, extra: str, setup: tuple) -> None:
    pcb = board(tmp_path, part("R1", ep()), via(100, 80, extra))
    edit_setup(pcb, *setup)
    assert kinds(check(pcb))["open_hole_under_paste"] == 1


def test_the_board_default_does_not_mark_a_footprint_hole(tmp_path: Path) -> None:
    pcb = board(tmp_path, part("U1", ep(), hole(0, 0)))
    edit_setup(pcb, "(filling yes)")
    assert kinds(check(pcb))["open_hole_under_paste"] == 1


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


def test_plugged_vias_need_closed_mask_and_the_fabs_gap(tmp_path: Path) -> None:
    plugged = "(plugging (front yes) (back yes))"
    pcb = board(tmp_path, part("R1", ep()), via(100, 80, plugged))
    assert kinds(check(pcb))["plugged_hole_open"] == 1
    assert kinds(check(pcb))["open_hole_under_paste"] == 1  # mask ink is not a filled and capped via
    windows = [ep("1.7 4", '"F.Mask" "F.Paste"', f"{x} 0", number="") for x in (-1.15, 1.15)]
    strip = board(tmp_path / "b", part("U1", ep(layers='"F.Cu"'), *windows), via(100, 80, plugged))
    texts = [f["text"] for f in check(strip, manufacturer="jlcpcb")["findings"] if f["kind"].startswith("fab_limit:")]
    assert any("0.35 mm from hole to mask opening" in t for t in texts), texts


def test_fab_figures_for_drill_ring_and_hole_distance(tmp_path: Path) -> None:
    pcb = board(tmp_path, part("U1", ep(), hole(0, 0), hole(0.5, 0)))
    texts = " | ".join(f["text"] for f in check(pcb, manufacturer="jlcpcb")["findings"] if f["kind"].startswith("fab_limit:"))
    assert "min_annular_ring_mm is 0.18, smallest here 0.15" in texts
    assert "min_pad_hole_to_hole_mm is 0.45, smallest here 0.2" in texts
    assert not any(k.startswith("fab_limit") for k in kinds(check(pcb)))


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


def test_no_thickness_means_no_volume(tmp_path: Path) -> None:
    pcb = board(tmp_path, part("U1", ep(), hole(0, 0)))
    edit_setup(pcb, thickness=False)
    report = check(pcb)
    assert report["pads"][0]["hole_volume_mm3"] is None
    assert "hole_volume_unknown" in report["summary"]["coverage_gaps"]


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


def test_references_narrow_the_call_and_an_unknown_pattern_is_told(tmp_path: Path) -> None:
    pcb = board(tmp_path, part("U1", ep(), hole(0, 0)), part("U2", ep(), at="110 80"))
    assert check(pcb, references=["U2"])["status"] == "none_found"
    assert check(pcb, references=["U2", "Q*"])["unknown_patterns"] == ["Q*"]
    assert check(pcb, references=["U2", "Q*"])["status"] == "incomplete"


def test_large_pads_without_holes_and_copper_under_the_mask(tmp_path: Path) -> None:
    pcb = board(tmp_path, part("U1", ep(), ep(layers='"B.Cu"'), ep("1 1", at="4 0", number="1")))
    report = check(pcb)
    assert report["large_pads_without_holes"]["pads"] == ["U1.9 (front, 16.0 mm2)"]
    assert report["summary"]["copper_without_an_opening"] == 1
    assert check(pcb, min_pad_area_mm2=0.5)["large_pads_without_holes"]["count"] == 2


def accept(pcb: Path, **change) -> None:
    entry = {"pad": "U1.9", "side": "front", "kinds": ["open_hole_under_paste", "covered_on_far_side_only"], "holes": 1,
             "max_drill_mm": 0.3, "reason": "heatsink below, the user accepts it"} | change
    path = pad_vias.accepted_path(pcb)
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"accepted": [entry]}), encoding="utf-8")


def test_an_accepted_finding_stays_visible_with_its_reason(tmp_path: Path) -> None:
    pcb = board(tmp_path, part("U1", ep(), hole(0, 0)))
    accept(pcb)
    report = check(pcb)
    assert report["status"] == "findings_accepted"
    assert kinds(report) == {"open_hole_under_paste": 1, "covered_on_far_side_only": 1}
    assert {f["accepted_reason"] for f in report["findings"]} == {"heatsink below, the user accepts it"}
    assert report["summary"]["accepted"] == 2


@pytest.mark.parametrize("change", [{"kinds": ["free_via_in_pad"]}, {"side": "back"}, {"pad": "U1.8"}])
def test_a_decision_covers_only_what_it_names(tmp_path: Path, change: dict) -> None:
    pcb = board(tmp_path, part("U1", ep(), hole(0, 0)))
    accept(pcb, **change)
    report = check(pcb)
    assert report["status"] == "findings" and report["summary"]["accepted"] == 0
    assert len(report["accepted_without_a_finding"]) == 1


def test_more_holes_than_accepted_or_a_doubled_reference_reopens_it(tmp_path: Path) -> None:
    more = board(tmp_path / "a", part("U1", ep(), hole(0, 0), hole(1, 0)))
    accept(more)
    assert check(more)["status"] == "findings" and len(check(more)["accepted_but_changed"]) == 2
    doubled = board(tmp_path / "b", part("U1", ep(), hole(0, 0)), part("U1", ep(), hole(0, 0), at="110 80"))
    accept(doubled)
    assert check(doubled)["status"] == "findings"


@pytest.mark.parametrize("change", [{"reason": " "}, {"holes": 0}, {"holes": True}, {"max_drill_mm": 0}, {"kinds": ["all"]}, {"kinds": []},
                                    {"side": "both"}, {"note": "x"}])
def test_a_decision_that_is_not_exact_is_an_error(tmp_path: Path, change: dict) -> None:
    pcb = board(tmp_path, part("U1", ep(), hole(0, 0)))
    accept(pcb, **change)
    assert check(pcb)["status"] == "error"


@pytest.mark.parametrize("kw", [{"stencil_mm": 0}, {"stencil_mm": 5}, {"metal_fraction": 1.5}, {"plating_mm": math.nan},
                                {"min_pad_area_mm2": True}, {"references": []}, {"references": "U1"}, {"detail": 1},
                                {"manufacturer": "nobody"}, {"config_id": "x"}])
def test_bad_input_is_an_error(tmp_path: Path, kw: dict) -> None:
    assert check(board(tmp_path, part("U1", ep(), hole(0, 0))), **kw)["status"] == "error"


def test_the_check_never_writes(tmp_path: Path) -> None:
    pcb = board(tmp_path, part("U1", ep(), hole(0, 0)))
    before = {p: p.read_bytes() for p in pcb.parent.rglob("*") if p.is_file()}
    check(pcb, detail=True)
    assert {p: p.read_bytes() for p in pcb.parent.rglob("*") if p.is_file()} == before


@pytest.mark.asyncio
async def test_the_tool_answers_through_the_server(tmp_path: Path) -> None:
    pcb = board(tmp_path, part("U1", ep(), hole(0, 0)))
    async with Client(build_server()) as client:
        await client.call_tool("load_toolset", {"name": "verification"})
        out = await client.call_tool("check_vias_in_pads", {"pcb_path": str(pcb), "detail": True})
    report = json.loads(out.content[0].text)
    assert report["status"] == "findings"
    assert report["pads"][0]["hole_list"][0]["front"] == "open"


# --- findings of the first review -----------------------------------------------------------------------------------


@pytest.mark.parametrize("own", [True, False])
def test_a_plated_hole_beside_the_copper_under_the_pads_paste_is_found(tmp_path: Path, own: bool) -> None:
    wide = ep("4 2", '"F.Mask" "F.Paste"', "2 0", number="")
    parts = [part("U1", ep("2 2"), wide, *([hole(2.5, 0)] if own else []))]
    if not own:
        parts.append(part("J1", hole(0, 0, number="1"), at="102.5 80"))
    report = check(board(tmp_path, *parts))
    assert kinds(report)["open_hole_under_paste"] == 1 and kinds(report)["hole_beside_pad_in_opening"] == 1


def test_a_components_own_pin_beside_a_pad_is_not_listed(tmp_path: Path) -> None:
    pin = hole(1.6, 0, number="1", drill=0.8, size=1.4, layers='"*.Cu" "*.Mask"')
    assert check(board(tmp_path, part("U1", ep("2 2"), pin)))["status"] == "none_found"


def test_a_non_plated_hole_in_a_pad_is_found_and_held_to_its_own_limit(tmp_path: Path) -> None:
    npth = f'(pad "" np_thru_hole circle (at 0 0) (size 0.3 0.3) (drill 0.3) (layers "*.Cu" "*.Mask") {uid()})'
    report = check(board(tmp_path, part("U1", ep(), npth)), manufacturer="jlcpcb")
    assert kinds(report)["open_hole_under_paste"] == 1
    assert kinds(report)["fab_limit:min_npth_drill_mm"] == 1
    assert report["pads"][0]["barrel_copper_mm2"] == 0


def test_a_decision_counts_every_piece_of_the_pad(tmp_path: Path) -> None:
    pieces = (ep("2 2", at="-3 0"), ep("2 2", at="3 0"))
    one = board(tmp_path / "a", part("U1", *pieces, hole(-3, 0)))
    accept(one)
    assert check(one)["status"] == "findings_accepted"
    two = board(tmp_path / "b", part("U1", *pieces, hole(-3, 0), hole(3, 0)))
    accept(two)
    assert check(two)["status"] == "findings" and check(two)["summary"]["accepted"] == 0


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


def test_a_pad_number_with_a_dot_is_selected_and_accepted(tmp_path: Path) -> None:
    pcb = board(tmp_path, part("U1", ep(number="9.1"), hole(0, 0, number="9.1"), ep("1 1", at="5 0", number="1")))
    assert kinds(check(pcb, references=["U1"]))["open_hole_under_paste"] == 1
    accept(pcb, pad="U1.9.1")
    assert check(pcb)["status"] == "findings_accepted"


@pytest.mark.parametrize("margin, other", [
    ("", f'(pad "" np_thru_hole oval (at 6 0) (size 10 1) (drill oval 10 1) (layers "*.Cu" "*.Mask") {uid()})'),
    ("(solder_mask_margin 5)", ""),  # the opening reaches 7 mm, far beyond the copper
])
def test_an_unmeasured_pad_is_told_when_a_slot_or_its_opening_reaches_a_hole(tmp_path: Path, margin: str, other: str) -> None:
    trapezoid = ep("4 4", extra=f"(rect_delta 0.5 0) {margin}", shape="trapezoid")
    free = () if other else (via(106.5, 80),)
    report = check(board(tmp_path, part("U1", trapezoid, *([other] if other else [])), part("U2", ep(), at="100 92"), *free))
    assert report["status"] == "incomplete" and [u["item"] for u in report["unmeasured"]] == ["U1.9 (front)"]


@pytest.mark.parametrize("token", ["(front_post_machining counterbore (size 1.6) (depth 0.4))", '(backdrill (size 1.6) (layers "F.Cu" "In1.Cu"))'])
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


@pytest.mark.parametrize("web, found", [(0.0001, True), (0.01, True), (0.045, True), (0.055, False)])
def test_a_mask_web_too_thin_to_rely_on_is_a_finding(tmp_path: Path, web: float, found: bool) -> None:
    edge = 0.15 + web
    window = ep(f"{2 - edge} 4", '"F.Mask" "F.Paste"', f"{(2 + edge) / 2} 0", number="")
    report = check(board(tmp_path, part("U1", ep(layers='"F.Cu"'), window, hole(0, 0))))
    assert ("thin_mask_beside_hole" in kinds(report)) is found, report["pads"]
    assert report["status"] == ("findings" if found else "none_found")


def test_the_hole_distance_counts_holes_not_pairs(tmp_path: Path) -> None:
    grid = [hole(x, y) for x in (-0.65, 0, 0.65) for y in (-0.65, 0, 0.65)]
    report = check(board(tmp_path, part("U1", ep(), *grid)), manufacturer="jlcpcb")
    assert kinds(report)["fab_limit:min_pad_hole_to_hole_mm"] == 9


def test_the_fab_process_has_a_smallest_hole(tmp_path: Path) -> None:
    pcb = board(tmp_path, part("R1", ep()), via(100, 80, "(filling yes) (capping yes)", drill=0.1, size=0.6))
    assert kinds(check(pcb, manufacturer="jlcpcb"))["fab_limit:filled_and_capped_hole_size"] == 1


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


def test_a_trapezoids_corner_beyond_its_size_is_in_reach(tmp_path: Path) -> None:
    long = ep("4 1", extra="(rect_delta 0 3.8)", shape="trapezoid")  # a corner lies near (2, 2.4), the size's circle ends at 2.06
    report = check(board(tmp_path, part("U1", long), part("U2", ep(), at="120 80"), via(101.9, 82.0), via(101.9, 78.0), via(98.1, 82.0), via(98.1, 78.0)))
    assert report["unmeasured"] and report["status"] == "incomplete"


def test_a_filled_covered_via_beside_a_pad_is_no_finding(tmp_path: Path) -> None:
    filled = "(filling yes) (capping yes)"
    covered = check(board(tmp_path / "a", part("U1", ep("2 2")), via(101.18, 80, filled, size=0.5)), manufacturer="jlcpcb")
    assert "hole_beside_pad_in_opening" not in kinds(covered)
    opened = check(board(tmp_path / "b", part("U1", ep("2 2")), via(101.18, 80, filled + " (tenting (front no) (back yes))", size=0.5)),
                   manufacturer="jlcpcb")
    assert kinds(opened)["hole_beside_pad_in_opening"] == 1


def test_a_plated_hole_of_the_pads_own_number_beside_it_is_judged(tmp_path: Path) -> None:
    own = hole(1.7, 0, number="1", drill=0.9, size=1.5, layers='"*.Cu" "*.Mask"')
    report = check(board(tmp_path, part("J1", ep("2 2", number="1"), own)))
    assert "hole_beside_pad_in_opening" in kinds(report)
    assert any("another pad number" in n for n in report["not_checked"])


def test_another_pads_hole_under_this_pads_paste_is_found_unless_it_has_paste_itself(tmp_path: Path) -> None:
    wide = ep("4 2", '"F.Mask" "F.Paste"', "2 0", number="")
    bare = part("U1", ep("2 2"), wide, hole(2.5, 0, number="1", layers='"*.Cu" "*.Mask"'))
    assert kinds(check(board(tmp_path / "a", bare)))["open_hole_under_paste"] == 1
    pasted = part("U1", ep("2 2"), wide, hole(2.5, 0, number="1", layers='"*.Cu" "*.Mask" "F.Paste"'))
    assert check(board(tmp_path / "b", pasted))["status"] == "none_found"


def test_a_covered_via_near_the_copper_but_far_from_an_opening_is_not_counted(tmp_path: Path) -> None:
    pads = part("U1", ep("3 3", '"F.Cu"'), ep("2 2", '"F.Mask" "F.Paste"', number=""), hole(0, 0))
    report = check(board(tmp_path, pads, via(101.68, 80, size=0.4)))  # 0.03 mm beside the copper, 0.53 mm from the opening
    assert report["pads"][0]["holes"] == 1


def test_a_machined_hole_without_a_size_is_unmeasured(tmp_path: Path, monkeypatch) -> None:
    pcb = board(tmp_path, part("U1", ep()), via(120, 90))
    root = write_layer.load(pcb)
    next(c for c in root.children if c.name == "via").append(parse_string("(front_post_machining counterbore)"))
    monkeypatch.setattr(pad_vias.write_layer, "load", lambda _path: root)
    assert check(pcb)["status"] == "incomplete"


@pytest.mark.parametrize(("pads", "no_smd"), [
    ((hole(0, 0),), True),
    ((hole(0, 0), ep()), None),
    ((hole(0, 0), ep(layers='"F.Paste" "F.Mask"', at="20 20")), None),  # paste without a pad on copper: what it solders is not known
])
def test_a_board_without_any_smd_pad_is_said_to_have_none_and_an_unread_pad_is_not_none(tmp_path: Path, pads, no_smd) -> None:
    report = check(board(tmp_path, part("J1", *pads)))
    assert report["summary"].get("no_smd_pad") is no_smd, report


@pytest.mark.parametrize(("summary", "state"), [
    ({"no_smd_pad": True, "coverage_gaps": ["nothing_checked"]}, "not_applicable"),
    ({"no_smd_pad": True, "coverage_gaps": ["nothing_checked", "unmeasured"]}, "incomplete"),
    ({"coverage_gaps": ["nothing_checked"]}, "incomplete"),
])
def test_the_pre_order_item_does_not_apply_only_when_there_is_no_smd_pad(monkeypatch, tmp_path: Path, summary, state) -> None:
    from boardproof import pre_order_check

    monkeypatch.setattr(pad_vias, "check_vias_in_pads", lambda *_a, **_k: {"status": "incomplete", "summary": summary, "findings": []})
    assert pre_order_check._vias_in_pads(tmp_path / "b.kicad_pcb", "jlcpcb", lambda: (2, 1.0, None), False)["state"] == state


@pytest.mark.parametrize("why", ["unread", "unmeasured"])
def test_what_could_not_be_read_is_never_no_smd_pad(tmp_path: Path, monkeypatch, why: str) -> None:
    pcb = board(tmp_path, part("J1", hole(0, 0)))
    read = pad_vias._read

    def with_a_gap(root):
        out = read(root)
        if why == "unread":
            out["unread_copper"] = [{"item": "U1.1", "reference": "U1", "side": "front", "centre": (10.0, 10.0), "reach": 0.1, "reason": "x"}]
        else:
            out["unmeasured"] = [{"item": "via", "reason": "x"}]
        return out

    monkeypatch.setattr(pad_vias, "_read", with_a_gap)
    report = check(pcb)
    assert "no_smd_pad" not in report["summary"], report


@pytest.mark.parametrize(("pads", "named"), [
    ((hole(0, 0, layers='"*.Cu" "F.Paste" "F.Mask"'),), ["J1.9"]),  # pin in paste
    ((ep(layers='"F.Cu"'),), ["J1.9"]),  # SMD copper without an opening
])
def test_pads_that_nothing_judged_are_named(tmp_path: Path, pads, named) -> None:
    report = check(board(tmp_path, part("J1", *pads)))
    assert report["summary"]["coverage_gaps"] == ["nothing_checked"] and report["summary"]["pads_not_judged"] == named, report


def test_the_unjudged_pads_keep_to_the_references_asked_for(tmp_path: Path) -> None:
    pin = hole(0, 0, layers='"*.Cu" "F.Paste" "F.Mask"')
    report = check(board(tmp_path, part("J1", pin), part("K1", pin, at="120 80")), references=["J*"])
    assert report["summary"]["pads_not_judged"] == ["J1.9"], report


def test_an_unread_pad_of_another_reference_is_not_named(tmp_path: Path) -> None:
    unread = ep(shape="trapezoid", extra="(rect_delta 0.5 0)", at="20 20")
    pin = hole(0, 0, layers='"*.Cu" "F.Paste" "F.Mask"')
    report = check(board(tmp_path, part("J1", pin), part("U1", unread, at="120 80")), references=["J*"])
    assert report["summary"]["pads_not_judged"] == ["J1.9"], report
