"""The check part_pairs of report_board_tidiness (src/boardproof/board_tidiness.py; GitHub issue 540).

Boards: the ``simple_led`` fixture (outline x 136 to 161, y 77.5 to 97.5) plus footprints added through the write layer.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.test_alignment_offsets import _uuid, board

from boardproof import board_tidiness as bt
from mcp.server.mcpserver import MCPServer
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


def test_a_pair_a_few_mm_off_is_named_with_its_offset_and_the_nearest_alignment(tmp_path: Path) -> None:
    [f] = pairs(tmp_path, conn("F1", 200, 50), conn("F2", 230, 51.5))
    assert (f["kind"], f["parts"], f["offset_mm"], f["axis"], f["distance_mm"]) == ("pair_off_line", ["F1", "F2"], 1.5, "y", 30.0)
    assert f["nearest_alignment_mm"] == [50.0, 51.5] and f["group_size"] == 2
    assert f["line"] == ("pair_off_line\tF1 (200.0000, 50.0000) / F2 (230.0000, 51.5000)\t1.5000 mm off in y, 30.0000 mm apart in x; "
                         "in line at y 50.0000 or 51.5000\tFUSE\tF:Holder\tfront")


def test_a_pair_one_above_the_other_is_off_in_x(tmp_path: Path) -> None:
    [f] = pairs(tmp_path, conn("F1", 200, 50), conn("F2", 198, 80))
    assert (f["axis"], f["offset_mm"], f["nearest_alignment_mm"]) == ("x", -2.0, [200.0, 198.0])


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


# --- the board's middle (x 148.5, y 87.5; 25 x 20 mm) ---


def test_a_pair_almost_mirrored_about_the_board_is_named(tmp_path: Path) -> None:
    [f] = pairs(tmp_path, conn("J1", 139, 80), conn("J2", 156, 80))
    assert (f["kind"], f["parts"], f["axis"], f["offset_mm"], f["nearest_alignment_mm"]) == ("pair_off_centre", ["J1", "J2"], "x", -1.0, [148.5])
    assert "middle at x 147.5000, 1.0000 mm from the board's middle x 148.5000" in f["line"]


def test_mirrored_top_and_bottom(tmp_path: Path) -> None:
    [f] = pairs(tmp_path, conn("J1", 140, 79), conn("J2", 140, 97))
    assert (f["kind"], f["axis"], f["offset_mm"]) == ("pair_off_centre", "y", 0.5)


def test_a_board_whose_outline_cannot_be_measured_is_incomplete(tmp_path: Path, monkeypatch) -> None:
    from boardproof import raw_geometry

    parts = conn("F1", 200, 50), conn("F2", 230, 50)
    for box, problems, why in ((None, (), "no outline"), ((0, 0, 1, 1), ("collinear arc",), "collinear arc")):
        monkeypatch.setattr(raw_geometry, "read_board_outline", lambda _r, b=box, p=problems: raw_geometry.BoardOutline((), b, p))
        out = report(tmp_path / why[:2], *parts)
        assert out["status"] == "incomplete" and why in out["not_measured"][0]["reasons"][0]
        assert "middle" in out["not_measured"][0]["reasons"][0]


# --- parameters, texts, size ---


@pytest.mark.parametrize("kw", [
    {"pair_patterns": [1]},
])
def test_bad_parameters_are_refused(tmp_path: Path, kw: dict) -> None:
    assert report(tmp_path, **kw)["status"] == "error"


def test_the_tool_text_states_the_defaults_and_that_nothing_is_proposed() -> None:
    mcp = MCPServer("t")
    verification.build(mcp)
    text = " ".join(next(t.description for t in mcp._tool_manager.list_tools() if t.name == "report_board_tidiness").split())
    for said in ("part_pairs", "pair_tol_mm, default 3.0", "pair_group_max, default 8", "pair_patterns", "pair_off_line", "pair_off_centre", "pair_off_grid"):
        assert said in text
    assert "Pairs of parts" not in text


def test_two_rows_that_almost_meet_are_named(tmp_path: Path) -> None:
    found = pairs(tmp_path, *[conn(f"R{i}", 196 + 4 * i, 50) for i in (1, 2, 3)], *[conn(f"R{i}", 224 + 4 * i, 51) for i in (4, 5, 6)])
    assert short(found) == [("pair_off_line", ["R3", "R4"], 1.0)]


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
