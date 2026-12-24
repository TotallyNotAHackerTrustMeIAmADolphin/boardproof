"""Footprints that share one reference, or have none, in the placement tools (issue 568).

Every overlap is listed as its own entry, and ``which`` tells the namesakes apart by their place in the file
(``copy``), uuid and page position; the pairs are compared with kicad-cli's own courtyard findings."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import kicad_cli, placement_anchor, raw_geometry, write_layer
from tests.test_collision_sides import C, _chip, _moves, _tools
from tests.two_sided_board import board, courtyard, fp

SLOT = '(gr_rect (start {} {}) (end {} {}) (stroke (width 0.1) (type solid)) (fill no) (layer "Edge.Cuts") (uuid "{}"))'


def _nodes(path: str) -> list:
    return [n for n in write_layer.load(Path(path)).children if not n.is_atom and n.name == "footprint"]


def _with_uuids(path: str, *uuids: str) -> str:
    """Give the footprints, in file order, these uuids (KiCad keeps a uuid it reads)."""
    root = write_layer.load(Path(path))
    for node, uuid in zip([n for n in root.children if not n.is_atom and n.name == "footprint"], uuids, strict=True):
        for old in [c for c in node.children if not c.is_atom and c.name == "uuid"]:
            node.children.remove(old)
        node.children.append(write_layer.parse_string(f'(uuid "{uuid}")'))
    write_layer.save(root, Path(path))
    return path


def _uuid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def _kicad_positions(path: str) -> set[frozenset]:
    """The page positions of the two footprints of each courtyards_overlap finding."""
    kicad_cli.ensure_kicad_cli_on_path()
    return {frozenset((i["pos"]["x"], i["pos"]["y"]) for i in v["items"])
            for v in kicad_cli.run_drc(path)["violations"] if v["type"] == "courtyards_overlap"}


def _report(path: str, moved: str) -> dict:
    root = write_layer.load(Path(path))
    return placement_anchor.collision_report(root, root, {moved})


def _origin(path: str) -> tuple[float, float]:
    return placement_anchor.outline_rect(write_layer.load(Path(path)))[0].origin


@pytest.mark.parametrize("ref", ["R1", ""])
@pytest.mark.parametrize("uuids", [(1, 2, 3), (7, 7, 7)])
def test_an_overlap_of_two_namesakes_says_which_two_as_kicad_does(tmp_path, ref, uuids):
    path = _with_uuids(board(tmp_path / "b.kicad_pcb", _chip(ref, 130), _chip(ref, 170), _chip(ref, 132, 31)), *map(_uuid, uuids))
    report = _report(path, ref)
    assert report["collisions"] == [{"between": [ref, ref], "which": [
        {"reference": ref, "copy": 1, "copies": 3, "uuid": _uuid(uuids[0]), "at_page_mm": [130.0, 30.0]},
        {"reference": ref, "copy": 3, "copies": 3, "uuid": _uuid(uuids[2]), "at_page_mm": [132.0, 31.0]},
    ], "existed_before": True}], report
    ours = {frozenset(tuple(w["at_page_mm"]) for w in c["which"]) for c in report["collisions"]}
    if len(set(uuids)) == 3:
        assert ours == _kicad_positions(path)
    else:  # KiCad finds the overlap too, but looks its items up by uuid and names one of the namesakes twice
        (kicad,) = _kicad_positions(path)
        assert len(kicad) == 1


@pytest.mark.parametrize("ref", ["R1", ""])
def test_two_overlaps_with_two_namesakes_are_two_entries(tmp_path, ref):
    path = board(tmp_path / "b.kicad_pcb", _chip(ref, 127), _chip(ref, 135), _chip("Q1", 131))
    found = _report(path, "Q1")["collisions"]
    assert [[w["copy"] for w in c["which"]] for c in found] == [[1], [2]], found
    assert {frozenset(((131.0, 30.0), tuple(c["which"][0]["at_page_mm"]))) for c in found} == _kicad_positions(path)
    assert placement_anchor.collision_fields({"collisions": found}, False)["collisions_count"] == 2


def test_each_overlap_keeps_its_own_existed_before(tmp_path):
    r1 = [_chip("R1", 30), _chip("R1", 35)]
    found = _moves(tmp_path, [*r1, _chip("Q1", 38)], [*r1, _chip("Q1", 33)], "Q1")["collisions"]
    assert [(c["which"][0]["copy"], c["existed_before"]) for c in found] == [(1, False), (2, True)]


def test_two_stacked_footprints_with_one_uuid_are_still_a_pair(tmp_path):
    path = _with_uuids(board(tmp_path / "b.kicad_pcb", _chip("R1", 130), _chip("R1", 130)), _uuid(1), _uuid(1))
    assert [[w["copy"] for w in c["which"]] for c in _report(path, "R1")["collisions"]] == [[1, 2]]


def test_a_board_without_repeated_references_answers_as_before(tmp_path):
    path = board(tmp_path / "b.kicad_pcb", _chip("R1", 30), _chip("Q1", 32), _chip("", 34))
    assert _report(path, "Q1")["collisions"] == [
        {"between": ["Q1", "R1"], "existed_before": True}, {"between": ["", "Q1"], "existed_before": True}]


def test_an_unmeasured_namesake_counts_as_a_copy_and_is_told_apart(tmp_path):
    path = board(tmp_path / "b.kicad_pcb", fp("R1", "F", 70, 70), _chip("R1", 30), fp("R1", "F", 80, 80, courtyard("F", C), layer="In1.Cu"),
                 _chip("Q1", 32), fp("L1", "F", 90, 90))
    report = _report(path, "Q1")
    assert [(w["copy"], w["copies"]) for w in report["collisions"][0]["which"]] == [(2, 3)]
    assert report["collisions_not_measured"] == ["L1", "R1", "R1"]
    assert [(w["copy"], w["at_page_mm"]) for w in report["not_measured_which"]] == [(1, [70.0, 70.0]), (3, [80.0, 80.0])]


def test_planned_boxes_name_the_namesake_in_the_way(tmp_path):
    path = board(tmp_path / "b.kicad_pcb", _chip("R1", 30), _chip("R1", 60), _chip("Q1", 90))
    parts = placement_anchor.read_parts(write_layer.load(Path(path)))
    box = placement_anchor.shift(parts[2].box, -30.0, 0.0)
    (found,) = placement_anchor.collisions({"Q1": box}, parts)
    assert found["between"] == ["Q1", "R1"] and [w["copy"] for w in found["which"]] == [2]
    text = placement_anchor.pair_text(found)
    assert text.startswith("['Q1', 'R1']") and "R1 number 2 of 2" in text and "[60.0, 30.0]" in text


def test_parts_that_cannot_be_told_apart_are_refused_never_dropped(tmp_path):
    parts = [placement_anchor.replace(p, copy=1) for p in placement_anchor.read_parts(
        write_layer.load(Path(board(tmp_path / "b.kicad_pcb", _chip("R1", 30), _chip("R1", 31)))))]
    with pytest.raises(raw_geometry.RawGeometryError, match="R1"):
        placement_anchor.moved_collisions(parts, parts, {"R1"})


def _twins_board(tmp_path) -> tuple[str, tuple[float, float]]:
    path = board(tmp_path / "b.kicad_pcb", _chip("R1", 130, 80), _chip("R1", 150, 80), _chip("Q1", 130, 100), _chip("Q2", 150, 101))
    return path, _origin(path)


def test_edge_placement_works_beside_namesakes_and_names_the_one_in_the_way(tmp_path):
    path, (x0, _y0) = _twins_board(tmp_path)
    result = _tools()["place_footprints_at_edge"](path, [{"reference": "Q1", "edge": "bottom"}])
    assert result["status"] == "ok", result
    assert [raw_geometry.at_of(n, "")[:2] for n in _nodes(path)][:2] == [(130.0, 80.0), (150.0, 80.0)]
    path2 = board(tmp_path / "c.kicad_pcb", _chip("R1", 150, 80), _chip("R1", x0 + 3, 100), _chip("Q1", 150, 120))
    result = _tools()["place_footprints_at_edge"](path2, [{"reference": "Q1", "edge": "left", "along_mm": 100 - _y0}])
    assert result["code"] == "collision" and "R1 number 2 of 2" in result["problems"][0]["reason"], result


def test_autoplacement_of_other_parts_works_beside_namesakes(tmp_path):
    path, _ = _twins_board(tmp_path)
    tools = _tools()
    proposal = tools["propose_autoplacement"](path, ["Q1", "Q2"])
    assert proposal["status"] == "pending_confirmation", proposal
    assert tools["confirm_autoplacement"](proposal["revision_token"])["status"] == "confirmed"
    assert _kicad_positions(path) == set()


@pytest.mark.parametrize("copy", [0, 1])
def test_the_position_check_compares_each_namesake_with_itself(tmp_path, monkeypatch, copy):
    """A namesake that moved along is seen by the check of ``write_positions`` itself: the older guard is switched off."""
    path, _ = _twins_board(tmp_path)
    real, before = write_layer.save, Path(path).read_bytes()

    def corrupt(root, target, **kwargs):
        node = [n for n in root.children if not n.is_atom and n.name == "footprint"][copy]
        placement_anchor._set_at(node, 140.0, 80.0)
        return real(root, target, **kwargs)

    monkeypatch.setattr(placement_anchor, "_same_except", lambda *_args: None)
    monkeypatch.setattr(write_layer, "save", corrupt)
    with pytest.raises(placement_anchor.NotVerified) as caught:
        placement_anchor.write_positions(Path(path), {"Q1": (130.0, 110.0)})
    want = [130.0, 150.0][copy]
    assert caught.value.mismatches == [f"R1 is at [140.0, 80.0], intended [{want}, 80.0]"]
    assert Path(path).read_bytes() == before


def _locked_twins(tmp_path, locked: int) -> str:
    path, _ = _twins_board(tmp_path)
    root = write_layer.load(Path(path))
    placement_anchor.set_locked([n for n in root.children if not n.is_atom and n.name == "footprint"][locked], True)
    write_layer.save(root, Path(path))
    return path


def test_a_lock_on_a_later_namesake_does_not_hold_the_one_that_moves(tmp_path):
    path = _locked_twins(tmp_path, 1)
    x0, y0 = _origin(path)
    placed = _tools()["place_footprints"](path, [{"reference": "R1", "x": 132.3 - x0, "y": 80 - y0}])
    assert placed["status"] == "ok" and placed["moved_count"] == 1, placed
    snapped = _tools()["snap_footprints_to_grid"](path, ["R1"], grid_mm=1.0)
    assert snapped["moved_count"] == 1 and snapped["locked_skipped"] == [], snapped
    first, second = [raw_geometry.at_of(n, "")[:2] for n in _nodes(path)][:2]
    assert first != (130.0, 80.0) and second == (150.0, 80.0)


def test_a_locked_first_namesake_stays_and_the_reason_can_be_followed(tmp_path):
    path = _locked_twins(tmp_path, 0)
    x0, y0 = _origin(path)
    before = Path(path).read_bytes()
    (error,) = _tools()["place_footprints"](path, [{"reference": "R1", "x": 140 - x0, "y": 80 - y0}])["errors"]
    assert error["code"] == "locked_footprint" and "first of 2 footprints" in error["reason"], error
    assert "lock_footprints refuses" in error["reason"]
    assert _tools()["lock_footprints"](path, ["R1"], locked=False)["code"] == "ambiguous_reference"
    assert _tools()["snap_footprints_to_grid"](path, ["R1"], grid_mm=0.7)["locked_skipped"] == ["R1"]
    assert Path(path).read_bytes() == before


def test_a_pair_that_overlaps_on_both_sides_is_one_entry_and_two_kicad_findings(tmp_path):
    both = (courtyard("F", C), courtyard("B", C))
    path = board(tmp_path / "b.kicad_pcb", fp("R1", "F", 130, 80, *both), fp("R1", "F", 132, 81, *both))
    kicad_cli.ensure_kicad_cli_on_path()
    assert [v["type"] for v in kicad_cli.run_drc(path)["violations"]].count("courtyards_overlap") == 2
    assert len(_report(path, "R1")["collisions"]) == 1


REFUSING = {
    "align_footprints": lambda t, path: t(path, ["R1", "Q1", "Q2"], axis="y", edge="center"),
    "distribute_footprints": lambda t, path: t(path, ["R1", "Q1", "Q2"], axis="x"),
    "pack_footprints_densely": lambda t, path: t(path, ["R1", "Q1", "Q2"]),
    "place_footprints_at_edge": lambda t, path: t(path, [{"reference": "R1", "edge": "left"}]),
    "lock_footprints": lambda t, path: t(path, ["R1"]),
    "propose_autoplacement": lambda t, path: t(path, ["R1", "Q1"]),
}


@pytest.mark.parametrize("tool", REFUSING)
def test_a_shared_reference_is_refused_where_one_footprint_must_be_meant(tmp_path, tool):
    """Align, distribute and pack measured the last namesake and moved the first one."""
    path, _ = _twins_board(tmp_path)
    before = Path(path).read_bytes()
    result = REFUSING[tool](_tools()[tool], path)
    assert result["status"] == "error" and result["code"] == "ambiguous_reference", result
    assert "R1" in str(result) and Path(path).read_bytes() == before


def test_the_skill_names_exactly_the_tools_that_refuse():
    text = (Path(__file__).parents[1] / ".claude/skills/kicad-pcb/SKILL.md").read_text(encoding="utf-8")
    sentence = text.split("move the first copy; ")[1].split(" refuse a shared reference")[0]
    assert set(sentence.split("`")[1::2]) == set(REFUSING)


@pytest.mark.parametrize("second", [_chip("R1", 170, 120), fp("R1", "F", 170, 120)])
def test_a_namesake_moved_into_a_slot_is_refused(tmp_path, second):
    """place_footprints moves the first namesake; the slot check left a shared reference out without a word."""
    path = board(tmp_path / "b.kicad_pcb", _chip("R1", 130, 80), second, _chip("Q1", 130, 100))
    root = write_layer.load(Path(path))
    root.children.append(write_layer.parse_string(SLOT.format(150, 90, 155, 95, _uuid(99))))
    write_layer.save(root, Path(path))
    x0, y0 = _origin(path)
    before = Path(path).read_bytes()
    result = _tools()["place_footprints"](path, [{"reference": "R1", "x": 152 - x0, "y": 92 - y0}])
    assert result["status"] == "error" and result["code"] == "in_cutout", result
    assert Path(path).read_bytes() == before
    assert _tools()["place_footprints"](path, [{"reference": "R1", "x": 130 - x0, "y": 120 - y0}])["status"] == "ok"


def test_the_note_explains_which():
    note = placement_anchor.COLLISION_NOTE
    for word in ("which", "copy", "uuid", "at_page_mm", "not_measured_which"):
        assert word in note
