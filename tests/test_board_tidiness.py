"""report_board_tidiness (src/boardproof/board_tidiness.py; GitHub issue 519).

Boards: the ``simple_led`` fixture plus nodes added through the write layer, far from its parts. The DRC-backed check
``free_ends`` runs the real kicad-cli once; elsewhere it is left out or its report is replaced.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer
from tests.test_alignment_offsets import _uuid, board, seg, via

from boardproof import board_tidiness as bt
from boardproof import kicad_cli, raw_geometry, track_jogs, write_layer
from boardproof.toolsets import verification


NAMES = ("pcb_path", "checks", "mini_diagonal_max_mm", "row_line_tol_mm", "row_gap_max_mm", "row_pitch_tol_mm", "grid_mm", "detail",
         "pair_tol_mm", "pair_group_max", "pair_patterns", "net_counts", "short_step_max_mm", "overview")


def part(ref, x, y, angle=0, lib="R:R0603", side="F.Cu", pads=((-0.8, 0), (0.8, 0))) -> str:
    """A footprint; a pad's stored angle is board-absolute, so it carries the footprint's."""
    body = " ".join(f'(pad "{i}" smd rect (at {px} {py} {angle}) (size 0.8 0.9) (layers "{side}") {_uuid()})'
                    for i, (px, py) in enumerate(pads, 1))
    return (f'(footprint "{lib}" (layer "{side}") {_uuid()} (at {x} {y} {angle}) '
            f'(property "Reference" "{ref}" (at 0 0 0) (layer "F.SilkS") {_uuid()}) {body})')


def report(pcb: Path, *checks: str, **kw) -> dict:
    return bt.report_board_tidiness(pcb, list(checks) or None, **kw)


def rows(pcb: Path, **kw) -> list[dict]:
    out = report(pcb, "part_rows", detail=True, **kw)
    assert out["status"] in ("findings", "incomplete"), out
    return out["checks"]["part_rows"]["findings"]


def kinds(found: list[dict]) -> list[str]:
    return sorted(f["kind"] for f in found)


# --- part rows ---


def test_an_even_row_has_no_finding(tmp_path: Path) -> None:
    out = report(board(tmp_path, *[part(f"R{i}", 200 + 2 * i, 50) for i in range(10, 14)]), "part_rows")
    assert out["checks"]["part_rows"]["status"] == "none_found" and out["findings_count"] == 0


def test_one_part_off_the_line_is_named_with_its_offset(tmp_path: Path) -> None:
    [f] = rows(board(tmp_path, part("R10", 200, 50), part("R11", 202, 50.2), part("R12", 204, 50), part("R13", 206, 50)))
    assert (f["kind"], f["part"], f["offset_mm"]) == ("row_off_line", "R11", 0.2)
    assert "row along x" in f["line"] and "+0.2000 mm off y 50.0000" in f["line"]


def test_a_column_works_like_a_row(tmp_path: Path) -> None:
    [f] = rows(board(tmp_path, part("R10", 200, 50), part("R11", 199.7, 52), part("R12", 200, 54)))
    assert (f["kind"], f["part"], f["offset_mm"]) == ("row_off_line", "R11", -0.3) and "row along y" in f["line"]


def test_the_line_tolerance_and_the_floor_bound_the_row(tmp_path: Path) -> None:
    def off(d: float) -> list[str]:
        return kinds(rows(board(tmp_path / str(d), *[part(f"R{i}", 200 + 2 * i, 50) for i in (0, 1, 2)], part("R9", 206, 50 + d))))

    assert off(0.5) == ["row_off_line"] and off(0.51) == [] and off(0.001) == [] and off(0.002) == ["row_off_line"]


def test_no_common_line_is_one_finding_for_the_row(tmp_path: Path) -> None:
    [f] = rows(board(tmp_path, part("R10", 200, 50), part("R11", 202, 50.2), part("R12", 204, 50.4)))
    assert f["kind"] == "row_no_common_line" and f["spread_mm"] == 0.4 and f["row"] == ["R10", "R11", "R12"]


def test_uneven_spacing_and_a_free_place_in_the_row(tmp_path: Path) -> None:
    [f] = rows(board(tmp_path / "a", *[part(f"R{x}", x, 50) for x in (200, 202, 204.1, 206)]))
    assert f["kind"] == "row_uneven_pitch" and f["spacing_mm"] == [2.0, 2.1, 1.9]
    assert rows(board(tmp_path / "b", *[part(f"R{x}", x, 50) for x in (200, 202, 204, 208)])) == []  # one place left free
    assert rows(board(tmp_path / "c", *[part(f"R{x}", x, 50) for x in (200, 202, 204.04, 206.04)])) == []  # within 0.05


def test_the_spacing_tolerance_is_a_parameter(tmp_path: Path) -> None:
    pcb = board(tmp_path, *[part(f"R{x}", x, 50) for x in (200, 202, 204.1, 206.1)])
    assert kinds(rows(pcb)) == ["row_uneven_pitch"] and rows(pcb, row_pitch_tol_mm=0.11) == []


def test_the_answer_states_every_limit_it_used(tmp_path: Path) -> None:
    limits = {"mini_diagonal_max_mm": 0.3, "row_line_tol_mm": 0.4, "row_gap_max_mm": 9, "row_pitch_tol_mm": 0.1, "grid_mm": 0.5}
    used = report(board(tmp_path), "part_rows", **limits)["parameters"]
    assert {k: used[k] for k in limits} == limits
    used = report(board(tmp_path / "b"), "part_rows")["parameters"]
    assert {k: used[k] for k in limits} == {"mini_diagonal_max_mm": 0.2, "row_line_tol_mm": 0.5, "row_gap_max_mm": 10.0,
                                            "row_pitch_tol_mm": 0.05, "grid_mm": None}
    assert used["fixed"] == {"angle_tol_deg": 0.5, "same_coordinate_mm": 0.001, "row_min_parts": 3, "mini_diagonal_min_mm": 0.001,
                             "pair_offset_max_share": 0.25, "pair_centre_min_share": 0.5}


def test_each_wrapped_check_states_the_limits_of_its_tool(tmp_path: Path) -> None:
    wrapped = ("bundle_spacing", "stubs", "jogs", "detours", "width_changes", "via_lines")
    got = {c: v["limits"] for c, v in report(board(tmp_path), *wrapped)["checks"].items()}
    assert got == {
        "bundle_spacing": {"max_pitch_mm": 1.0, "parallel_tol_deg": 1.0, "outlier_max_mm": 3.0, "pitch_spread_tol_mm": 0.05},
        "stubs": {"max_exposed_mm2": 0.003, "min_overlap_mm": 1.0, "parallel_tol_deg": 1.0, "short_at_node_mm": 0.6},
        "jogs": {"jog_max_mm": 1.0, "angle_tol_deg": 0.5},
        "detours": {"max_ratio": 1.5, "min_excess_mm": 2.0},
        "width_changes": {"straight_tol_mm": 0.001},
        "via_lines": {"tol_mm": 0.15, "floor_mm": 0.001, "neighbour_max_mm": 3.0},
    }


@pytest.mark.asyncio
async def test_the_tool_hands_on_every_argument(tmp_path: Path, monkeypatch) -> None:
    seen = {}
    monkeypatch.setattr(bt, "report_board_tidiness", lambda *a, **k: seen.update(zip(NAMES, a, strict=False)) or seen.update(k) or {"status": "x"})
    given = dict(zip(NAMES, ("b.kicad_pcb", ["jogs"], 0.3, 0.4, 9.0, 0.1, 0.5, True, 2.0, 5, ["J*"], True, 0.7, True), strict=True))
    mcp = MCPServer("t")
    verification.build(mcp)
    await mcp.call_tool("report_board_tidiness", given)
    assert seen == given


def test_the_texts_name_the_custom_outlines_of_the_position_box() -> None:
    mcp = MCPServer("t")
    verification.build(mcp)
    text = next(t.description for t in mcp._tool_manager.list_tools() if t.name == "report_board_tidiness")
    for said in (" ".join(bt.LIMITS), text, bt.__doc__):
        assert "size rectangles" in said and "custom outlines" in said


def test_a_spacing_exactly_at_the_tolerance_is_even_wherever_the_row_lies(tmp_path: Path) -> None:
    for x0 in (50, 200):
        assert rows(board(tmp_path / str(x0), *[part(f"R{d}", x0 + d, 50) for d in (0, 2, 4.05, 6.05)])) == []


def test_parts_on_one_spot_do_not_break_the_spacing_check(tmp_path: Path) -> None:
    found = rows(board(tmp_path, *[part(f"R{i}", 200 + (i == 3) * 2, 50) for i in range(4)]))
    assert kinds(found) == ["row_uneven_pitch"] and found[0]["spacing_mm"] == [0.0, 0.0, 2.0]


def test_a_part_turned_differently_is_named_and_180_is_its_own_kind(tmp_path: Path) -> None:
    pcb = board(tmp_path, *[part(f"R{i}", 200 + 2 * i, 50, a) for i, a in enumerate((0, 0, 90, 0, 180))])
    assert [(f["kind"], f["part"], f["delta_deg"]) for f in rows(pcb)] == [("row_rotated", "R2", 90.0), ("row_rotated_180", "R4", 180.0)]


def test_360_is_0_and_a_split_row_is_mixed(tmp_path: Path) -> None:
    assert rows(board(tmp_path / "a", part("R1", 200, 50, 0), part("R2", 202, 50, 360), part("R3", 204, 50, -360))) == []
    pcb = board(tmp_path / "b", *[part(f"R{i}", 200 + 2 * i, 50, a) for i, a in enumerate((0, 0, 90, 90))])
    assert kinds(rows(pcb)) == ["row_mixed_rotation"]


def test_position_is_the_middle_of_the_pads_not_the_anchor(tmp_path: Path) -> None:
    pin1 = ((0, 0), (5, 0))  # anchor on pad 1: turned by 180 the anchor sits on the other side
    nodes = [part("J1", 200, 50, 90, pads=pin1), part("J2", 203, 50, 90, pads=pin1), part("J3", 206, 45, 270, pads=pin1)]
    assert kinds(rows(board(tmp_path, *nodes))) == ["row_rotated_180"]  # the middles are all at y 47.5


def test_a_part_in_a_row_and_a_column_has_one_rotation_finding(tmp_path: Path) -> None:
    nodes = [part(f"R{i}{k}", 200 + 3 * i, 50 + 3 * k, 90 if i == k == 0 else 0) for i in range(3) for k in range(3)]
    assert kinds(rows(board(tmp_path, *nodes))) == ["row_rotated"]


def test_two_parts_other_footprints_other_side_and_wide_gaps_are_no_row(tmp_path: Path) -> None:
    pcb = board(tmp_path, part("R1", 200, 50), part("R2", 202, 50.1), part("C1", 204, 50.2, lib="C:C0603"),
                part("R3", 204, 50.2, side="B.Cu"), part("R4", 213, 50.3))
    out = report(pcb, "part_rows")
    assert out["checks"]["part_rows"]["status"] == "nothing_checked" and out["status"] == "incomplete"
    assert report(pcb, "part_rows", row_gap_max_mm=11)["findings_count"] == 2  # R4 joins: no common line, uneven


def test_grid_is_checked_only_when_given(tmp_path: Path) -> None:
    pcb = board(tmp_path, *[part(f"R{x}", x, 50) for x in (200, 202.3, 204.6)])
    assert rows(pcb) == []
    [f] = rows(pcb, grid_mm=0.5)[:1]
    assert kinds(rows(pcb, grid_mm=0.5)) == ["row_off_grid"] * 2
    assert f["part"] == "R202.3" and f["offset_xy_mm"] == [-0.2, 0.0]


def test_the_grid_counts_from_the_boards_grid_origin(tmp_path: Path) -> None:
    pcb = board(tmp_path, *[part(f"R{i}", 200.3 + 2 * i, 50) for i in range(3)])
    assert kinds(rows(pcb, grid_mm=0.5)) == ["row_off_grid"] * 3
    root = write_layer.load(pcb)
    root.find("setup").append(parse_string("(grid_origin 100.3 100)"))
    write_layer.save(root, pcb)
    assert rows(pcb, grid_mm=0.5) == []


def test_a_part_in_a_row_and_a_column_has_one_grid_finding(tmp_path: Path) -> None:
    pcb = board(tmp_path, *[part(f"R{i}{k}", 200.3 + 3 * i, 50 + 3 * k) for i in range(3) for k in range(3)])
    assert kinds(rows(pcb, grid_mm=0.5)) == ["row_off_grid"] * 9


def test_parts_without_a_library_id_are_named_never_tidy(tmp_path: Path) -> None:
    root = write_layer.load(board(tmp_path))
    for i in range(3):
        root.append(parse_string(part(f"R{i}", 200 + 2 * i, 50 + i / 10, lib="")))
    out = bt.part_rows(root, 0.5, 10.0, 0.05, None)
    assert out["status"] == "incomplete" and "no library id" in out["incomplete_reasons"][0]


def test_parts_without_pads_are_named_never_tidy(tmp_path: Path) -> None:
    out = report(board(tmp_path, *[part(f"X{i}", 200 + 2 * i, 50 + i / 10, lib="Logo:L", pads=()) for i in range(3)]), "part_rows")
    assert out["checks"]["part_rows"]["status"] == "incomplete" and "3 part(s)" in out["not_measured"][0]["reasons"][0]


def test_the_middle_is_that_of_the_pads_size_rectangles_not_of_their_centres(tmp_path: Path) -> None:
    def uneven(ref, x, y, angle):  # copper from -1.4 to 2.5: its middle is 0.55 off the anchor, the pad centres' is 0
        return part(ref, x, y, angle).replace("(at -0.8 0", "(at -1 0").replace("(at 0.8 0", "(at 1 0") \
            .replace(f"(at 1 0 {angle}) (size 0.8 0.9)", f"(at 1 0 {angle}) (size 3 0.9)")

    nodes = [uneven(f"R{i}", 199.45, 50 + 3 * i, 0) for i in range(3)] + [uneven("R3", 200.55, 59, 180)]
    found = rows(board(tmp_path, *nodes), row_line_tol_mm=2)
    assert kinds(found) == ["row_rotated_180"] and "R3 (200.0000, 59.0000)" in found[0]["line"]


def test_the_middle_reads_a_turned_pad_an_offset_and_a_custom_outline(tmp_path: Path) -> None:
    def middle(pad: str) -> tuple:
        root = write_layer.load(board(tmp_path / str(len(list(tmp_path.iterdir())))))
        root.append(parse_string(f'(footprint "A:A" (layer "F.Cu") {_uuid()} (at 200 50) (pad "1" smd rect (at 0 0) (size 1 1) '
                                 f'(layers "F.Cu") {_uuid()}) {pad})'))
        return tuple(round(v, 6) for v in bt._middle(raw_geometry.read_footprints(root)[-1]))

    assert middle(f'(pad "2" smd rect (at 5 0 90) (size 4 1) (layers "F.Cu") {_uuid()})') == (202.5, 50)  # -0.5 to 5.5
    assert middle(f'(pad "2" thru_hole rect (at 5 0) (size 1 1) (drill 0.5 (offset 1 0)) (layers "*.Cu") {_uuid()})') == (203, 50)
    custom = (f'(pad "2" smd custom (at 5 0) (size 1 1) (layers "F.Cu") (primitives (gr_poly (pts (xy 0 0) (xy 3 0) (xy 3 0.2)) '
              f'(width 0) (fill yes))) {_uuid()})')
    assert middle(custom) == (203.75, 50)  # -0.5 to 8


def test_the_middle_turns_with_the_footprint(tmp_path: Path) -> None:
    def local(angle: int) -> tuple:
        # KiCad stores a pad's angle board-absolute, so pad 2 is 30 deg in the footprint's frame at any turn
        root = write_layer.load(board(tmp_path / str(angle)))
        root.append(parse_string(f'(footprint "A:A" (layer "F.Cu") {_uuid()} (at 200 50 {angle}) '
                                 f'(pad "1" smd rect (at 0 0 {angle}) (size 1 1) (layers "F.Cu") {_uuid()}) '
                                 f'(pad "2" thru_hole rect (at 5 1 {angle + 30}) (size 6 1) (drill 0.5 (offset 1 0.7)) (layers "*.Cu") {_uuid()}))'))
        x, y = bt._middle(raw_geometry.read_footprints(root)[-1])
        back = raw_geometry.place((0, 0), -angle, (x - 200, y - 50))
        return round(back[0], 6), round(back[1], 6)

    # pad 2: centre (5, 1) plus the offset turned by 30 deg (y down): (6.216025, 1.106218); half box 2.848076, 1.933013
    assert local(0) == local(90) == local(135) == (4.282051, 1.106218)


def test_the_box_takes_holes_and_pads_without_copper_too(tmp_path: Path) -> None:
    peg = f'(pad "" np_thru_hole circle (at 4.5 0) (size 1 1) (drill 1) (layers "*.Cu" "*.Mask") {_uuid()})'
    root = write_layer.load(board(tmp_path))
    root.append(parse_string(part("J1", 200, 50)[:-1] + peg + ")"))
    assert bt._middle(raw_geometry.read_footprints(root)[-1]) == pytest.approx((201.9, 50))  # -1.2 to 5


def test_the_more_visible_turn_is_kept_for_a_part_in_a_row_and_a_column(tmp_path: Path) -> None:
    # R00 is at 180 in a row at 0 and in a column at 90: the quarter turn is what the eye sees
    angles = {(0, 0): 180, (0, 1): 90, (0, 2): 90, (0, 3): 90}
    pcb = board(tmp_path, *[part(f"R{i}{k}", 200 + 3 * i, 50 + 3 * k, angles.get((i, k), 0)) for i in range(4) for k in range(4)])
    assert [(f["kind"], f["delta_deg"]) for f in rows(pcb) if f.get("part") == "R00"] == [("row_rotated", 90.0)]


def test_every_reason_is_listed_with_detail(tmp_path: Path) -> None:
    pcb = board(tmp_path, *[part(f"X{g}{i}", 200 + 2 * i, 50 + g, lib=f"Logo:L{g}", pads=()) for g in range(8) for i in range(3)])
    [short], [full] = report(pcb, "part_rows")["not_measured"], report(pcb, "part_rows", detail=True)["not_measured"]
    assert short["reason_count"] == full["reason_count"] == 8 and len(short["reasons"]) == 5 and len(full["reasons"]) == 8


def test_the_note_and_the_other_checks_reasons_with_detail(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(track_jogs, "find_track_jogs", lambda *_a, **_k: _fake("incomplete", False, tuple("abcdefgh")))
    pcb = board(tmp_path)
    short, full = report(pcb, "jogs"), report(pcb, "jogs", detail=True)
    assert full["not_measured"][0] == {"check": "jogs", "reason_count": 8, "reasons": list("abcde")}
    assert str(bt.SIZE_CAP_BYTES) in short["note"] and str(bt.SIZE_CAP_BYTES) not in full["note"]
    assert "every finding and reason of mini_diagonals, part_rows and part_pairs" in full["note"]


def test_the_answer_says_whether_the_grid_was_checked(tmp_path: Path) -> None:
    pcb = board(tmp_path, *[part(f"R{i}", 200 + 2 * i, 50) for i in range(3)])
    assert report(pcb, "part_rows")["checks"]["part_rows"]["grid_checked"] is False
    assert report(pcb, "part_rows", grid_mm=1)["checks"]["part_rows"]["grid_checked"] is True


# --- mini diagonals ---


def minis(pcb: Path, **kw) -> list[dict]:
    return report(pcb, "mini_diagonals", detail=True, **kw)["checks"]["mini_diagonals"]["findings"]


def test_short_diagonals_are_listed_long_ones_and_straight_ones_are_not(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(200, 50, 200.1, 50.1), seg(200, 60, 200.2, 60.2), seg(200, 70, 200.1, 70), seg(200, 80, 200, 80.1))
    [f] = minis(pcb)
    assert f["from"] == [200.0, 50.0] and f["length_mm"] == 0.1414 and f["angle_deg"] == 45.0
    assert len(minis(pcb, mini_diagonal_max_mm=0.3)) == 2


def test_a_diagonal_inside_one_pad_of_its_net_is_not_listed(tmp_path: Path) -> None:
    pad = (f'(footprint "T:T" (layer "F.Cu") {_uuid()} (at 200 50) (property "Reference" "T1" (at 0 0 0) (layer "F.SilkS") {_uuid()}) '
           f'(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net NET) {_uuid()}))')
    out = report(board(tmp_path / "own", pad.replace("NET", '1 "VCC"'), seg(200, 50, 200.1, 50.1)), "mini_diagonals")
    assert out["findings_count"] == 0 and out["checks"]["mini_diagonals"]["inside_pad_not_listed"] == 1
    assert len(minis(board(tmp_path / "other", pad.replace("NET", '3 "GND"'), seg(200, 50, 200.1, 50.1)))) == 1
    assert len(minis(board(tmp_path / "half", pad.replace("NET", '1 "VCC"'), seg(200.45, 50, 200.55, 50.1)))) == 1


@pytest.mark.parametrize(("node", "why"), [
    (f'(arc (start 200 50) (mid 201 51) (end 202 50) (width 0.25) (layer "F.Cu") (net 1) {_uuid()})', "arc"),
    (f'(segment (start 200 50) (width 0.25) (layer "F.Cu") (net 1) {_uuid()})', "could not be read"),
])
def test_an_arc_or_an_unreadable_segment_is_incomplete(tmp_path: Path, node: str, why: str) -> None:
    out = report(board(tmp_path, seg(200, 60, 210, 60), node), "mini_diagonals")
    assert out["checks"]["mini_diagonals"]["status"] == "incomplete" and why in out["not_measured"][0]["reasons"][0]


def test_a_segment_on_a_layer_the_board_lacks_is_incomplete(tmp_path: Path) -> None:
    root = write_layer.load(board(tmp_path, seg(200, 60, 210, 60)))
    root.append(parse_string(seg(200, 50, 200.1, 50.1).replace("F.Cu", "In9.Cu")))  # in memory: KiCad cannot load such a file
    out = bt.mini_diagonals(root, 0.2)
    assert out["status"] == "incomplete" and out["incomplete_reasons"] == ["1 segment(s) could not be read"]


# --- KiCad's dangling copper ---


def test_a_free_track_end_is_found_by_kicad(tmp_path: Path) -> None:
    out = report(board(tmp_path, seg(120, 60, 125, 60)), "free_ends")
    assert out["checks"]["free_ends"]["counts_by_kind"].get("track_dangling", 0) >= 1, out


@pytest.mark.parametrize(("answer", "status", "why"), [
    ({"violations": []}, "none_found", None),
    ({"violations": [], "ignored_checks": [{"key": "track_dangling"}]}, "incomplete", "ignore track_dangling"),
    ({}, "not_measured", "violations"),
    (kicad_cli.KicadCliError("no kicad-cli"), "not_measured", "no kicad-cli"),
])
def test_an_ignored_rule_or_a_failed_drc_is_never_tidy(tmp_path: Path, monkeypatch, answer, status: str, why: str | None) -> None:
    def drc(*_a, **_k):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(kicad_cli, "run_drc", drc)
    out = report(board(tmp_path, seg(200, 50, 210, 50)), "free_ends")
    assert out["checks"]["free_ends"]["status"] == status
    assert (why is None and out["not_measured"] == []) or why in out["not_measured"][0]["reasons"][0]


def test_a_board_without_tracks_is_nothing_checked(tmp_path: Path) -> None:
    pcb = board(tmp_path)
    root = write_layer.load(pcb)
    root.children[:] = [c for c in root.children if c.is_atom or c.name not in ("segment", "arc", "via", "zone")]
    write_layer.save(root, pcb)
    out = report(pcb)
    assert {c: v["status"] for c, v in out["checks"].items()} == dict.fromkeys(bt.CHECKS, "nothing_checked")
    assert out["status"] == "nothing_checked" and out["coverage_complete"] is False


@pytest.mark.parametrize("node", [via(200, 50), f'(arc (start 200 50) (mid 201 51) (end 202 50) (width 0.25) (layer "F.Cu") (net 1) {_uuid()})'])
def test_a_lone_via_or_arc_is_copper_for_the_drc(tmp_path: Path, monkeypatch, node: str) -> None:
    monkeypatch.setattr(kicad_cli, "run_drc", lambda *_a, **_k: pytest.fail("no copper: KiCad has nothing to judge"))
    root = write_layer.load(board(tmp_path))
    root.children[:] = [c for c in root.children if c.is_atom or c.name not in ("segment", "arc", "via", "zone")]
    assert bt.free_ends(tmp_path, root)["status"] == "nothing_checked"
    _no_drc(monkeypatch)
    root.append(parse_string(node))
    assert bt.free_ends(tmp_path, root)["status"] == "none_found"


def test_both_dangling_kinds_count_and_zones_are_refilled(tmp_path: Path, monkeypatch) -> None:
    asked = []
    item = {"description": "it", "pos": {"x": 1, "y": 2}}
    violations = [{"type": t, "items": [item]} for t in ("track_dangling", "via_dangling", "clearance")]
    monkeypatch.setattr(kicad_cli, "run_drc", lambda _p, *, refill_zones: asked.append(refill_zones) or {"violations": violations})
    root = write_layer.load(board(tmp_path, seg(200, 50, 210, 50)))
    root.children[:] = [c for c in root.children if c.is_atom or c.name != "zone"]
    assert kinds(bt.free_ends(tmp_path, root)["findings"]) == ["track_dangling", "via_dangling"]
    root.append(parse_string('(zone (net 1) (layer "F.Cu"))'))
    bt.free_ends(tmp_path, root)
    assert asked == [False, True]


# --- the summary ---


def _no_drc(monkeypatch) -> None:
    monkeypatch.setattr(kicad_cli, "run_drc", lambda *_a, **_k: {"violations": []})


def test_every_wanted_finding_shows_up_in_one_call(tmp_path: Path, monkeypatch) -> None:
    _no_drc(monkeypatch)
    def wide(*xy, width=0.25, net=1):
        return seg(*xy, net=net).replace("(width 0.25)", f"(width {width})")

    pcb = board(tmp_path, seg(200, 20, 220, 20), seg(200, 20.5, 220, 20.5, net=2), seg(200, 21.2, 220, 21.2, net=3),  # uneven bundle
                seg(200, 30, 210, 30), seg(205, 30, 205, 33),  # T-end
                seg(200, 40, 205, 40), seg(205, 40, 205.1, 40.1), seg(205.1, 40.1, 210, 40.1),  # jog and mini diagonal
                wide(200, 45, 205, 45), wide(205, 45, 210, 45, width=0.5),
                *[part(f"R{i}", 200 + 2 * i, 60 + (i == 1) * 0.2) for i in range(4)])
    out = report(pcb)
    by = {k: v["counts_by_kind"] for k, v in out["checks"].items()}
    assert out["status"] == "findings" and list(by) == list(bt.CHECKS) and out["checks_left_out"] == []
    assert by["bundle_spacing"] == {"uneven_pitch": 1} and by["stubs"]["t_end"] == 1 and by["jogs"]["jog"] == 1
    assert by["mini_diagonals"] == {"mini_diagonal": 1} and by["width_changes"] == {"width_change": 1} and by["part_rows"] == {"row_off_line": 1}
    assert out["findings_count"] == sum(v["count"] for v in out["checks"].values())
    # pcb_run_drc is one check: a reader sent there is told what counts (issue 583)
    assert out["checks"]["free_ends"]["full_list"] == "pcb_run_drc (one check; only a verify_board PASS counts)"


def test_an_even_bundle_is_no_finding(tmp_path: Path) -> None:
    out = report(board(tmp_path, *[seg(200, 20 + n / 2, 220, 20 + n / 2, net=n) for n in (1, 2, 3)]), "bundle_spacing")
    row = out["checks"]["bundle_spacing"]
    assert (row["status"], row["count"], row["counts_by_kind"], row["first"]) == ("none_found", 0, {}, [])
    assert row["full_list"] == "report_track_bundles (detail=true)"  # issue 538: the default answer is a summary


def test_a_long_reason_is_cut(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(track_jogs, "find_track_jogs", lambda *_a, **_k: _fake("incomplete", False, ("r" * 900,)))
    [reason] = report(board(tmp_path), "jogs")["not_measured"][0]["reasons"]
    assert len(reason) == bt.TEXT_MAX and reason.endswith("...")


def _many(check: str) -> list[str]:
    n = range(60)
    return {
        "stubs": lambda: [s for i in n for s in (seg(200, 20 + 2 * i, 210, 20 + 2 * i), seg(205, 20 + 2 * i, 205, 21 + 2 * i))],
        "jogs": lambda: [seg(200, 20 + 2 * i, 203, 21 + 2 * i) for i in n],
        "detours": lambda: [x for i in n for x in _detour(i)],
        "width_changes": lambda: [s for i in n for s in (seg(200, 20 + i, 205, 20 + i),
                                                         seg(205, 20 + i, 210, 20 + i).replace("(width 0.25)", "(width 0.4)"))],
        "via_lines": lambda: [v for i in n for v in (via(200 + 5 * (i % 10), 20 + 5 * (i // 10)), via(200.05 + 5 * (i % 10), 21.5 + 5 * (i // 10)))],
    }[check]()


def _detour(i: int) -> list[str]:
    y = 20 + 12 * i
    pads = part(f"D{i}", 200, y, lib=f"D:{i}").replace('(layers "F.Cu")', '(layers "F.Cu") (net 2 "LED_ANODE")')
    return [pads, seg(199.2, y, 199.2, y + 8, net=2), seg(199.2, y + 8, 200.8, y + 8, net=2), seg(200.8, y + 8, 200.8, y, net=2)]


@pytest.mark.parametrize("check", ["stubs", "jogs", "detours", "width_changes", "via_lines"])
def test_the_count_covers_more_than_a_finder_lists_by_default(tmp_path: Path, check: str) -> None:
    row = report(board(tmp_path, *_many(check)), check)["checks"][check]
    assert row["count"] >= 60 and sum(row["counts_by_kind"].values()) == row["count"] and len(row["first"]) == 5


def test_the_most_uneven_bundle_comes_first(tmp_path: Path) -> None:
    def three(y: float, gap: float) -> list[str]:
        return [seg(200, y + d, 220, y + d, net=n) for n, d in ((1, 0), (2, 0.4), (3, 0.8 + gap))]

    first = report(board(tmp_path, *three(20, 0.1), *three(40, 0.3)), "bundle_spacing")["checks"]["bundle_spacing"]["first"]
    assert len(first) == 2 and "0.7000 mm" in first[0] and "0.5000 mm" in first[1]


def _fake(status: str, whole: bool = True, reasons: tuple = (), findings: tuple = ()) -> dict:
    return {"status": status, "findings": list(findings), "incomplete_reasons": list(reasons), "summary": {"coverage_complete": whole}}


@pytest.mark.parametrize(("answer", "status"), [
    (_fake("none_found"), "none_found"),
    (_fake("nothing_checked", False), "nothing_checked"),
    (_fake("incomplete", False, ("an arc",)), "incomplete"),
    (_fake("none_found", False), "incomplete"),
    (_fake("none_found", True, ("an arc",)), "incomplete"),
    (_fake("clean"), "not_measured"),
    ({"status": "error", "reason": "broken"}, "not_measured"),
    ({"status": "none_found"}, "not_measured"),
])
def test_only_a_whole_reading_is_none_found(tmp_path: Path, monkeypatch, answer: dict, status: str) -> None:
    monkeypatch.setattr(track_jogs, "find_track_jogs", lambda *_a, **_k: answer)
    out = report(board(tmp_path), "jogs")
    assert out["checks"]["jogs"]["status"] == status
    named = [n["check"] for n in out["not_measured"]]
    assert named == ([] if status in ("none_found", "nothing_checked") else ["jogs"])
    assert out["status"] == "incomplete" and out["coverage_complete"] is False  # the other checks were left out


def test_top_status_over_all_checks(tmp_path: Path, monkeypatch) -> None:
    pcb = board(tmp_path)
    answers = dict.fromkeys(bt.CHECKS, {"status": "none_found", "items": [], "reasons": []})
    monkeypatch.setattr(bt, "_digest", lambda check, _out: answers[check])
    _no_drc(monkeypatch)
    out = report(pcb)
    assert out["status"] == "none_found" and out["coverage_complete"] is True
    answers["jogs"] = {"status": "not_measured", "items": [], "reasons": ["x"]}
    out = report(pcb)
    assert out["status"] == "incomplete" and out["coverage_complete"] is False
    answers["stubs"] = {"status": "findings", "items": [{"kind": "k", "line": "l"}], "reasons": []}
    out = report(pcb)
    assert out["status"] == "findings" and out["coverage_complete"] is False
    answers.update(dict.fromkeys(bt.CHECKS, {"status": "nothing_checked", "items": [], "reasons": []}))
    out = report(pcb)
    assert out["status"] == "nothing_checked" and out["coverage_complete"] is False


def test_the_worst_detour_comes_first(tmp_path: Path, monkeypatch) -> None:
    from boardproof import track_detours

    found = [{"excess_mm": e, "line": f"net{e}"} for e in (3.0, 9.0, 5.0)]
    monkeypatch.setattr(track_detours, "find_track_detours",
                        lambda *_a, **_k: {**_fake("findings"), "detours": found})
    assert report(board(tmp_path), "detours")["checks"]["detours"]["first"] == ["net9.0", "net5.0", "net3.0"]


def test_the_answer_stays_under_the_cap_and_counts_everything(tmp_path: Path, monkeypatch) -> None:
    pcb = board(tmp_path)
    _no_drc(monkeypatch)
    items = [{"kind": f"kind{i % 6}", "line": f"{i} " + "ä" * 5000} for i in range(400)]
    monkeypatch.setattr(bt, "_digest", lambda _c, _o: {"status": "findings", "items": items, "reasons": ["ä" * 5000] * 90})
    out = report(pcb)
    assert len(json.dumps(out, indent=2).encode()) <= bt.SIZE_CAP_BYTES
    assert out["findings_count"] == 400 * len(bt.CHECKS) and all(c["count"] == 400 for c in out["checks"].values())
    assert [n["reason_count"] for n in out["not_measured"]] == [90] * len(bt.CHECKS)
    assert all(n["reasons"] for n in out["not_measured"])  # never a gap without a reason


def test_first_holds_five_and_detail_lists_all(tmp_path: Path) -> None:
    pcb = board(tmp_path, *[seg(200, 20 + i, 200.1, 20.1 + i) for i in range(8)])
    short = report(pcb, "mini_diagonals")["checks"]["mini_diagonals"]
    assert short["count"] == 8 and len(short["first"]) == 5 and "findings" not in short
    assert len(minis(pcb)) == 8


def test_a_board_changed_during_the_run_is_an_error(tmp_path: Path, monkeypatch) -> None:
    pcb = board(tmp_path)

    def touch(*_a, **_k):
        root = write_layer.load(pcb)
        root.append(parse_string(seg(200, 50, 210, 50)))
        write_layer.save(root, pcb)
        return _fake("none_found")

    monkeypatch.setattr(track_jogs, "find_track_jogs", touch)
    out = report(pcb, "jogs")
    assert out["status"] == "error" and "changed" in out["reason"]


def test_the_board_is_not_changed(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(200, 50, 200.1, 50.1))
    before = {p.name: p.read_bytes() for p in pcb.parent.iterdir()}
    assert report(pcb)["status"] == "findings"
    assert {p.name: p.read_bytes() for p in pcb.parent.iterdir()} == before


@pytest.mark.parametrize("kw", [
    {"checks": []}, {"checks": ["nope"]}, {"checks": "jogs"}, {"mini_diagonal_max_mm": 0}, {"mini_diagonal_max_mm": True},
    {"row_line_tol_mm": float("nan")}, {"row_line_tol_mm": 0.001}, {"row_gap_max_mm": -1}, {"row_pitch_tol_mm": 0}, {"row_pitch_tol_mm": 5.1}, {"grid_mm": 0}, {"grid_mm": float("inf")},
])
def test_bad_parameters_are_refused(tmp_path: Path, kw: dict) -> None:
    assert bt.report_board_tidiness(board(tmp_path), **kw)["status"] == "error"


def test_a_missing_or_unreadable_board_is_an_error(tmp_path: Path, monkeypatch) -> None:
    assert bt.report_board_tidiness(tmp_path / "no.kicad_pcb")["status"] == "error"
    pcb = board(tmp_path)

    def refuse(_path):
        raise write_layer.WriteLayerError("parse_failed", "not a board")

    monkeypatch.setattr(write_layer, "load", refuse)
    out = bt.report_board_tidiness(pcb)
    assert out["status"] == "error" and "not a board" in out["reason"]


def test_the_checks_share_one_read_of_the_board_and_do_not_change_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # issue 877: the tree is handed on as an argument; a check that changed it would change the next one's answer
    pcb = board(tmp_path, seg(140, 80, 150, 80), seg(140, 80.5, 150, 80.5, net=2), via(150, 80), via(150.05, 81.5))
    reads = []
    real = write_layer.load
    monkeypatch.setattr(write_layer, "load", lambda p: reads.append(real(p)) or reads[-1])
    checks = [c for c in bt.CHECKS if c != "free_ends"]  # free_ends is KiCad's own DRC
    together = bt.report_board_tidiness(pcb, checks=checks, detail=True)
    assert len(reads) == 1
    assert reads[0].to_string() == real(pcb).to_string()
    reads.clear()
    assert bt.report_board_tidiness(pcb, overview=True)["status"] != "error" and len(reads) == 1
    monkeypatch.undo()
    for check in checks:
        assert bt.report_board_tidiness(pcb, checks=[check], detail=True)["checks"][check] == together["checks"][check]
