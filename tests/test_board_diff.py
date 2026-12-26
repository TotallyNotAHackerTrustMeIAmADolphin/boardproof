"""Tests for board_diff.compare_board_revisions (issue 739)."""

from __future__ import annotations

from pathlib import Path

from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import board_diff
from boardproof.toolsets import verification as verification_toolset

SIMPLE_LED = Path(__file__).parent / "fixtures" / "simple_led.kicad_pcb"


def _root(body: str, *, version: str = "20260206", nets: str = ""):
    return parse_string(f"(kicad_pcb (version {version}) {nets} {body})")


def _seg(uuid: str, net: str, start: tuple[float, float], end: tuple[float, float], width: float = 0.2, layer: str = "F.Cu") -> str:
    return (
        f'(segment (start {start[0]} {start[1]}) (end {end[0]} {end[1]})'
        f' (width {width}) (layer "{layer}") (net "{net}") (uuid "{uuid}"))'
    )


def _arc(
    uuid: str,
    net: str,
    start: tuple[float, float],
    mid: tuple[float, float],
    end: tuple[float, float],
    width: float = 0.2,
    layer: str = "F.Cu",
) -> str:
    return (
        f'(arc (start {start[0]} {start[1]}) (mid {mid[0]} {mid[1]}) (end {end[0]} {end[1]})'
        f' (width {width}) (layer "{layer}") (net "{net}") (uuid "{uuid}"))'
    )


def _via(
    uuid: str,
    net: str,
    at: tuple[float, float],
    size: float = 0.6,
    drill: float = 0.3,
    layers: tuple[str, str] = ("F.Cu", "B.Cu"),
) -> str:
    return (
        f'(via (at {at[0]} {at[1]}) (size {size}) (drill {drill})'
        f' (layers "{layers[0]}" "{layers[1]}") (net "{net}") (uuid "{uuid}"))'
    )


def _zone(uuid: str, net: str, pts: list[tuple[float, float]], *, layer: str = "B.Cu", fill: str = "") -> str:
    xy = " ".join(f"(xy {x} {y})" for x, y in pts)
    return f'(zone (net "{net}") (layer "{layer}") (uuid "{uuid}") (polygon (pts {xy})) {fill})'


def test_equal_boards_give_none_found() -> None:
    body = " ".join([
        _seg("t1", "GND", (0, 0), (1, 0)),
        _arc("a1", "SIG", (0, 1), (0.5, 1.5), (1, 1)),
        _via("v1", "GND", (1, 0)),
        _zone("z1", "GND", [(0, 0), (2, 0), (2, 2), (0, 2)]),
    ])
    result = board_diff.compare_board_roots(_root(body), _root(body))

    assert result["status"] == "none_found", result
    assert result["changes"] == []
    assert result["summary"]["total_changes"] == 0
    assert result["summary"]["coverage_complete"] is True
    assert result["unmatched"] == []
    assert result["unreadable_items"] == []


def test_acceptance_three_rows_net_changed_via_removed_track_moved_via() -> None:
    before = _root(
        " ".join([
            _via("v-net", "GND", (1, 1)),
            _seg("t-rem", "SIG", (2, 2), (5, 2)),
            _via("v-mov", "VCC", (3, 3)),
            _seg("t-same", "GND", (0, 0), (1, 0)),
        ])
    )
    after = _root(
        " ".join([
            _via("v-net", "VCC", (1, 1)),
            _via("v-mov", "VCC", (4, 3)),
            _seg("t-same", "GND", (0, 0), (1, 0)),
        ])
    )

    result = board_diff.compare_board_roots(before, after)

    assert result["status"] == "findings", result
    assert result["summary"]["total_changes"] == 3
    rows = {(r["kind"], r["uuid"], r["change"]) for r in result["changes"]}
    assert rows == {
        ("via", "v-net", "net_changed"),
        ("track", "t-rem", "removed"),
        ("via", "v-mov", "moved"),
    }
    assert result["summary"]["coverage_complete"] is True


def test_zone_fill_changes_are_ignored_but_outline_and_net_changes_are_reported() -> None:
    pts = [(0, 0), (2, 0), (2, 2), (0, 2)]
    fill_a = '(filled_polygon (layer "B.Cu") (pts (xy 0 0) (xy 1 0) (xy 1 1)))'
    fill_b = '(filled_polygon (layer "B.Cu") (pts (xy 0 0) (xy 2 0) (xy 2 2)))'
    before = _root(_zone("z1", "GND", pts, fill=fill_a))
    after = _root(_zone("z1", "GND", pts, fill=fill_b))

    same = board_diff.compare_board_roots(before, after)
    assert same["status"] == "none_found", same
    assert same["changes"] == []

    after_outline = _root(_zone("z1", "GND", [(0, 0), (3, 0), (3, 2), (0, 2)], fill=fill_b))
    diff_outline = board_diff.compare_board_roots(before, after_outline)
    assert diff_outline["status"] == "findings"
    assert [(r["kind"], r["change"]) for r in diff_outline["changes"]] == [("zone", "outline_changed")]

    after_net = _root(_zone("z1", "VCC", pts, fill=fill_b))
    diff_net = board_diff.compare_board_roots(before, after_net)
    assert diff_net["status"] == "findings"
    assert [(r["kind"], r["change"]) for r in diff_net["changes"]] == [("zone", "net_changed")]


def test_fallback_match_by_position_and_layer_when_router_writes_new_uuids() -> None:
    before = _root(_via("old-uuid", "GND", (1.0, 2.0)))
    after = _root(_via("new-uuid", "VCC", (1.0, 2.0)))

    result = board_diff.compare_board_roots(before, after)

    assert result["status"] == "findings", result
    assert len(result["changes"]) == 1
    assert result["changes"][0]["change"] == "net_changed"
    assert result["changes"][0]["matched_by"] == "position_layer"


def test_shared_uuid_items_are_not_matched_by_guess() -> None:
    before = _root(_via("dup", "GND", (1, 1)) + " " + _via("dup", "VCC", (2, 2)))
    after = _root(_via("dup", "GND", (1, 1)) + " " + _via("dup", "VCC", (3, 3)))

    result = board_diff.compare_board_roots(before, after)

    assert result["status"] == "findings", result
    assert result["summary"]["coverage_complete"] is False
    assert len(result["unmatched"]) == 4
    assert all(u["reason"] == "shared_uuid" for u in result["unmatched"])
    assert result["changes"] == []


def test_unreadable_item_makes_result_incomplete() -> None:
    before = _root(_seg("t1", "GND", (0, 0), (1, 0)))
    # Missing (width ...) on the track
    after = _root(_seg("t1", "GND", (0, 0), (1, 0)) + ' (segment (start 2 2) (end 3 3) (layer "F.Cu") (net "GND") (uuid "bad"))')

    result = board_diff.compare_board_roots(before, after)

    assert result["status"] == "incomplete", result
    assert result["summary"]["coverage_complete"] is False
    assert len(result["unreadable_items"]) == 1
    assert result["unreadable_items"][0]["uuid"] == "bad"


def test_missing_file_returns_error(tmp_path: Path) -> None:
    result = board_diff.compare_board_revisions(str(SIMPLE_LED), str(tmp_path / "missing.kicad_pcb"))
    assert result["status"] == "error"
    assert result["ok"] is False


def test_track_width_layer_arc_and_net_filter() -> None:
    before = _root(
        " ".join([
            _seg("t1", "GND", (0, 0), (1, 0), width=0.2, layer="F.Cu"),
            _seg("t2", "SIG", (0, 2), (1, 2), width=0.2, layer="F.Cu"),
            _arc("a1", "SIG", (0, 4), (0.5, 4.5), (1, 4), width=0.2, layer="F.Cu"),
        ])
    )
    after = _root(
        " ".join([
            _seg("t1", "GND", (0, 0), (1, 0), width=0.4, layer="F.Cu"),
            _seg("t2", "SIG", (0, 2), (1, 2), width=0.2, layer="B.Cu"),
            _arc("a1", "SIG", (0, 4), (0.5, 4.5), (1, 4), width=0.2, layer="F.Cu"),
        ])
    )

    result = board_diff.compare_board_roots(before, after)
    assert result["status"] == "findings"
    changes = {r["uuid"]: r["change"] for r in result["changes"]}
    assert changes == {"t1": "width_changed", "t2": "layer_changed"}

    filtered = board_diff.compare_board_roots(before, after, nets=["GND"])
    assert [r["uuid"] for r in filtered["changes"]] == ["t1"]


def test_tool_registered_in_verification_toolset() -> None:
    mcp = MCPServer("test")
    names = verification_toolset.build(mcp)
    assert "compare_board_revisions" in names
    tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]
    out = tools["compare_board_revisions"](str(SIMPLE_LED), str(SIMPLE_LED))
    assert out["status"] == "none_found"


def test_net_filter_does_not_hide_shared_uuid_incompleteness() -> None:
    via_a = _via("dup", "VCC", (1, 1))
    via_b = _via("dup", "VCC", (2, 2))
    result = board_diff.compare_board_roots(
        _root(f"{via_a} {via_b}"), _root(f"{via_a} {via_b}"), nets=["GND"]
    )
    assert result["status"] != "none_found", result
    assert result["summary"]["coverage_complete"] is False
    assert result["summary"]["unmatched_shared_uuid"] > 0
    assert result["incomplete_reasons"]


def test_multi_polygon_zone_outline_not_flattened() -> None:
    p1 = "(polygon (pts (xy 0 0) (xy 1 0) (xy 1 1)))"
    p2 = "(polygon (pts (xy 2 0) (xy 3 0) (xy 3 1) (xy 2 1)))"
    p3 = "(polygon (pts (xy 0 0) (xy 1 0) (xy 1 1) (xy 2 0)))"
    p4 = "(polygon (pts (xy 3 0) (xy 3 1) (xy 2 1)))"
    before = _root(f'(zone (net "GND") (layer "B.Cu") (uuid "z1") {p1} {p2})')
    after = _root(f'(zone (net "GND") (layer "B.Cu") (uuid "z1") {p3} {p4})')
    result = board_diff.compare_board_roots(before, after)
    assert result["status"] == "findings", result
    assert [(r["kind"], r["change"]) for r in result["changes"]] == [("zone", "outline_changed")]


def test_zone_keepout_change_reported() -> None:
    pts = [(0, 0), (2, 0), (2, 2), (0, 2)]
    before = _root(_zone("z1", "GND", pts))
    after = _root(_zone("z1", "GND", pts, fill="(keepout)"))
    result = board_diff.compare_board_roots(before, after)
    assert result["status"] == "findings", result
    assert [(r["kind"], r["change"]) for r in result["changes"]] == [("zone", "keepout_changed")]


def test_reversed_segment_endpoints_and_via_layers_compare_equal() -> None:
    before = _root(_seg("t1", "GND", (0, 0), (5, 0)) + " " + _via("v1", "GND", (1, 2), layers=("F.Cu", "B.Cu")))
    after = _root(_seg("t1", "GND", (5, 0), (0, 0)) + " " + _via("v1", "GND", (1, 2), layers=("B.Cu", "F.Cu")))
    result = board_diff.compare_board_roots(before, after)
    assert result["status"] == "none_found", result


def test_invalid_pos_tol_mm_returns_error() -> None:
    for bad in (-0.1, True, float("nan"), float("inf")):
        out = board_diff.compare_board_roots(_root(""), _root(""), pos_tol_mm=bad)
        assert out["status"] == "error" and out["ok"] is False


def test_changes_truncated_unless_detail_true() -> None:
    segs = " ".join(_seg(f"t{i}", "GND", (i, 0), (i, 1)) for i in range(60))
    summary = board_diff.compare_board_roots(_root(""), _root(segs), detail=False)
    assert summary["changes_count"] == 60
    assert summary["changes_truncated"] is True
    assert len(summary["changes"]) == 50

    full = board_diff.compare_board_roots(_root(""), _root(segs), detail=True)
    assert full["changes_count"] == 60
    assert full["changes_truncated"] is False
    assert len(full["changes"]) == 60
