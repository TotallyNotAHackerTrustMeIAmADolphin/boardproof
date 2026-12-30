"""The check part_pairs of report_board_tidiness (src/boardproof/board_tidiness.py; GitHub issue 540).

Boards: the ``simple_led`` fixture (outline x 136 to 161, y 77.5 to 97.5) plus footprints added through the write layer.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer
from tests.test_alignment_offsets import _uuid, board

from boardproof import board_tidiness as bt
from boardproof.toolsets import verification


def conn(ref, x, y, angle=0, value="FUSE", lib="F:Holder", side="F.Cu", pads=((-1, 0), (1, 0))) -> str:
    """A footprint with a value; a pad's stored angle is board-absolute, so it carries the footprint's."""
    body = " ".join(f'(pad "{i}" smd rect (at {px} {py} {angle}) (size 0.8 0.9) (layers "{side}") {_uuid()})'
                    for i, (px, py) in enumerate(pads, 1))
    prop = "" if value is None else f'(property "Value" "{value}" (at 0 0 0) (layer "F.Fab") {_uuid()})'
    return (f'(footprint "{lib}" (layer "{side}") {_uuid()} (at {x} {y} {angle}) '
            f'(property "Reference" "{ref}" (at 0 0 0) (layer "F.SilkS") {_uuid()}) {prop} {body})')


def report(tmp_path: Path, *parts: str, **kw) -> dict:
    kw.setdefault("detail", True)
    return bt.report_board_tidiness(board(tmp_path, *parts), ["part_pairs"], **kw)


def pairs(tmp_path: Path, *parts: str, **kw) -> list[dict]:
    return report(tmp_path, *parts, **kw)["checks"]["part_pairs"]["findings"]


def short(found: list[dict]) -> list[tuple]:
    return [(f["kind"], f["parts"], f["offset_mm"]) for f in found]


# --- the band ---


def test_a_pair_a_few_mm_off_is_named_with_its_offset_and_the_nearest_alignment(tmp_path: Path) -> None:
    [f] = pairs(tmp_path, conn("F1", 200, 50), conn("F2", 230, 51.5))
    assert (f["kind"], f["parts"], f["offset_mm"], f["axis"], f["distance_mm"]) == ("pair_off_line", ["F1", "F2"], 1.5, "y", 30.0)
    assert f["nearest_alignment_mm"] == [50.0, 51.5] and f["group_size"] == 2
    assert f["line"] == ("pair_off_line\tF1 (200.0000, 50.0000) / F2 (230.0000, 51.5000)\t1.5000 mm off in y, 30.0000 mm apart in x; "
                         "in line at y 50.0000 or 51.5000\tFUSE\tF:Holder\tfront")


def test_a_pair_one_above_the_other_is_off_in_x(tmp_path: Path) -> None:
    [f] = pairs(tmp_path, conn("F1", 200, 50), conn("F2", 198, 80))
    assert (f["axis"], f["offset_mm"], f["nearest_alignment_mm"]) == ("x", -2.0, [200.0, 198.0])


@pytest.mark.parametrize(("off", "listed"), [(0, False), (0.001, False), (0.002, True), (3.0, True), (3.01, False)])
def test_exact_almost_and_unrelated(tmp_path: Path, off: float, listed: bool) -> None:
    out = report(tmp_path, conn("F1", 200, 50), conn("F2", 230, 50 + off))
    assert bool(out["checks"]["part_pairs"]["count"]) is listed
    assert out["checks"]["part_pairs"]["status"] == ("findings" if listed else "none_found")


def test_the_band_is_a_parameter(tmp_path: Path) -> None:
    parts = conn("F1", 200, 50), conn("F2", 230, 54)
    assert pairs(tmp_path / "a", *parts) == [] and len(pairs(tmp_path / "b", *parts, pair_tol_mm=4)) == 1


@pytest.mark.parametrize(("apart", "listed"), [(8, True), (7.9, False)])
def test_two_neighbours_placed_diagonally_are_no_pair(tmp_path: Path, apart: float, listed: bool) -> None:
    assert bool(pairs(tmp_path, conn("F1", 200, 50), conn("F2", 200 + apart, 52))) is listed


# --- what a pair is ---


@pytest.mark.parametrize("other", [{"value": "10A"}, {"lib": "F:Other"}, {"side": "B.Cu"}])
def test_another_value_footprint_or_side_is_no_pair(tmp_path: Path, other: dict) -> None:
    out = report(tmp_path, conn("F1", 200, 50), conn("F2", 230, 51, **other))
    assert out["checks"]["part_pairs"]["status"] == "nothing_checked"


def test_the_value_may_be_a_legacy_fp_text(tmp_path: Path) -> None:
    def old(ref: str, y: float) -> str:
        return conn(ref, 200 + 30 * (ref == "F2"), y).replace('(property "Value"', "(fp_text value")

    assert short(pairs(tmp_path, old("F1", 50), old("F2", 51))) == [("pair_off_line", ["F1", "F2"], 1.0)]


def test_named_patterns_pair_parts_of_other_values_and_footprints(tmp_path: Path) -> None:
    parts = conn("J1", 200, 50, value="IN", lib="C:A"), conn("J2", 230, 51, value="OUT", lib="C:B")
    [f] = pairs(tmp_path, *parts, pair_patterns=["J*"])
    assert (f["parts"], f["value"], f["footprint"]) == (["J1", "J2"], "J*", "C:A, C:B")


def test_a_pattern_wins_over_the_value_and_the_first_pattern_wins(tmp_path: Path) -> None:
    parts = conn("F1", 200, 50), conn("F2", 230, 51), conn("F3", 260, 50)
    out = report(tmp_path, *parts, pair_patterns=["F[12]", "F*"])
    assert short(out["checks"]["part_pairs"]["findings"]) == [("pair_off_line", ["F1", "F2"], 1.0)]
    assert out["not_measured"][0]["reasons"] == ["pair_patterns 'F*': 1 part(s) with pads on the front, 0 on the back, so nothing to compare on the front"]


def test_a_pattern_without_a_part_is_named(tmp_path: Path) -> None:
    out = report(tmp_path, conn("F1", 200, 50), conn("F2", 230, 50), pair_patterns=["X*"])
    assert out["status"] == "incomplete" and "pair_patterns 'X*': 0 part(s)" in out["not_measured"][0]["reasons"][0]


def test_the_position_is_the_middle_of_the_pads_so_a_mirrored_part_counts_right(tmp_path: Path) -> None:
    pads = ((0, 0), (0, 4))  # middle 2 mm below the anchor, 2 mm above it when turned by 180
    assert pairs(tmp_path / "a", conn("J1", 200, 50, pads=pads), conn("J2", 230, 54, 180, pads=pads)) == []
    [f] = pairs(tmp_path / "b", conn("J1", 200, 50, pads=pads), conn("J2", 230, 53, 180, pads=pads))
    assert f["offset_mm"] == -1.0


# --- many equal parts ---


def test_the_third_part_off_an_exact_line_is_one_finding(tmp_path: Path) -> None:
    found = pairs(tmp_path, conn("F1", 200, 50), conn("F2", 220, 50), conn("F3", 240, 52))
    assert short(found) == [("pair_off_line", ["F2", "F3"], 2.0)]


def test_the_middle_part_off_an_exact_line_is_one_finding(tmp_path: Path) -> None:
    found = pairs(tmp_path, conn("F1", 200, 50), conn("F2", 220, 52), conn("F3", 245, 50))
    assert short(found) == [("pair_off_line", ["F1", "F2"], 2.0)]


def test_two_exact_lines_that_almost_meet_are_one_finding_at_the_nearest_parts(tmp_path: Path) -> None:
    found = pairs(tmp_path, *[conn(f"F{i}", 200 + 20 * i, 50 + (i > 2) * 1.0) for i in (1, 2, 3, 4)])
    assert short(found) == [("pair_off_line", ["F2", "F3"], 1.0)]


def test_two_pairs_facing_each_other_are_both_named(tmp_path: Path) -> None:
    found = pairs(tmp_path, conn("J1", 200, 50), conn("J2", 200, 70), conn("J3", 260, 51), conn("J4", 260, 71))
    assert sorted(short(found)) == [("pair_off_line", ["J1", "J3"], 1.0), ("pair_off_line", ["J2", "J4"], 1.0)]


def test_a_row_is_left_to_part_rows(tmp_path: Path) -> None:
    parts = conn("R1", 200, 50), conn("R2", 204, 50.3), conn("R3", 208, 50)
    assert pairs(tmp_path / "a", *parts) == []
    assert short(pairs(tmp_path / "b", *parts, row_gap_max_mm=3)) == [("pair_off_line", ["R1", "R2"], 0.3)]
    assert short(pairs(tmp_path / "c", *parts, row_line_tol_mm=0.2)) == [("pair_off_line", ["R1", "R2"], 0.3)]


def test_near_lines_of_a_large_group_are_counted_and_not_listed(tmp_path: Path) -> None:
    many = [conn(f"C{i}", 200 + 20 * i, 50 + (i == 9) * 2.5, value="100n") for i in range(1, 10)]
    parts = *many, conn("F1", 200, 150), conn("F2", 230, 151), conn("F3", 200, 180, value="X"), conn("F4", 230, 182, value="X")
    found = pairs(tmp_path, *parts)
    assert short(found) == [("pair_off_line", ["F3", "F4"], 2.0), ("pair_off_line", ["F1", "F2"], 1.0)]
    assert [f["kind"] for f in pairs(tmp_path / "b", *parts, pair_group_max=9)] == ["pair_off_line"] * 3
    out = report(tmp_path / "c", *parts, detail=False)
    digest = out["checks"]["part_pairs"]
    assert digest["counts_by_kind"] == {"pair_off_line": 2}
    [gap] = out["not_measured"]
    assert gap["reasons"] == ["1 near line(s) among more than 8 equal parts are not listed (often chance): a larger pair_group_max lists them"]
    # alone, the withheld near line is never "none_found"
    alone = report(tmp_path / "d", *many, detail=False)
    assert alone["checks"]["part_pairs"]["status"] == "incomplete" and alone["status"] == "incomplete"


# --- the board's middle (x 148.5, y 87.5; 25 x 20 mm) ---


def test_a_pair_almost_mirrored_about_the_board_is_named(tmp_path: Path) -> None:
    [f] = pairs(tmp_path, conn("J1", 139, 80), conn("J2", 156, 80))
    assert (f["kind"], f["parts"], f["axis"], f["offset_mm"], f["nearest_alignment_mm"]) == ("pair_off_centre", ["J1", "J2"], "x", -1.0, [148.5])
    assert "middle at x 147.5000, 1.0000 mm from the board's middle x 148.5000" in f["line"]


def test_mirrored_top_and_bottom(tmp_path: Path) -> None:
    [f] = pairs(tmp_path, conn("J1", 140, 79), conn("J2", 140, 97))
    assert (f["kind"], f["axis"], f["offset_mm"]) == ("pair_off_centre", "y", 0.5)


@pytest.mark.parametrize(("xs", "listed"), [
    ((139, 158), False),  # exactly mirrored
    ((139, 158.002), False), ((139, 158.004), True),  # the middle 0.001 and 0.002 mm off
    ((142, 154.5), True), ((142, 154.4), False),  # half the board's 25 mm apart, or less
    ((137, 154), True), ((136, 153.9), False),  # the middle 3.0 mm off, or more
])
def test_the_band_about_the_middle(tmp_path: Path, xs: tuple, listed: bool) -> None:
    assert [f["kind"] for f in pairs(tmp_path, conn("J1", xs[0], 80), conn("J2", xs[1], 80))] == ["pair_off_centre"] * listed


def test_a_pair_off_the_line_and_off_the_middle_has_both(tmp_path: Path) -> None:
    found = pairs(tmp_path, conn("J1", 139, 80), conn("J2", 156, 82))
    assert sorted(short(found)) == [("pair_off_centre", ["J1", "J2"], -1.0), ("pair_off_line", ["J1", "J2"], 2.0)]


def test_a_part_is_mirrored_with_its_best_partner_only(tmp_path: Path) -> None:
    # J1 and J3 mirror exactly; J2 beside J3 makes no second finding with J1
    assert pairs(tmp_path, conn("J1", 139, 80), conn("J2", 156, 80), conn("J3", 158, 80)) == []


def test_a_board_whose_outline_cannot_be_measured_is_incomplete(tmp_path: Path, monkeypatch) -> None:
    from boardproof import raw_geometry

    parts = conn("F1", 200, 50), conn("F2", 230, 50)
    for box, problems, why in ((None, (), "no outline"), ((0, 0, 1, 1), ("collinear arc",), "collinear arc")):
        monkeypatch.setattr(raw_geometry, "read_board_outline", lambda _r, b=box, p=problems: raw_geometry.BoardOutline((), b, p))
        out = report(tmp_path / why[:2], *parts)
        assert out["status"] == "incomplete" and why in out["not_measured"][0]["reasons"][0]
        assert "middle" in out["not_measured"][0]["reasons"][0]


# --- the grid ---


def test_the_grid_only_when_given_and_once_per_part(tmp_path: Path) -> None:
    parts = conn("F1", 200, 50), conn("F2", 230, 50.3), conn("F3", 200, 80)
    assert [f["kind"] for f in pairs(tmp_path / "a", *parts)] == ["pair_off_line"]
    out = report(tmp_path / "b", *parts, grid_mm=0.5)["checks"]["part_pairs"]
    grid = [f for f in out["findings"] if f["kind"] == "pair_off_grid"]
    assert [(f["parts"], f["offset_xy_mm"]) for f in grid] == [(["F2"], [0.0, -0.2])] and out["grid_checked"] is True


def test_the_grid_is_checked_for_an_exact_pair_but_not_for_a_lone_part(tmp_path: Path) -> None:
    parts = conn("F1", 200.2, 50), conn("F2", 230, 50), conn("F3", 270.1, 90)
    assert [f["parts"] for f in pairs(tmp_path, *parts, grid_mm=0.5)] == [["F1"]]


# --- unknown is never tidy ---


@pytest.mark.parametrize(("lame", "why"), [
    ({"value": None}, "2 part(s) without a value"), ({"value": ""}, "2 part(s) without a value"), ({"value": "~"}, "2 part(s) without a value"),
    ({"lib": ""}, "2 part(s) without a library id"), ({"pads": ()}, "2 part(s) without pads"),
])
def test_parts_that_cannot_be_compared_are_named(tmp_path: Path, lame: dict, why: str) -> None:
    out = report(tmp_path, conn("X1", 200, 50, **lame), conn("X2", 230, 51, **lame), conn("F1", 200, 90), conn("F2", 230, 90))
    assert out["status"] == "incomplete" and why in " ".join(out["not_measured"][0]["reasons"])


def test_a_board_without_equal_parts_is_nothing_checked(tmp_path: Path) -> None:
    assert report(tmp_path, conn("F1", 200, 50))["checks"]["part_pairs"]["status"] == "nothing_checked"


# --- parameters, texts, size ---


@pytest.mark.parametrize("kw", [
    {"pair_tol_mm": 0.001}, {"pair_tol_mm": 20.1}, {"pair_tol_mm": True}, {"pair_group_max": 1}, {"pair_group_max": 2.5}, {"pair_group_max": True},
    {"pair_patterns": []}, {"pair_patterns": "J*"}, {"pair_patterns": [""]}, {"pair_patterns": [1]},
])
def test_bad_parameters_are_refused(tmp_path: Path, kw: dict) -> None:
    assert report(tmp_path, **kw)["status"] == "error"


def test_the_answer_states_the_limits(tmp_path: Path) -> None:
    used = report(tmp_path)["parameters"]
    assert (used["pair_tol_mm"], used["pair_group_max"], used["pair_patterns"]) == (3.0, 8, None)
    assert used["fixed"]["pair_offset_max_share"] == 0.25 and used["fixed"]["pair_centre_min_share"] == 0.5
    used = report(tmp_path / "b", pair_tol_mm=2, pair_group_max=4, pair_patterns=["J*"])["parameters"]
    assert (used["pair_tol_mm"], used["pair_group_max"], used["pair_patterns"]) == (2, 4, ["J*"])


def test_long_names_do_not_push_the_offset_out_of_the_line(tmp_path: Path) -> None:
    long = {"value": "V" * 300, "lib": "L:" + "x" * 300}
    line = report(tmp_path, conn("F1", 200, 50, **long), conn("F2", 230, 51, **long), detail=False)["checks"]["part_pairs"]["first"][0]
    assert "1.0000 mm off in y" in line and "in line at y 50.0000 or 51.0000" in line and len(line) == bt.TEXT_MAX


def test_hundreds_of_equal_parts_stay_under_the_cap(tmp_path: Path) -> None:
    parts = [conn(f"C{i}", 200 + 12 * (i % 15), 50 + 12 * (i // 15) + (i % 7) * 0.3) for i in range(150)]
    out = report(tmp_path, *parts, detail=False, pair_group_max=150)
    assert out["findings_count"] > 5 and len(json.dumps(out, indent=2).encode()) <= bt.SIZE_CAP_BYTES
    assert out["checks"]["part_pairs"]["count"] < 2 * len(parts)


def test_the_tool_text_states_the_defaults_and_that_nothing_is_proposed() -> None:
    mcp = MCPServer("t")
    verification.build(mcp)
    text = " ".join(next(t.description for t in mcp._tool_manager.list_tools() if t.name == "report_board_tidiness").split())
    for said in ("part_pairs", "pair_tol_mm, default 3.0", "pair_group_max, default 8", "pair_patterns", "pair_off_line", "pair_off_centre", "pair_off_grid"):
        assert said in text
    assert "Pairs of parts" not in text


def test_the_row_search_runs_once_for_both_checks(tmp_path: Path, monkeypatch) -> None:
    calls = []
    real = bt._rows
    monkeypatch.setattr(bt, "_rows", lambda points, *a: calls.append(points) or real(points, *a))
    pcb = board(tmp_path, conn("R1", 200, 50), conn("R2", 204, 50.3), conn("R3", 208, 50))
    out = bt.report_board_tidiness(pcb, ["part_rows", "part_pairs"], detail=True)["checks"]
    assert out["part_pairs"]["count"] == 0 and out["part_rows"]["counts_by_kind"] == {"row_off_line": 1} and len(calls) == 2  # x and y


def test_two_rows_that_almost_meet_are_named(tmp_path: Path) -> None:
    found = pairs(tmp_path, *[conn(f"R{i}", 196 + 4 * i, 50) for i in (1, 2, 3)], *[conn(f"R{i}", 224 + 4 * i, 51) for i in (4, 5, 6)])
    assert short(found) == [("pair_off_line", ["R3", "R4"], 1.0)]


def test_a_row_is_found_at_the_middle_of_the_pads(tmp_path: Path) -> None:
    pads = ((0, 0), (0, 4))
    parts = conn("R1", 200, 50, pads=pads), conn("R2", 204, 54.3, 180, pads=pads), conn("R3", 208, 50, pads=pads)
    assert pairs(tmp_path, *parts) == []  # one row, R2 0.3 mm off it


def test_a_pair_far_off_a_common_line_is_not_mirrored(tmp_path: Path) -> None:
    assert pairs(tmp_path, conn("J1", 139, 80), conn("J2", 156, 90)) == []


def test_parts_are_named_along_the_line_whatever_their_order_in_the_file(tmp_path: Path) -> None:
    [f] = pairs(tmp_path, conn("F1", 230, 51.5), conn("F2", 200, 50))
    assert (f["parts"], f["offset_mm"], f["distance_mm"]) == (["F2", "F1"], 1.5, 30.0)


def test_a_pattern_compares_parts_of_one_side_only(tmp_path: Path) -> None:
    out = report(tmp_path, conn("X1", 200, 50), conn("X2", 230, 51, side="B.Cu"), pair_patterns=["X*"])
    assert out["findings_count"] == 0
    assert out["not_measured"][0]["reasons"] == ["pair_patterns 'X*': 1 part(s) with pads on the front, 1 on the back, so nothing to compare on the front and the back"]


def test_a_named_group_is_never_many(tmp_path: Path) -> None:
    parts = [conn(f"X{i}", 200 + 20 * i, 50 + (i == 9) * 2.5) for i in range(1, 10)]
    assert [f["kind"] for f in pairs(tmp_path, *parts, pair_patterns=["X*"])] == ["pair_off_line"]


def test_the_grid_counts_from_its_origin_and_a_row_is_left_to_part_rows(tmp_path: Path, monkeypatch) -> None:
    from boardproof import raw_geometry

    origins = raw_geometry.BoardOrigins((0.0, 0.0), (0.2, 0.0))
    monkeypatch.setattr(raw_geometry, "read_origins", lambda _r: origins)
    row = [conn(f"R{i}", 200 + 4 * i, 50, value="1k", lib="R:R") for i in (1, 2, 3)]
    found = pairs(tmp_path, conn("F1", 200.2, 90), conn("F2", 230, 90), *row, grid_mm=0.5)
    assert [(f["parts"], f["offset_xy_mm"]) for f in found] == [(["F2"], [-0.2, 0.0])]


def r1k(ref: str, x: float, y: float) -> str:
    return conn(ref, x, y, value="1k", lib="R:R")


def test_a_part_off_its_row_does_not_hide_a_pair_outside_the_row(tmp_path: Path) -> None:
    found = pairs(tmp_path, r1k("R1", 200, 50), r1k("R2", 204, 50.3), r1k("R3", 208, 50), r1k("R9", 300, 50.3))
    assert short(found) == [("pair_off_line", ["R3", "R9"], 0.3)]


def test_a_row_along_x_and_one_along_y_are_two_rows(tmp_path: Path) -> None:
    found = pairs(tmp_path, *[r1k(f"R{i}", 196 + 4 * i, 50) for i in (1, 2, 3)], *[r1k(f"R{i}", 240, 35 + 4 * i) for i in (4, 5, 6)])
    assert short(found) == [("pair_off_line", ["R3", "R4"], 1.0)]


def test_two_parts_of_one_row_are_still_compared_with_the_boards_middle(tmp_path: Path) -> None:
    found = pairs(tmp_path, r1k("J1", 139, 80), r1k("J2", 147, 80), r1k("J3", 156, 80))
    assert short(found) == [("pair_off_centre", ["J1", "J3"], -1.0)]


def test_the_partner_better_in_line_is_the_mirrored_one(tmp_path: Path) -> None:
    found = pairs(tmp_path, conn("J1", 139, 80), conn("J2", 156, 82), conn("J3", 156, 80.5))
    assert [f["parts"] for f in found if f["kind"] == "pair_off_centre"] == [["J1", "J3"]]


def test_the_texts_say_what_is_left_to_part_rows_and_where_the_grid_is_checked() -> None:
    mcp = MCPServer("t")
    verification.build(mcp)
    text = " ".join(next(t.description for t in mcp._tool_manager.list_tools() if t.name == "report_board_tidiness").split())
    limits = " ".join(bt.LIMITS)
    for said in (text, limits):
        assert "pair_off_line and pair_off_grid leave two parts in one row to part_rows, pair_off_centre does not" in said
    assert "only for parts in a row." not in limits


def test_a_part_without_pads_is_not_counted_as_absent(tmp_path: Path) -> None:
    reasons = report(tmp_path, conn("X1", 200, 50), conn("X2", 230, 51, pads=()), pair_patterns=["X*"])["not_measured"][0]["reasons"]
    assert any(r.startswith("pair_patterns 'X*': 1 part(s) with pads on the front, 0 on the back") for r in reasons)


def test_the_grid_limit_names_the_parts_of_a_pattern_too(tmp_path: Path) -> None:
    out = report(tmp_path, conn("J1", 200.2, 50, value="A", lib="L:A"), conn("J2", 230, 50, value="B", lib="L:B"), pair_patterns=["J*"], grid_mm=0.5)
    assert [(f["kind"], f["parts"]) for f in out["checks"]["part_pairs"]["findings"]] == [("pair_off_grid", ["J1"])]
    [said] = [text for text in out["limits"] if "grid_checked" in text]
    assert "another part of their pair group (equal parts, or one of pair_patterns)" in said and "an equal one" not in said


def test_a_mirrored_near_pair_of_a_large_group_is_counted_and_not_listed(tmp_path: Path) -> None:
    parts = conn("J1", 139, 80), conn("J2", 156, 80), conn("J3", 130, 95)
    out = report(tmp_path, *parts, pair_group_max=2)
    assert [f["kind"] for f in out["checks"]["part_pairs"]["findings"]] == []
    assert "1 near line(s) among more than 2 equal parts are not listed" in out["not_measured"][0]["reasons"][0]
