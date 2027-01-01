"""The board tools beside the placement tools read a board once for their checks (GitHub issue 687).

One raw tree of the file is handed to the checks that only read it. These tests count the parses of the same bytes in one call,
prove that no check changes the shared tree, and that ``run_pre_order_check`` reads it after the gate and the export and lets no
item pass on a file that changed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import jog_straightening as js
from boardproof import krt_decoupling_placement as kdp
from boardproof import pre_order_check as poc
from boardproof import gate_state, project_check, write_layer, zone_outline_edit
from boardproof import track_end_snaps as ts
from boardproof import verify_board as gate
from boardproof.toolsets import project as project_toolset
from tests import test_jog_straightening as jogs
from tests import test_krt_decoupling_placement as decoupling
from tests import test_placement_anchor_guards as guards
from tests import test_pre_order_check as order
from tests import test_track_end_snaps as snaps
from tests import test_verify_board_stale_fill as fills
from tests._kicad_faults import rewrite_bytes
from tests.test_one_tree_per_call import _content, _count, _watch
from tests.test_placement_anchor import _board as _parts_board
from tests.test_placement_anchor import _tools
from tests.test_pre_order_check import _silk, _title
from tests.test_zone_outline_edit import A, TAB, B, _two


board, placer, chips, stubbed = decoupling.board, decoupling.placer, guards.chips, order.stubbed  # fixtures of those files


def _only_read(seen: list, text: str) -> None:
    """The first tree the call read is the file as it was, and it still is after the call."""
    root, handed_over = seen[0]
    assert handed_over == _content(parse_string(text)) and _content(root) == handed_over


# --------------------------------------------------------------------------- run_pre_order_check


def _order(pcb: Path, out: Path) -> dict:
    return poc.run_pre_order_check(pcb, out, parity="required", not_decoupling={"C2": "half bridge"})


@pytest.fixture
def ordered(board, stubbed) -> Path:
    _title(board, "1.4")
    _silk(board, "board v1.4")
    return board


def test_the_items_of_the_pre_order_check_share_one_tree_and_only_read_it(ordered, tmp_path, monkeypatch):
    text = ordered.read_text(encoding="utf-8")
    seen, texts, real = [], _count(monkeypatch), poc._shared_tree

    def watched(*a):
        tree, changed = real(*a)
        seen.append((tree, _content(tree)))
        return tree, changed

    monkeypatch.setattr(poc, "_shared_tree", watched)
    shared = _order(ordered, tmp_path / "o1")
    assert texts[text] == 1  # the gate and the export are stubs here: they read the file themselves
    _only_read(seen, text)
    assert shared["items"]["decoupling_distance"]["left_out_by_caller"] and shared["items"]["revision_marking"]["on_silkscreen"] == "named"
    monkeypatch.setattr(poc, "_shared_tree", lambda *_a: (None, False))  # each item reads the file itself, as before issue 687
    alone = _order(ordered, tmp_path / "o2")
    assert texts[text] == 1 + 20  # issue 912 added part_review and 913 polarity; issue 782 added vias_in_pads (its fab choice and its check) and schematic_check (model paths); 803 the edge measure and tell_the_owner; 860 copper_weight; 864 fab_limits (its fab choice and its measurement)
    assert json.dumps(alone["items"]).replace("o2", "o1") == json.dumps(shared["items"])


def test_the_items_formatted_twice_for_the_tool_still_share_one_tree(ordered, tmp_path, monkeypatch):
    """Issue 792: the MCP tool formats every item with and without detail; neither reads the board again."""
    text = ordered.read_text(encoding="utf-8")
    texts = _count(monkeypatch)
    out = poc.run_pre_order_check(ordered, tmp_path / "o", parity="required", not_decoupling={"C2": "half bridge"},
                                  detail=True, also_short=True)

    assert texts[text] == 1 and set(out["_short_items"]) == set(out["items"])


@pytest.mark.parametrize("when", ["before the shared read", "after the shared read"])
def test_a_board_that_changes_during_the_call_leaves_no_item_clear(when, ordered, tmp_path, monkeypatch):
    """The hash of the file is taken before the first item. The gate runs between it and the shared read."""
    real, given = poc._shared_tree, []

    def shared(*a):
        given.append(real(*a))
        if when == "after the shared read":
            _silk(ordered, "tiny", height=0.4)
        return given[0]

    monkeypatch.setattr(poc, "_shared_tree", shared)
    if when == "before the shared read":
        verdict = gate.verify_board()  # the stub's
        monkeypatch.setattr(gate, "verify_board", lambda *_a, **_k: _silk(ordered, "tiny", height=0.4) or verdict)
    items = _order(ordered, tmp_path / "out")["items"]
    assert all(i["state"] in ("incomplete", "findings") and "changed during the run" in i["reasons"][0] for i in items.values()), items
    assert (given[0][0] is None) is (when == "before the shared read")  # a tree of other bytes than the hashed ones is never shared


@pytest.mark.parametrize("at_the_read", ["other bytes", "gone"])
def test_a_change_that_was_put_back_before_the_end_leaves_no_item_clear(at_the_read, ordered, tmp_path, monkeypatch):
    """The hashes at both ends are equal; only the shared read did not find the hashed bytes. No verdict is recorded either."""
    data, real, verdict = ordered.read_bytes(), poc._shared_tree, gate.verify_board()

    def shared(*a):
        found = real(*a)
        ordered.write_bytes(data)
        return found

    monkeypatch.setattr(poc, "_shared_tree", shared)

    def grade(*_a, **_k):
        ordered.unlink() if at_the_read == "gone" else _silk(ordered, "tiny", height=0.4)
        return verdict

    monkeypatch.setattr(gate, "verify_board", grade)
    result = _order(ordered, tmp_path / "out")
    items = result["items"]
    assert ordered.read_bytes() == data and gate_state.GRADED_KEY not in result
    assert all(i["state"] in ("incomplete", "findings") and "changed during the run" in i["reasons"][0] for i in items.values()), items


def test_a_board_newer_than_the_measured_versions_is_not_shared(ordered, tmp_path, monkeypatch):
    monkeypatch.setitem(write_layer.NEWEST_MEASURED_VERSION, "kicad_pcb", 20200101)  # the board is newer now
    states = _order(ordered, tmp_path / "out")["states"]
    assert {states[k] for k in ("bom_fields", "silkscreen_minimums", "decoupling_distance", "copper_to_edge", "revision_marking")} == {"incomplete"}, states


# --------------------------------------------------------------------------- the zone tool


def test_the_check_of_added_zones_only_reads_the_shared_tree(tmp_path):
    root = write_layer.load(_two(tmp_path))
    node = next(n for n in root.children if n.name == "zone")
    node.append(parse_string('(filled_polygon (layer "B.Cu") (pts (xy 0 0) (xy 1 0) (xy 1 1)))'))
    before = _content(root)
    [wrong, merged] = zone_outline_edit._wrong_zones(root, "b", [{"uuid": A, "node": "(zone)", "absorbs": [B]}])
    assert A in str(wrong) and "filled_polygon" not in str(wrong) and "still there" in str(merged)
    assert _content(root) == before


def test_the_self_check_of_an_edited_zone_reads_the_written_board_twice(tmp_path, monkeypatch):
    pcb = _two(tmp_path)
    plan = zone_outline_edit._plan(write_layer.load(pcb), [{"uuid": A, "add_rect": TAB}])
    written = zone_outline_edit._prepared(pcb, tmp_path / "written", plan)
    monkeypatch.setattr(zone_outline_edit, "_measure", lambda *_a: {"errors": {}})
    monkeypatch.setattr(zone_outline_edit.drc_compare, "new_findings", lambda *_a: [])
    monkeypatch.setattr(zone_outline_edit, "_report", lambda *_a: {"read": True})
    texts = _count(monkeypatch)
    state = {"pcb": written, "fill_check": None, "nets": [], "before": {"errors": {}}}
    assert zone_outline_edit._verify(pcb, plan, state, None) == {"read": True}
    assert texts[written.read_text(encoding="utf-8")] == 2 and texts[pcb.read_text(encoding="utf-8")] == 1  # one is stripped of its fill


# --------------------------------------------------------------------------- the stored fill comparison of the gate (issue 693)


@pytest.mark.parametrize(("shift", "status"), [(0.01, "matches"), (0.5, "stale")])
def test_the_stored_fill_comparison_reads_its_refilled_copy_once(shift, status, tmp_path, monkeypatch):
    pcb = fills._copy(fills.OBSTACLE, tmp_path)
    text, refilled = pcb.read_text(encoding="utf-8"), []

    def refill(scratch):
        fills._shift_stored_fill(scratch, shift)
        refilled.append(scratch.read_text(encoding="utf-8"))
        texts.clear()  # what the stand-in for KiCad read and wrote is not the comparison's

    texts = _count(monkeypatch)
    report = gate.stored_fill_report(pcb)
    seen = _watch(monkeypatch)
    assert gate.stored_fill_comparison(pcb, report, refill)["status"] == status
    assert texts == {refilled[0]: 1, text: 1}
    root, handed_over = seen[-2]  # the refilled copy, read for its zones and its teardrops; the board itself is read last
    assert handed_over == _content(parse_string(refilled[0])) and _content(root) == handed_over


def test_a_refilled_copy_that_cannot_be_read_is_not_compared(tmp_path):
    pcb = fills._copy(fills.OBSTACLE, tmp_path)
    report = gate.stored_fill_report(pcb)
    compared = gate.stored_fill_comparison(pcb, report, lambda scratch: rewrite_bytes(scratch, lambda data: data[:-20]))
    assert compared["status"] == "not_compared" and "the refill or the comparison failed" in compared["reason"]
    assert [z["comparison"] for z in report["zones"]] == ["not_compared"]


# --------------------------------------------------------------------------- track and placement tools


def test_the_jog_tool_finds_and_plans_on_one_tree(tmp_path, monkeypatch):
    pcb = snaps.board(tmp_path, *jogs.chain())
    text = pcb.read_text(encoding="utf-8")
    monkeypatch.setattr(js, "_settle", lambda _src, picks, _drc: (picks, [], {}, {}))  # the proof reads the copies it writes
    seen, texts = _watch(monkeypatch), _count(monkeypatch)
    result = jogs.propose(pcb, tmp_path)
    assert result["status"] == "proposed", result
    assert texts[text] == 2  # and the frame of the answer
    _only_read(seen, text)
    texts.clear()
    assert js._bundle_problems(pcb, set()) == [] and texts[text] == 1


def test_the_snap_tool_finds_and_plans_on_one_tree(tmp_path, monkeypatch):
    pcb = snaps.board(tmp_path, snaps.seg(140, 80, 145, 80), snaps.seg(145.005, 80, 147, 80))
    text = pcb.read_text(encoding="utf-8")
    monkeypatch.setattr(ts, "_measure", lambda *_a: {})
    monkeypatch.setattr(ts, "_proof_problems", lambda *_a: ([], {}))
    seen, texts = _watch(monkeypatch), _count(monkeypatch)
    result = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out")
    assert result["status"] == "proposed", result
    assert texts[text] == 4  # the two trees of the write and the frame of the answer
    _only_read(seen, text)


def test_the_decoupling_tool_checks_the_board_and_the_placed_copy_on_one_tree_each(board, placer, monkeypatch):
    placer({"C3": decoupling.RULE_C3})
    text = board.read_text(encoding="utf-8")
    graded: list[str] = []
    real = kdp._grade
    monkeypatch.setattr(kdp, "_grade", lambda pcb, *a: graded.append(pcb.read_text(encoding="utf-8")) or real(pcb, *a))
    seen, texts = _watch(monkeypatch), _count(monkeypatch)
    result = kdp.propose_decoupling_placement(board, capacitors=["C3"], output_dir=board.parent.parent / "out")
    assert result["status"] == "incomplete", result
    # Both grades are of the unchanged file, the second on a tree posed in memory (issue 726: no placed copy is written).
    # Parsed: the tree of the checks, the source and changed tree of the placer copy's write, the posed tree.
    assert graded == [text, text] and texts[text] == 1 + 2 + 1
    _only_read(seen, text)


def test_the_optimizer_pair_gates_the_frame_on_the_tree_of_its_checks(tmp_path, chips, monkeypatch):
    pcb = _parts_board(tmp_path, chips, [("R1", "1206", 10, 10), ("R2", "1206", 30, 10)])
    tools, text = _tools(), pcb.read_text(encoding="utf-8")
    guards._fake_optimizer(monkeypatch, {"R2": (60.0, 20.0, 90.0)})
    texts = _count(monkeypatch)
    proposal = tools["propose_placement_optimization"](str(pcb))
    assert proposal["status"] == "pending_confirmation" and texts[text] == 4, texts.values()  # lock state, model, checks, frame
    texts.clear()
    assert tools["confirm_placement_optimization"](proposal["revision_token"])["status"] == "confirmed"
    assert texts[text] == 5, texts.values()  # frame, model, checks, and the two trees of the write


def test_the_shared_tree_of_another_board_is_not_used_for_the_model_paths(tmp_path):
    """schematic_path may name another project: its board is read, not the ordered board's tree."""
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    own = Path(made["pcb_path"])
    other = tmp_path / "ordered.kicad_pcb"
    without_models = write_layer.load(own)
    root = write_layer.load(own)
    root.append(parse_string('(footprint "Lib:X" (layer "F.Cu") (at 15 15) (model "missing.step"))'))
    write_layer.save(root, own, verify=lambda _p: None)
    result = project_check.check_project(made["schematic_path"], None, ["connectivity"], lambda _p: {"status": "ok"},
                                         board=(other, without_models))
    # "not checked" where KiCad's model folder is not installed, "unresolved" where it is
    assert result["totals"]["model_paths_unresolved"] + result["totals"]["model_paths_not_checked"] == 1
