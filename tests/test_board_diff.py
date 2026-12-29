"""Tests for board_diff.compare_board_revisions (issue 739)."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import board_diff, write_layer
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
    assert same["status"] == "incomplete", same
    assert [e["what"] for e in same["not_compared"]] == ["zone stored fill"]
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
    body = f"{via_a} {via_b} {_via('g', 'GND', (5, 5))}"
    result = board_diff.compare_board_roots(_root(body), _root(body), nets=["GND"])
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


# --- issue 762: "none_found" is a proof, and nothing is called added or removed that was only unread ---------------

_PTS = [(0, 0), (2, 0), (2, 2), (0, 2)]
# Kinds of node and token the demo boards need not hold.
_EXTRA = " ".join([
    '(segment (start 5 20) (end 15 20) (width 0.3) (locked yes) (layers "F.Cu" "F.Mask") (solder_mask_margin 0.1) (net "A") (uuid "m1"))',
    '(via micro (at 20 10) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (free yes) (tenting (front no) (back none)) (net "A") (uuid "m2"))',
    '(zone (net "A") (layer "F.Cu") (uuid "m3") (hatch edge 0.5) (priority 2) (connect_pads (clearance 0.5)) (min_thickness 0.2)'
    ' (keepout (tracks allowed) (vias allowed)) (fill yes (thermal_gap 0.3)) (polygon (pts (xy 0 0) (xy 2 0) (xy 2 2)))'
    ' (filled_polygon (layer "F.Cu") (island) (pts (xy 0 0) (xy 1 0) (xy 1 1))))',
])


def _paths(node, prefix=()):
    path = (*prefix, node.name)
    yield path, node
    for child in node.children:
        if not child.is_atom:
            yield from _paths(child, path)


def _covering_root(root):
    """The top-level nodes that together hold every path of node names on the board."""
    seen: set[tuple[str, ...]] = set()
    keep = []
    for top in root.children:
        if top.is_atom:
            continue
        new = {path for path, _ in _paths(top)} - seen
        if new or top.name == "net":  # a KiCad 9 board names its nets through the whole table
            seen |= new
            keep.append(top)
    out = parse_string("(kicad_pcb)")
    out.children = keep
    return out


def _sources() -> list:
    demos = Path("/usr/share/kicad/demos")
    boards = [demos / "ecc83" / "ecc83-pp.kicad_pcb", demos / "stickhub" / "StickHub.kicad_pcb"]
    roots = [write_layer.load(p) for p in boards if p.is_file()]
    return [write_layer.load(SIMPLE_LED), _root(_EXTRA), *roots]


def test_one_changed_token_in_any_kind_of_node_is_never_none_found() -> None:
    done: set[tuple[str, ...]] = set()
    silent = []
    for source in _sources():
        root = _covering_root(source)
        before = copy.deepcopy(root)
        for path, node in list(_paths(root)):
            if path in done or len(path) == 1:
                continue
            done.add(path)
            kept = list(node.children)
            atom = next((i for i, c in enumerate(node.children) if c.is_atom), None)
            if atom is None:
                node.children.append(parse_string("(a zzz)").children[0])
            else:
                old = str(node.children[atom].value)
                node.children[atom] = parse_string(f"(a {'7.25' if old != '7.25' else '8.5'})").children[0]
            result = board_diff.compare_board_roots(before, root)
            if result["status"] == "none_found":
                silent.append(path)
            node.children = kept
        assert board_diff.compare_board_roots(before, root)["status"] == "none_found", "equal boards give none"
    assert len(done) > 100, len(done)
    assert silent == []


@pytest.mark.parametrize(
    ("old", "new", "token"),
    [
        ("(tracks allowed)", "(tracks not_allowed)", "keepout"),
        ("(priority 2)", "(priority 3)", "priority"),
        ("(clearance 0.5)", "(clearance 0.6)", "connect_pads"),
        ("(via micro ", "(via blind ", "flag"),
        ("(back none)", "(back yes)", "tenting"),
        ("(locked yes) ", "", "locked"),
        ("(solder_mask_margin 0.1)", "(solder_mask_margin 0.2)", "solder_mask_margin"),
    ],
)
def test_a_change_outside_the_named_fields_is_a_row_with_its_token(old: str, new: str, token: str) -> None:
    assert _EXTRA.count(old) == 1
    result = board_diff.compare_board_roots(_root(_EXTRA), _root(_EXTRA.replace(old, new)))
    assert result["status"] == "findings", result
    assert [(r["change"], r["changed_tokens"]) for r in result["changes"]] == [("other_changed", [token])]


def test_a_track_with_a_mask_opening_is_read() -> None:
    result = board_diff.compare_board_roots(_root(_EXTRA), _root(_EXTRA))
    assert result["unreadable_items"] == [] and result["status"] == "none_found", result


@pytest.mark.parametrize(
    ("before", "after", "what"),
    [
        ('(gr_line (start 0 0) (end 1 1) (layer "F.Cu"))', '(gr_line (start 0 0) (end 2 1) (layer "F.Cu"))', "gr_line"),
        ("(setup (pad_to_mask_clearance 0))", "(setup (pad_to_mask_clearance 0.1))", "setup"),
        (_zone("z1", "A", _PTS, fill='(filled_polygon (layer "B.Cu") (pts (xy 0 0) (xy 1 0) (xy 1 1)))'), _zone("z1", "A", _PTS), "zone stored fill"),
        (_via("u1", "A", (1, 1)), _via("u2", "A", (1, 1)), "uuid"),
        (_via("u1", "A", (1, 1)), _via("u1", "A", (1.0005, 1)), "within tolerance"),
    ],
)
def test_a_difference_without_a_row_is_named_and_is_not_none_found(before: str, after: str, what: str) -> None:
    result = board_diff.compare_board_roots(_root(before), _root(after))
    assert result["status"] == "incomplete", result
    assert result["summary"]["coverage_complete"] is False
    assert [e["what"] for e in result["not_compared"]] == [what]


def test_changes_outside_the_nets_filter_are_named() -> None:
    before = _root(_via("u1", "A", (1, 1)) + _via("u2", "B", (3, 3)))
    after = _root(_via("u1", "A", (1, 1)) + _via("u2", "B", (4, 3)))
    result = board_diff.compare_board_roots(before, after, nets=["A"])
    assert result["status"] == "incomplete", result
    assert [e["what"] for e in result["not_compared"]] == ["outside the nets filter"]


def test_a_net_that_neither_board_has_is_refused() -> None:
    root = _root(_via("u1", "A", (1, 1)))
    result = board_diff.compare_board_roots(root, root, nets=["A", "TYPO"])
    assert result["status"] == "error" and "TYPO" in result["reason"], result


def test_a_file_that_is_no_board_is_refused() -> None:
    other = parse_string('(kicad_sch (version 20250114) (generator "eeschema"))')
    for pair, side in (((other, _root("")), "before"), ((_root(""), other), "after")):
        result = board_diff.compare_board_roots(*pair)
        assert result["status"] == "error" and side in result["reason"], result


@pytest.mark.parametrize("bad_side", ["before", "after"])
def test_an_item_unread_on_one_side_is_not_added_or_removed(bad_side: str) -> None:
    good = _root(_via("u1", "A", (1, 1)))
    bad = _root(_via("u1", "A", (1, 1)).replace("(size 0.6)", ""))
    pair = (bad, good) if bad_side == "before" else (good, bad)
    result = board_diff.compare_board_roots(*pair)
    assert result["changes"] == [], result
    assert [u["reason"] for u in result["unmatched"]] == ["counterpart_unreadable"]
    assert result["summary"]["coverage_complete"] is False


@pytest.mark.parametrize("shared_side", ["before", "after"])
def test_an_item_whose_counterpart_has_a_shared_uuid_is_not_added_or_removed(shared_side: str) -> None:
    lone = _root(_via("u1", "A", (1, 1)))
    shared = _root(_via("dup", "A", (1, 1)) + _via("dup", "A", (2, 2)))
    pair = (shared, lone) if shared_side == "before" else (lone, shared)
    result = board_diff.compare_board_roots(*pair)
    assert [r["position"] for r in result["changes"]] == [], result
    assert "counterpart_shared_uuid" in [u["reason"] for u in result["unmatched"]]


def test_a_zone_outline_with_an_arc_is_read_and_is_not_the_same_as_its_three_points() -> None:
    def zone(outline: str) -> str:
        return f'(zone (net "A") (layer "B.Cu") (uuid "z1") (polygon (pts (xy 0 0) {outline} (xy 0 2))))'

    arc = _root(zone("(arc (start 1 0) (mid 2 1) (end 1 2))"))
    assert board_diff.compare_board_roots(arc, arc)["status"] == "none_found"

    moved = board_diff.compare_board_roots(arc, _root(zone("(arc (start 1 0) (mid 2.5 1) (end 1 2))")))
    assert [r["change"] for r in moved["changes"]] == ["outline_changed"], moved

    straight = board_diff.compare_board_roots(arc, _root(zone("(xy 1 0) (xy 2 1) (xy 1 2)")))
    assert [r["change"] for r in straight["changes"]] == ["outline_changed"], straight

    other = board_diff.compare_board_roots(arc, _root(zone("(bezier (xy 1 0))")))
    assert other["unreadable_items"][0]["reason"] == "zone polygon has a (bezier ...) that is not read"


def test_incomplete_always_names_something() -> None:
    before = _root('(via (at 1 1) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "A") (uuid "u1"))')
    after = _root('(via (size 0.6) (at 1 1) (drill 0.3) (layers "F.Cu" "B.Cu") (net "A") (uuid "u1"))')
    result = board_diff.compare_board_roots(before, after)
    assert result["status"] == "incomplete", result
    assert [e["what"] for e in result["not_compared"]] == ["the order or form of tokens"]


def test_a_net_that_only_a_pad_is_on_is_known() -> None:
    root = _root('(footprint "T:F" (at 0 0) (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net "PAD_ONLY")))')
    assert board_diff.compare_board_roots(root, root, nets=["PAD_ONLY"])["status"] == "none_found"


def _old_via(stamp: str, at: tuple[float, float]) -> str:
    return _via(stamp, "A", at).replace("(uuid ", "(tstamp ")


@pytest.mark.parametrize(
    ("before", "after", "rows", "unmatched"),
    [
        ([("a", (1, 1)), ("b", (1, 1))], [("c", (1, 1)), ("d", (1, 1))], [], 0),
        ([("a", (1, 1))], [("c", (1, 1)), ("d", (1, 1))], ["added"], 0),
        ([("a", (1.0004, 1))], [("c", (1.0006, 1))], [], 0),
    ],
)
def test_items_at_one_place_with_new_uuids_are_not_called_removed_and_added(before, after, rows, unmatched) -> None:
    boards = [_root(" ".join(_via(uuid, "A", at) for uuid, at in side)) for side in (before, after)]
    result = board_diff.compare_board_roots(*boards)
    assert [r["change"] for r in result["changes"]] == rows, result
    assert len(result["unmatched"]) == unmatched
    assert result["status"] != "none_found"


def test_items_at_one_place_that_differ_are_unmatched() -> None:
    before = _root(_via("a", "A", (1, 1)) + _via("b", "B", (1, 1)))
    after = _root(_via("c", "C", (1, 1)) + _via("d", "D", (1, 1)))
    result = board_diff.compare_board_roots(before, after)
    assert result["changes"] == [], result
    assert [u["reason"] for u in result["unmatched"]] == ["ambiguous_position"] * 4
    assert result["summary"]["coverage_complete"] is False


def test_the_tstamp_of_an_older_board_is_its_id() -> None:
    result = board_diff.compare_board_roots(_root(_old_via("s", (1, 1))), _root(_old_via("s", (2, 1))))
    assert [(r["change"], r["matched_by"]) for r in result["changes"]] == [("moved", "uuid")], result


def test_a_uuid_shared_with_an_unread_item_is_not_matched() -> None:
    before = _root(_via("a", "A", (1, 1)))
    after = _root(_via("a", "A", (3, 3)) + _via("a", "A", (4, 4)).replace("(size 0.6)", ""))
    result = board_diff.compare_board_roots(before, after)
    assert result["changes"] == [], result
    assert result["summary"]["unmatched_shared_uuid"] == 2


@pytest.mark.parametrize(
    ("old", "new", "token"),
    [("(drill 0.3)", "(drill 0.3) (drill 0.2)", "drill"), ("(size 0.6)", "(size 0.6 0.9)", "size")],
)
def test_a_second_or_longer_form_of_a_named_token_is_compared(old: str, new: str, token: str) -> None:
    via = _via("a", "A", (1, 1))
    result = board_diff.compare_board_roots(_root(via), _root(via.replace(old, new)))
    assert [(r["change"], r["changed_tokens"]) for r in result["changes"]] == [("other_changed", [token])], result


def test_a_move_within_tolerance_is_named_also_outside_the_nets_filter() -> None:
    before = _root(_via("u1", "A", (1, 1)) + _via("u2", "B", (3, 3)))
    after = _root(_via("u1", "A", (1.0005, 1)) + _via("u2", "B", (4, 3)))
    result = board_diff.compare_board_roots(before, after, nets=["B"])
    assert "within tolerance" in [e["what"] for e in result["not_compared"]], result


def test_a_tstamp_that_two_items_share_is_no_id() -> None:
    board = _root(_old_via("0", (1, 1)) + _old_via("0", (2, 2)))
    assert board_diff.compare_board_roots(board, board)["status"] == "none_found"


@pytest.mark.parametrize(("shared_x", "tol"), [(1.0006, 0.001), (1.1, 0.5)])
def test_an_item_near_a_shared_uuid_item_is_not_called_removed(shared_x: float, tol: float) -> None:
    before = _root(_via("u1", "A", (1.0004, 1)))
    after = _root(_via("dup", "A", (shared_x, 1)) + _via("dup", "A", (shared_x, 1)))
    result = board_diff.compare_board_roots(before, after, pos_tol_mm=tol)
    assert result["changes"] == [], result
    assert "counterpart_shared_uuid" in [u["reason"] for u in result["unmatched"]]


def test_two_items_that_want_the_same_neighbour_are_not_paired_by_guess() -> None:
    before = _root(_via("a", "A", (1, 1)) + _via("b", "B", (1, 1)))
    result = board_diff.compare_board_roots(before, _root(_via("c", "C", (1, 1))))
    assert result["changes"] == [], result
    assert [u["reason"] for u in result["unmatched"]] == ["ambiguous_position"] * 3


@pytest.mark.parametrize("new_uuid", ["t", "u"])
def test_a_track_whose_end_order_flips_within_tolerance_is_not_moved(new_uuid: str) -> None:
    before = _root(_seg("t", "A", (1.0, 0), (1.0, 5)))
    after = _root(_seg(new_uuid, "A", (1.0001, 0), (1.0, 5)))
    result = board_diff.compare_board_roots(before, after)
    assert result["changes"] == [] and result["unmatched"] == [], result


@pytest.mark.parametrize(("before", "after"), [((1.0009, 1), (1.0011, 1)), ((1, 1.0009), (1, 1.0011))])
def test_neighbours_across_a_cell_border_are_matched(before, after) -> None:
    result = board_diff.compare_board_roots(_root(_via("a", "A", before)), _root(_via("b", "A", after)))
    assert result["changes"] == [] and result["unmatched"] == [], result
