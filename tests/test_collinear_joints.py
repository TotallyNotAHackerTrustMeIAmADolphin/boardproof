"""Issue 780: the joints that split a straight track are named by the tools that leave them and by find_track_end_misses.

Synthetic tracks on a copy of the KiCad demo pic_programmer, as tests/test_track_merge.py builds them.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_tools.sexp import parse_string

from boardproof import finder_summary, footprint_page_form, own_warnings, raw_geometry, rung_runner, track_edit as te, track_end_snaps, track_merge as tm, verify_board, via_edit, write_layer
from boardproof.track_end_misses import find_track_end_misses
from tests.test_track_end_snaps import board as snap_board
from tests.test_track_jogs import seg, via
from tests.test_track_merge import NET, U, _arc, _board, _seg, _stub, _via


@pytest.fixture
def demo(kicad_demo) -> Path:
    return kicad_demo("pic_programmer") / "pic_programmer.kicad_pcb"


def _places(field: dict) -> list:
    return [(p["at"], p["uuids"]) for p in field["places"]]


def _move(pcb: Path, src, dst, **kw) -> dict:
    return te.propose_track_end_moves(pcb, [{"net": NET, "layer": "F.Cu", "from": list(src), "to": list(dst), **kw}])


def test_a_move_names_the_joint_it_leaves_and_the_cleanup_removes_it(demo: Path, tmp_path: Path) -> None:
    # the user's case: 2.5 mm and 0.1 mm on one line, the second ending on a via centre
    pcb = _board(demo, _seg(1, (1, 1), (3.5, 1)), _seg(2, (3.5, 1), (3.6, 1.05)), _via(3, (3.6, 1)))
    assert find_track_end_misses(pcb)["collinear_joints"]["places"] == []
    proposal = _move(pcb, (3.6, 1.05), (3.6, 1))
    want = [([3.5, 1.0], [U.format(1), U.format(2)])]
    assert _places(proposal["collinear_joints"]) == want, proposal
    assert proposal["collinear_joints"]["count"] == 1 and proposal["collinear_joints"]["status"] == "complete"
    assert "propose_track_cleanup" in proposal["collinear_joints"]["note"]
    done = te.confirm_track_edit(pcb, proposal["revision_token"])
    assert done["status"] == "edited" and done["collinear_joints"] == proposal["collinear_joints"], done
    out = Path(done["output_pcb"])
    found = find_track_end_misses(out)
    assert found["status"] == "none_found" and _places(found["collinear_joints"]) == want
    cleanup = tm.propose_track_cleanup(out, output_dir=tmp_path / "out")
    cleaned = tm.confirm_track_cleanup(out, cleanup["revision_token"], drc=_stub)
    assert cleaned["status"] == "cleaned", cleaned
    assert find_track_end_misses(tmp_path / "out" / out.name)["collinear_joints"]["count"] == 0


def test_an_older_joint_is_not_named_by_a_move_but_by_the_finder_whatever_nets_says(demo: Path) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (2, 1)), _seg(2, (2, 1), (3, 1)), _seg(3, (1, 5), (2, 5)))
    proposal = _move(pcb, (2, 5), (3, 5))
    assert proposal["collinear_joints"]["count"] == 0, proposal
    found = find_track_end_misses(pcb, nets=["VCC"])
    assert _places(found["collinear_joints"]) == [([2.0, 1.0], [U.format(1), U.format(2)])]


@pytest.mark.parametrize("third", [_via(3, (2, 1)), _arc(3, (2, 1), (2.5, 1.5), (3, 2)), _seg(3, (2, 1), (2, 2))],
                         ids=["via", "arc", "third track"])
def test_ends_on_a_via_an_arc_or_a_third_track_are_not_named(demo: Path, third) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (2, 1)), _seg(2, (2, 1), (3, 1)), third)
    field = find_track_end_misses(pcb)["collinear_joints"]
    assert field["status"] == "complete" and field["places"] == [], field


def test_clearing_the_third_track_leaves_a_joint_and_it_is_named(demo: Path) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (2, 1)), _seg(2, (2, 1), (3, 1)), _seg(3, (2, 1), (2, 2)))
    proposal = te.propose_track_window_clear(pcb, [{"net": NET, "layer": "F.Cu", "x_min": 1.5, "y_min": 0.5, "x_max": 2.5,
                                                    "y_max": 2.5, "expected": 1}])
    assert _places(proposal["collinear_joints"]) == [([2.0, 1.0], [U.format(1), U.format(2)])], proposal


def test_an_unreadable_track_makes_the_field_incomplete_without_a_list(demo: Path) -> None:
    broken = _seg(3, (8, 1), (9, 1))
    broken.children = [c for c in broken.children if c.name != "width"]
    pcb = _board(demo, _seg(1, (1, 1), (2, 1)), _seg(2, (2, 1), (3, 1)), broken)
    field = find_track_end_misses(pcb)["collinear_joints"]
    assert field["status"] == "incomplete" and "places" not in field and "count" not in field, field
    proposal = _move(pcb, (3, 1), (4, 1))
    assert proposal["collinear_joints"]["status"] == "incomplete" and "places" not in proposal["collinear_joints"], proposal


def test_a_pad_that_cannot_be_judged_makes_the_field_incomplete(demo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (2, 1)), _seg(2, (2, 1), (3, 1)))
    monkeypatch.setattr(raw_geometry, "pads_cover", lambda *a: None)
    field = find_track_end_misses(pcb)["collinear_joints"]
    assert field["status"] == "incomplete" and "places" not in field and "count" not in field, field
    assert [p["at"] for p in field["unproven"]] == [[2.0, 1.0]]


@pytest.mark.parametrize("name", ["pic_programmer", "interf_u", "video", "stickhub"])
def test_the_places_are_those_the_cleanup_merges_on_the_demo_boards(kicad_demo, tmp_path: Path, name: str) -> None:
    pcb = next(kicad_demo(name).glob("*.kicad_pcb"))
    root = write_layer.load(pcb)
    plan = tm._plan(root)
    field = find_track_end_misses(pcb)["collinear_joints"]
    places = field.get("places", [])
    assert len(places) == sum(m["pieces"] - 1 for m in plan["merges"])
    merged = [{m["kept"], *m["removed"]} for m in plan["merges"]]
    assert all(any(set(p["uuids"]) <= group for group in merged) for p in places)
    ends = {str(n.find("uuid").values[0]): [[float(v) for v in n.find(t).values[:2]] for t in ("start", "end")]
            for n in root.children if not n.is_atom and n.name == "segment"}
    assert all(p["at"] in ends[uid] for p in places for uid in p["uuids"])  # the place is an end of both tracks
    assert len({(p["layer"], *p["at"]) for p in places}) == len(places)


def test_removing_a_via_leaves_a_joint_and_it_is_named(demo: Path) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (2, 1)), _seg(2, (2, 1), (3, 1)), _via(3, (2, 1)))
    proposal = via_edit.propose_via_edits(pcb, [{"action": "remove", "uuid": U.format(3)}], drc=_stub)
    assert _places(proposal["collinear_joints"]) == [([2.0, 1.0], [U.format(1), U.format(2)])], proposal
    done = te.confirm_track_edit(pcb, proposal["revision_token"])
    assert done["collinear_joints"] == proposal["collinear_joints"], done


def test_a_snap_names_the_joint_it_leaves(tmp_path: Path) -> None:
    pcb = snap_board(tmp_path, seg(140, 80, 145, 80), seg(145, 80, 147, 80.005), via(147, 80))
    proposal = track_end_snaps.propose_track_end_snaps(pcb, output_dir=tmp_path / "out")
    assert proposal["status"] == "proposed", proposal
    assert [p["at"] for p in proposal["collinear_joints"]["places"]] == [[145.0, 80.0]], proposal
    done = track_end_snaps.confirm_track_end_snaps(pcb, proposal["revision_token"])
    assert done["collinear_joints"] == proposal["collinear_joints"], done


@pytest.mark.parametrize("why", ["a locked track", "a group member"])
def test_a_joint_the_cleanup_leaves_is_named_with_the_reason_by_the_report_side(demo: Path, why: str) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (2, 1), locked=why == "a locked track"), _seg(2, (2, 1), (3, 1)),
                 _seg(3, (1, 5), (2, 5)))
    if why == "a group member":
        root = write_layer.load(pcb)
        root.append(parse_string(f'(group "g" (uuid "{U.format(9)}") (members "{U.format(1)}"))'))
        write_layer.save(root, pcb)
    assert tm._plan(write_layer.load(pcb))["merges"] == []
    assert find_track_end_misses(pcb)["collinear_joints"]["places"][0]["not_merged"] == why
    row = own_warnings.read(pcb)["kinds"][0]
    assert row["count"] == 1 and row["places"][0]["not_merged"] == why
    assert _move(pcb, (2, 5), (3, 5))["collinear_joints"]["places"] == []


def test_duplicate_tracks_are_a_kind_and_a_locked_copy_says_why(demo: Path) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (2, 1)), _seg(2, (1, 1), (2, 1)), _seg(3, (1, 1), (2, 1), locked=True))
    row = own_warnings.read(pcb)["kinds"][1]
    assert row["count"] == 2 and [p.get("not_merged") for p in row["places"]] == [None, "a locked track"], row


@pytest.mark.parametrize("verdict", ["PASS", "FAIL", "INCOMPLETE"])
@pytest.mark.parametrize("section", ["found", "none", "failing"])
def test_the_verdict_is_the_same_with_and_without_the_warnings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                               verdict: str, section: str) -> None:
    second = seg(145, 80, 147, 80 if section != "none" else 81)
    pcb = snap_board(tmp_path, seg(140, 80, 145, 80), second)
    errors = [{"type": "clearance", "severity": "error", "description": "x", "items": []}] if verdict == "FAIL" else []

    def drc(board, **kw):
        return {"violations": errors, "unconnected_items": [], "ignored_checks": []}

    baseline = None if verdict == "INCOMPLETE" else verify_board.snapshot_rules(pcb, drc=drc)
    if section == "failing":
        def boom(*a):
            raise RecursionError("too deep")
        monkeypatch.setattr(tm, "_plan", boom)
        monkeypatch.setattr(footprint_page_form, "check_board", boom)
    result = verify_board.verify_board(pcb, parity="not_applicable", parity_reason="board only", baseline=baseline, drc=drc)
    with monkeypatch.context() as off:
        off.setattr(own_warnings, "KINDS", ())
        without = verify_board.verify_board(pcb, parity="not_applicable", parity_reason="board only", baseline=baseline, drc=drc)
    assert result["verdict"] == without["verdict"] == verdict, result["incomplete_reasons"]
    assert result["incomplete_reasons"] == without["incomplete_reasons"] and result["warnings"] == without["warnings"]
    own = result["boardproof_warnings"]
    if section == "failing":
        assert own["status"] == "not_read" and "count" not in own and all("places" not in r for r in own["kinds"]), own
    else:
        assert own["count"] == (1 if section == "found" else 0), own
        assert [p["at"] for p in own["kinds"][0]["places"]] == ([[145.0, 80.0]] if section == "found" else [])


def test_the_short_answer_keeps_the_number_and_the_first_places(demo: Path) -> None:
    pcb = _board(demo, *[_seg(n, (n, 1), (n + 1, 1)) for n in range(1, 10)])
    full = {"verdict": "PASS", "warnings": [], "boardproof_warnings": own_warnings.read(pcb)}
    short = verify_board.shape_for_display(full, detail=False)["boardproof_warnings"]
    assert short["count"] == 8 and len(short["kinds"][0]["places"]) == 5 and short["kinds"][0]["places_left_out"] == 3
    assert len(verify_board.shape_for_display(full, detail=True)["boardproof_warnings"]["kinds"][0]["places"]) == 8


def test_a_recorded_ladder_run_does_not_hold_the_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rung_runner, "_validate_gate_result", lambda raw: raw)
    graded = rung_runner._grade(lambda board: {"verdict": "PASS", "boardproof_warnings": {"count": 1}}, Path("b"))
    assert graded == {"verdict": "PASS"}


def test_the_finders_short_answer_stays_under_its_cap_with_many_joints(demo: Path) -> None:
    pcb = _board(demo, *[_seg(n, (n, 1), (n + 1, 1)) for n in range(1, 100)])
    full = find_track_end_misses(pcb, detail=True)
    short = finder_summary.view("find_track_end_misses", full, False)
    assert full["collinear_joints"]["count"] == 98 and finder_summary.size(full) > finder_summary.CAP_BYTES
    field = short["collinear_joints"]
    assert finder_summary.size(short) <= finder_summary.CAP_BYTES, finder_summary.size(short)
    assert field["count"] == 98 and field["places_left_out"] == 98 - len(field["places"]) > 0 and "left_out_note" in short


def test_an_unproven_joint_is_never_read_as_none_by_the_warnings(demo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (2, 1)), _seg(2, (2, 1), (3, 1)))
    monkeypatch.setattr(raw_geometry, "pads_cover", lambda *a: None)
    section = own_warnings.read(pcb)
    row = section["kinds"][0]
    assert section["status"] == "partly_read" and "count" not in section, section
    assert row["status"] == "partly_read" and "count" not in row and "places" not in row and row["reason"], row
    assert [p["at"] for p in row["unproven"]] == [[2.0, 1.0]]


def test_a_new_joint_with_a_locked_track_is_not_named_by_the_move_tool(demo: Path) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (2, 1), locked=True), _seg(2, (2, 1), (3, 1)), _seg(3, (2, 1), (2, 2)))
    proposal = te.propose_track_window_clear(pcb, [{"net": NET, "layer": "F.Cu", "x_min": 1.5, "y_min": 0.5, "x_max": 2.5,
                                                    "y_max": 2.5, "expected": 1}])
    assert proposal["collinear_joints"] == {"status": "complete", "count": 0, "places": [], "note": te.JOINTS_NOTE}, proposal
