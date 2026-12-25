"""Footprints that share one reference, or have none, in the placement tools (issue 568).

Every overlap is listed as its own entry, and ``which`` tells the namesakes apart by their place in the file
(``copy``), uuid and page position; the pairs are compared with kicad-cli's own courtyard findings."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import kicad_cli, placement_anchor, raw_geometry, write_layer
from tests._table import pick
from tests.test_collision_sides import _chip, _tools
from tests.two_sided_board import board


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


@pytest.mark.parametrize("ref", [""])
@pytest.mark.parametrize("uuids", [(1, 2, 3)])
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


def test_parts_that_cannot_be_told_apart_are_refused_never_dropped(tmp_path):
    parts = [placement_anchor.replace(p, copy=1) for p in placement_anchor.read_parts(
        write_layer.load(Path(board(tmp_path / "b.kicad_pcb", _chip("R1", 30), _chip("R1", 31)))))]
    with pytest.raises(raw_geometry.RawGeometryError, match="R1"):
        placement_anchor.moved_collisions(parts, parts, {"R1"})


def _twins_board(tmp_path) -> tuple[str, tuple[float, float]]:
    path = board(tmp_path / "b.kicad_pcb", _chip("R1", 130, 80), _chip("R1", 150, 80), _chip("Q1", 130, 100), _chip("Q2", 150, 101))
    return path, _origin(path)


def _locked_twins(tmp_path, locked: int) -> str:
    path, _ = _twins_board(tmp_path)
    root = write_layer.load(Path(path))
    placement_anchor.set_locked([n for n in root.children if not n.is_atom and n.name == "footprint"][locked], True)
    write_layer.save(root, Path(path))
    return path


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


REFUSING = {
    "align_footprints": lambda t, path: t(path, ["R1", "Q1", "Q2"], axis="y", edge="center"),
    "distribute_footprints": lambda t, path: t(path, ["R1", "Q1", "Q2"], axis="x"),
    "pack_footprints_densely": lambda t, path: t(path, ["R1", "Q1", "Q2"]),
    "place_footprints_at_edge": lambda t, path: t(path, [{"reference": "R1", "edge": "left"}]),
    "lock_footprints": lambda t, path: t(path, ["R1"]),
    "propose_autoplacement": lambda t, path: t(path, ["R1", "Q1"]),
}


@pytest.mark.parametrize("tool", pick(REFUSING, 2))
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


def test_the_note_explains_which():
    note = placement_anchor.COLLISION_NOTE
    for word in ("which", "copy", "uuid", "at_page_mm", "not_measured_which"):
        assert word in note
