"""Issue 298: clear a window of track segments and move track ends in place (propose/confirm).

Fixtures are tmp copies of the imported rung-1 board with copper added through the write layer far away from
every pad (x 1 to 12 mm; the footprints sit near x 190), as tests/test_dangling_copper.py does. Coordinates are
the raw (page) coordinates of the file; every assertion reads the raw (start)/(end)/(at) tokens back.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import SExp

from boardproof import kicad_cli, track_edit as te, write_layer
from tests.test_dangling_copper import NET, U, _add, _seg, _uuids, _via
from tests.test_orphan_footprints import _cli, _digest, make_board

pytestmark = pytest.mark.skipif(not _cli(), reason="kicad-cli not installed")


@pytest.fixture()
def board(tmp_path: Path) -> Path:
    pcb = make_board(tmp_path)
    _add(
        pcb,
        _seg(1, (1, 1), (2, 1)),  # inside the window
        _seg(2, (2, 1), (3, 1)),  # inside the window
        _seg(3, (3, 1), (9, 1)),  # one end outside
        _seg(4, (1, 2), (2, 2), layer="B.Cu"),  # other layer
        _seg(5, (1, 3), (2, 3), net="GND"),  # other net
        _seg(6, (5, 5), (6, 5), net="/CC1"),
        _via(7, (6, 5), "/CC1"),
        _seg(8, (6, 5), (7, 5), layer="B.Cu", net="/CC1"),
        _seg(9, (10, 5), (11, 5), net="VBUS", locked=True),
    )
    return pcb


def _node(pcb: Path, n: int):
    return next(c for c in write_layer.load(pcb).children if not c.is_atom and c.find("uuid") is not None and str(c.find("uuid").values[0]) == U.format(n))


def _xy(node, tag: str) -> list[float]:
    return [float(v) for v in node.find(tag).values[:2]]


WINDOW = {"net": NET, "layer": "F.Cu", "x_min": 0.5, "y_min": 0.5, "x_max": 3.5, "y_max": 1.5}


def _confirm(pcb: Path, proposal: dict) -> dict:
    assert proposal["status"] == "proposed", proposal
    return te.confirm_track_edit(pcb, proposal["revision_token"])


def test_window_clear_removes_exactly_the_segments_inside(board: Path) -> None:
    before = _digest(board.parent)
    proposal = te.propose_track_window_clear(board, [{**WINDOW, "expected": 2}])
    assert [s["uuid"] for s in proposal["removed"]] == [U.format(1), U.format(2)]
    assert _digest(board.parent) == before  # the dry run writes nothing
    result = _confirm(board, proposal)
    assert result["status"] == "edited", result
    assert _digest(board.parent) == before  # the source stays untouched
    out = Path(result["output_pcb"])
    gone = {U.format(1), U.format(2)}
    assert _uuids(out) == _uuids(board) - gone


@pytest.mark.parametrize("expected", [1, 3, 0])
def test_window_clear_refuses_a_wrong_count_and_writes_nothing(board: Path, expected: int) -> None:
    before = _digest(board.parent.parent)
    proposal = te.propose_track_window_clear(board, [{**WINDOW, "expected": expected}])
    assert proposal["status"] == "refused" and proposal["revision_token"] is None, proposal
    assert "found 2" in proposal["reason"]
    assert _digest(board.parent.parent) == before


def test_window_clear_refuses_locked_copper(board: Path) -> None:
    window = {"net": "VBUS", "layer": "F.Cu", "x_min": 9, "y_min": 4, "x_max": 12, "y_max": 6, "expected": 1}
    proposal = te.propose_track_window_clear(board, [window])
    assert proposal["status"] == "refused" and "locked" in proposal["reason"], proposal


def test_window_clear_refuses_a_segment_in_two_windows(board: Path) -> None:
    proposal = te.propose_track_window_clear(board, [{**WINDOW, "expected": 2}, {**WINDOW, "expected": 2}])
    assert proposal["status"] == "refused" and "two windows" in proposal["reason"], proposal


def test_move_end_in_place_keeps_uuid_and_rounds_to_nm(board: Path) -> None:
    move = {"net": NET, "layer": "F.Cu", "from": [9, 1], "to": [9.1000000004, 1.2], "expected": 1}
    result = _confirm(board, te.propose_track_end_moves(board, [move]))
    assert result["status"] == "edited", result
    out = Path(result["output_pcb"])
    node = _node(out, 3)
    assert _xy(node, "end") == [9.1, 1.2] and _xy(node, "start") == [3, 1]
    raw = write_layer.serialise(node, compact=True)
    assert "(end 9.1 1.2)" in raw
    assert _uuids(out) == _uuids(board)


def test_move_without_follow_refuses_a_shared_point(board: Path) -> None:
    # (2, 1) is the end of segment 1 and the start of segment 2: one end is asked, two are there
    move = {"net": NET, "layer": "F.Cu", "from": [2, 1], "to": [2, 1.5], "expected": 1}
    proposal = te.propose_track_end_moves(board, [move])
    assert proposal["status"] == "refused" and "found 2" in proposal["reason"], proposal


def test_move_refuses_a_point_with_no_end(board: Path) -> None:
    before = _digest(board.parent.parent)
    move = {"net": NET, "layer": "F.Cu", "from": [9.0001, 1], "to": [9, 2]}
    proposal = te.propose_track_end_moves(board, [move])
    assert proposal["status"] == "refused" and "found 0" in proposal["reason"], proposal
    assert _digest(board.parent.parent) == before


def test_move_refuses_a_zero_length_result(board: Path) -> None:
    move = {"net": NET, "layer": "F.Cu", "from": [9, 1], "to": [3, 1]}
    proposal = te.propose_track_end_moves(board, [move])
    assert proposal["status"] == "refused" and "zero length" in proposal["reason"], proposal


def test_move_no_op_writes_nothing(board: Path) -> None:
    before = _digest(board.parent.parent)
    proposal = te.propose_track_end_moves(board, [{"net": NET, "layer": "F.Cu", "from": [9, 1], "to": [9, 1]}])
    assert proposal["status"] == "nothing_to_do" and proposal["revision_token"] is None, proposal
    assert _digest(board.parent.parent) == before


def test_move_with_follow_moves_via_and_both_layers_and_drc_agrees(board: Path) -> None:
    move = {"net": "/CC1", "layer": "F.Cu", "from": [6, 5], "to": [6.5, 5.5], "follow": True, "expected": 3}
    result = _confirm(board, te.propose_track_end_moves(board, [move]))
    assert result["status"] == "edited", result
    out = Path(result["output_pcb"])
    assert _xy(_node(out, 6), "end") == [6.5, 5.5]
    assert _xy(_node(out, 7), "at") == [6.5, 5.5]
    assert _xy(_node(out, 8), "start") == [6.5, 5.5]
    # kicad-cli: no unconnected pair on /CC1 is new (the three items stay joined at the moved point)
    def pairs(pcb: Path) -> set:
        report = kicad_cli.run_drc(pcb, refill_zones=False)
        return {tuple(sorted(i.get("uuid", "") for i in e.get("items", []))) for e in report.get("unconnected_items", [])}

    ours = {U.format(n) for n in (6, 7, 8)}
    assert {p for p in pairs(out) if ours & set(p)} == {p for p in pairs(board) if ours & set(p)}


def test_move_without_follow_detaches_and_drc_sees_it(board: Path) -> None:
    move = {"net": "/CC1", "layer": "B.Cu", "from": [6, 5], "to": [6.5, 5.5]}
    result = _confirm(board, te.propose_track_end_moves(board, [move]))
    out = Path(result["output_pcb"])
    assert _xy(_node(out, 7), "at") == [6, 5]  # the via stays
    report = kicad_cli.run_drc(out, refill_zones=False)
    named = {i.get("uuid") for e in report.get("unconnected_items", []) for i in e.get("items", [])}
    named |= {i.get("uuid") for v in report.get("violations", []) if v.get("type") == "track_dangling" for i in v.get("items", [])}
    assert U.format(8) in named


def test_self_check_fires_on_a_corrupted_write(board: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proposal = te.propose_track_end_moves(board, [{"net": NET, "layer": "F.Cu", "from": [9, 1], "to": [9, 2]}])
    real = te._apply

    def corrupt(root, plan):
        real(root, plan)
        seg = next(c for c in root.children if not c.is_atom and c.name == "segment")
        write_layer.set_number(seg.find("start"), 0, 77)  # an unintended change

    monkeypatch.setattr(te, "_apply", corrupt)
    before = _digest(board.parent.parent)
    result = te.confirm_track_edit(board, proposal["revision_token"])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert _digest(board.parent.parent) == before


def test_self_check_fires_when_a_removed_segment_survives(board: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proposal = te.propose_track_window_clear(board, [{**WINDOW, "expected": 2}])
    monkeypatch.setattr(te, "_apply", lambda root, plan: None)  # nothing is removed
    result = te.confirm_track_edit(board, proposal["revision_token"])
    assert result["code"] == "write_not_verified", result


def test_self_check_fires_when_a_trailing_removed_segment_survives(board: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _add(board, _seg(21, (30, 30), (31, 30)))  # the last top-level node: a dropped count check alone would miss it
    window = {"net": NET, "layer": "F.Cu", "x_min": 29, "y_min": 29, "x_max": 32, "y_max": 31, "expected": 1}
    proposal = te.propose_track_window_clear(board, [window])
    monkeypatch.setattr(te, "_apply", lambda root, plan: None)
    result = te.confirm_track_edit(board, proposal["revision_token"])
    assert result["code"] == "write_not_verified", result


def test_self_check_fires_when_a_moved_end_misses_its_target(board: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proposal = te.propose_track_end_moves(board, [{"net": NET, "layer": "F.Cu", "from": [9, 1], "to": [9, 2]}])
    plan = proposal and te._PENDING._entries[proposal["revision_token"]].payload["plan"]
    real = te._apply
    monkeypatch.setattr(te, "_apply", lambda root, p: real(root, {**p, "moves": [[u, t, [x, y + 0.08]] for u, t, (x, y) in p["moves"]]}))
    result = te.confirm_track_edit(board, proposal["revision_token"])
    assert plan["moves"] and result["code"] == "write_not_verified", result


def test_confirm_refuses_a_board_changed_since_the_proposal(board: Path) -> None:
    proposal = te.propose_track_window_clear(board, [{**WINDOW, "expected": 2}])
    _add(board, _seg(20, (40, 40), (41, 40)))
    result = te.confirm_track_edit(board, proposal["revision_token"])
    assert result["status"] == "error" and "changed" in result["reason"], result


def test_follow_takes_no_end_on_another_layer_without_a_via(board: Path) -> None:
    # review BLOCKS 1: F.Cu and B.Cu ends meet at (20, 20) with no via; follow must not join the B.Cu end
    _add(board, _seg(22, (19, 20), (20, 20), net="/CC1"), _seg(23, (20, 20), (21, 20), layer="B.Cu", net="/CC1"))
    move = {"net": "/CC1", "layer": "F.Cu", "from": [20, 20], "to": [20, 21], "follow": True, "expected": 2}
    proposal = te.propose_track_end_moves(board, [move])
    assert proposal["status"] == "refused" and "found 1" in proposal["reason"], proposal
    proposal = te.propose_track_end_moves(board, [{**move, "expected": 1}])
    assert [m["uuid"] for m in proposal["moved"]] == [U.format(22)], proposal


def test_follow_takes_the_other_layer_through_a_via(board: Path) -> None:
    proposal = te.propose_track_end_moves(board, [{"net": "/CC1", "layer": "F.Cu", "from": [6, 5], "to": [6, 6], "follow": True, "expected": 3}])
    assert sorted(m["uuid"] for m in proposal["moved"]) == [U.format(n) for n in (6, 7, 8)], proposal


def test_an_arc_on_the_given_layer_refuses_without_follow(board: Path) -> None:
    _add(board, _arc(31, (9, 1), (10, 1)))
    proposal = te.propose_track_end_moves(board, [{"net": NET, "layer": "F.Cu", "from": [9, 1], "to": [9, 2]}])
    assert proposal["status"] == "refused" and "arc" in proposal["reason"], proposal


def test_results_carry_the_page_frame_and_the_add_traces_origin(board: Path) -> None:
    from boardproof.toolsets import placement

    origin = placement._frame_fields(board)["origin_mm"]
    assert any(abs(v) > 1 for v in origin), origin  # the rung-1 outline does not start at the page origin
    proposal = te.propose_track_window_clear(board, [{**WINDOW, "expected": 2}])
    assert (proposal["frame"], proposal["origin_mm"]) == ("page", origin), proposal
    refused = te.propose_track_window_clear(board, [{**WINDOW, "expected": 9}])
    assert refused["origin_mm"] == origin
    result = te.confirm_track_edit(board, proposal["revision_token"])
    assert (result["frame"], result["origin_mm"]) == ("page", origin), result
    assert "render_board_routing" in result["look"] and "look" not in proposal  # issue 690


def test_window_clear_reports_left_dangling_and_drc_agrees(board: Path) -> None:
    proposal = te.propose_track_window_clear(board, [{**WINDOW, "expected": 2}])
    # segment 3 started at (3, 1) on segment 2's end; nothing else is there afterwards
    assert proposal["left_dangling"] == [{"uuid": U.format(3), "kind": "segment", "end": "start", "at": [3.0, 1.0], "net": NET}]
    out = Path(_confirm(board, proposal)["output_pcb"])
    report = kicad_cli.run_drc(out, refill_zones=False)
    named = {i.get("uuid") for v in report.get("violations", []) for i in v.get("items", [])}
    named |= {i.get("uuid") for e in report.get("unconnected_items", []) for i in e.get("items", [])}
    assert not named & {U.format(1), U.format(2)}  # the removed segments are gone for KiCad too
    dangling = {i.get("uuid") for v in report.get("violations", []) if v.get("type") == "track_dangling" for i in v.get("items", [])}
    assert U.format(3) in dangling


def test_left_dangling_keeps_an_end_a_via_still_joins(board: Path) -> None:
    _add(board, _seg(24, (6, 5), (6, 4), net="/CC1"))  # a F.Cu end whose only partner afterwards is the via
    window = {"net": "/CC1", "layer": "F.Cu", "x_min": 4, "y_min": 4.5, "x_max": 6.5, "y_max": 6, "expected": 1}
    proposal = te.propose_track_window_clear(board, [window])
    # the via at (6, 5) still meets segment 24 and the B.Cu segment 8: none is listed
    assert proposal["left_dangling"] == [], proposal


def test_left_dangling_lists_an_end_on_the_middle_of_another_segment(board: Path) -> None:
    # as described: only end points and via centres count, so a T-junction end is listed
    _add(board, _seg(25, (40, 40), (41, 40)), _seg(26, (41, 40), (41, 41)), _seg(27, (40.5, 40), (42, 40)))
    window = {"net": NET, "layer": "F.Cu", "x_min": 39.9, "y_min": 39.9, "x_max": 41.05, "y_max": 40.1, "expected": 1}
    proposal = te.propose_track_window_clear(board, [window])
    assert [(d["uuid"], d["end"]) for d in proposal["left_dangling"]] == [(U.format(26), "start")], proposal


def test_move_refuses_an_end_moved_twice(board: Path) -> None:
    move = {"net": NET, "layer": "F.Cu", "from": [9, 1], "to": [9, 2]}
    proposal = te.propose_track_end_moves(board, [move, {**move, "to": [9, 3]}])
    assert proposal["status"] == "refused" and "moved twice" in proposal["reason"], proposal


def test_move_refuses_locked_copper(board: Path) -> None:
    proposal = te.propose_track_end_moves(board, [{"net": "VBUS", "layer": "F.Cu", "from": [11, 5], "to": [11, 6]}])
    assert proposal["status"] == "refused" and "locked" in proposal["reason"], proposal


def test_window_clear_refuses_a_group_member(board: Path) -> None:
    group = SExp.list("group", write_layer.string(""), SExp.list("members", write_layer.string(U.format(1))))
    _add(board, group)
    proposal = te.propose_track_window_clear(board, [{**WINDOW, "expected": 2}])
    assert proposal["status"] == "refused" and "group member" in proposal["reason"], proposal


def _arc(n: int, a, b, layer="F.Cu") -> SExp:
    return SExp.list(
        "arc",
        SExp.list("start", write_layer.number(a[0]), write_layer.number(a[1])),
        SExp.list("mid", write_layer.number((a[0] + b[0]) / 2), write_layer.number(a[1] + 0.5)),
        SExp.list("end", write_layer.number(b[0]), write_layer.number(b[1])),
        SExp.list("width", write_layer.number(0.2)),
        SExp.list("layer", write_layer.string(layer)),
        SExp.list("net", write_layer.string(NET)),
        SExp.list("uuid", write_layer.string(U.format(n))),
    )


def test_follow_refuses_an_arc_end_at_the_point(board: Path) -> None:
    _add(board, _arc(30, (9, 1), (10, 1)))
    move = {"net": NET, "layer": "F.Cu", "from": [9, 1], "to": [9, 2], "follow": True, "expected": 2}
    proposal = te.propose_track_end_moves(board, [move])
    assert proposal["status"] == "refused" and "arc" in proposal["reason"], proposal
