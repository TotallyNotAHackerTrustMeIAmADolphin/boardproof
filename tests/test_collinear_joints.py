"""Issue 780: the joints that split a straight track are named by the tools that leave them and by find_track_end_misses.

Synthetic tracks on a copy of the KiCad demo pic_programmer, as tests/test_track_merge.py builds them.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import raw_geometry, track_edit as te, track_end_snaps, track_merge as tm, via_edit, write_layer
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
