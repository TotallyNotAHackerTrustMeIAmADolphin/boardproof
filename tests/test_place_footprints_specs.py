"""place_footprints and place_footprints_at_edge refuse what a spec asks and the tool would not do (issue 559, problem 1)."""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import placement_anchor, write_layer
from boardproof.toolsets import placement as placement_toolset
from tests import test_placement_toolset
from tests.test_placement_toolset import _build_and_get_fns
from tests.two_sided_board import board, courtyard, fp, smd
from tests._refusal_table import RefusalTable

C = (-3.0, -3.0, 3.0, 3.0)
KEYS = ["layer", "library_id", "reference", "rotation", "side", "value", "x", "y"]


@pytest.fixture
def chip_footprint(tmp_path) -> Path:
    return test_placement_toolset.chip_footprint.__wrapped__(tmp_path)


@pytest.fixture
def two(tmp_path) -> Path:
    """R1 on the front, R2 on the back."""
    return Path(board(tmp_path / "two.kicad_pcb", fp("R1", "F", 130, 100, courtyard("F", C), smd(0, 0)),
                      fp("R2", "B", 150, 100, courtyard("B", C), smd(0, 0, side="B"))))


def _place(path: Path, specs: list, tool: str = "place_footprints") -> dict:
    return _build_and_get_fns(MCPServer("test"))[tool](str(path), specs)


def _refused(path: Path, specs: list, code: str, *words: str, tool: str = "place_footprints") -> dict:
    before = path.read_bytes()
    result = _place(path, specs, tool)
    assert result["status"] == "error" and result["code"] == code, result
    assert path.read_bytes() == before
    text = result["reason"] + str(result.get("errors", result.get("problems")))
    for word in words:
        assert word in text, (word, text)
    assert "moved" not in result and "placed" not in result
    return result


GOOD = {"reference": "R1", "x": 20.0, "y": 20.0}


@pytest.mark.parametrize("key, value", [("mounted", "bottom"), ("Layer", "B.Cu"), ("angle", 90), ("locked", None)])
def test_an_unknown_key_is_refused_by_name_and_nothing_is_written(two, key, value):
    result = _refused(two, [GOOD, {"reference": "R2", "x": 40.0, "y": 40.0, key: value}], "invalid_spec", f"'{key}'", *KEYS)
    assert "specs[1]" in result["reason"] and result["errors_count"] == 1


def test_every_bad_spec_is_listed(two):
    result = _refused(two, [{**GOOD, "side": "bottom"}, GOOD | {"reference": "R2", "flip": True}], "invalid_spec", "side 'bottom'", "'flip'")
    assert result["errors_count"] == 2


def test_a_spec_that_is_no_object_is_refused(two):
    _refused(two, [GOOD, "R2"], "invalid_spec", "specs[1]")


@pytest.mark.parametrize("ref", [5, True, ["R1"]])
def test_a_reference_that_is_no_text_is_refused_by_name(two, ref):
    _refused(two, [GOOD, {"reference": ref, "x": 30.0, "y": 30.0}], "invalid_spec", "specs[1]", "reference", repr(ref), "text")


def test_a_reference_named_twice_is_refused(two):
    _refused(two, [GOOD, GOOD | {"x": 30.0}], "duplicate_reference", "R1")


@pytest.mark.parametrize("ref, layer", [("R1", "B.Cu"), ("R2", "F.Cu")])
def test_the_other_side_is_refused_for_an_existing_footprint(two, ref, layer):
    _refused(two, [{"reference": ref, "x": 20.0, "y": 20.0, "layer": layer}], "footprint_on_other_side",
             ref, layer, "a layer alone does not move a footprint to the other side", "side")


@pytest.mark.parametrize("ref, layer", [("R1", "F.Cu"), ("R2", "B.Cu"), ("R2", None)])
def test_the_side_it_is_on_is_accepted(two, ref, layer):
    result = _place(two, [{"reference": ref, "x": 20.0, "y": 20.0, "layer": layer}])
    assert result["status"] == "ok" and result["moved_count"] == 1, result


@pytest.mark.parametrize("layer", ["bottom", "In1.Cu", "F.SilkS", 1])
def test_a_layer_that_is_no_board_side_is_refused(two, layer):
    _refused(two, [{**GOOD, "layer": layer}], "invalid_spec", "F.Cu", "B.Cu", repr(layer))


def test_a_layer_is_refused_when_the_footprints_own_side_cannot_be_read(tmp_path):
    path = Path(board(tmp_path / "b.kicad_pcb", fp("R1", "F", 130, 100, courtyard("F", C), smd(0, 0), layer="In1.Cu")))
    _refused(path, [{**GOOD, "layer": "F.Cu"}], "footprint_on_other_side", "In1.Cu")


@pytest.mark.parametrize("library_id", ["Other:R1", "Test:R2", "R2"])
def test_another_library_id_on_an_existing_footprint_is_refused(two, library_id):
    _refused(two, [{**GOOD, "library_id": library_id}], "library_id_differs", library_id, "Test:R1")


@pytest.mark.parametrize("library_id", ["Test:R1", "R1", None, ""])
def test_its_own_library_id_is_accepted(two, library_id):
    assert _place(two, [{**GOOD, "library_id": library_id}])["status"] == "ok"


def test_another_value_on_an_existing_footprint_is_refused_and_its_own_accepted(two):
    _refused(two, [{**GOOD, "value": "10k"}], "value_differs", "'10k'", "'v'")
    _refused(two, [{**GOOD, "value": ""}], "value_differs", "''", "'v'")
    assert _place(two, [{**GOOD, "value": "v"}])["status"] == "ok"
    assert _place(two, [{**GOOD, "value": None}])["status"] == "ok"


@pytest.mark.parametrize("new", [False, True])
def test_a_value_or_library_id_that_is_no_text_is_refused_never_dropped(two, chip_footprint, new):
    """A 0 ohm part given as the number 0 was added with an empty value and status ok. One board for the
    whole table: no case writes anything (issue 618)."""
    spec = {"reference": "R9", "library_id": str(chip_footprint), "x": 40.0, "y": 40.0} if new else GOOD
    with RefusalTable(two.parent) as table:
        for key in ("value", "library_id"):
            for given in (0, 10, 0.0, False, []):
                with table.case((key, given)):
                    _refused(two, [{**spec, key: given}], "invalid_spec", key, repr(given), "text")


def test_a_batch_with_an_empty_value_can_be_sent_twice(two, chip_footprint):
    specs = [{"reference": "R9", "library_id": str(chip_footprint), "x": 40.0, "y": 40.0, "value": ""}]
    assert _place(two, specs)["placed_count"] == 1 and _place(two, specs)["moved_count"] == 1


def test_the_same_batch_can_be_sent_twice(two, chip_footprint):
    specs = [{"reference": "R9", "library_id": str(chip_footprint), "x": 40.0, "y": 40.0, "layer": "F.Cu", "value": "10k"}]
    first, second = _place(two, specs), _place(two, specs)
    assert first["status"] == "ok" and first["placed_count"] == 1, first
    assert second["status"] == "ok" and second["moved_count"] == 1, second


def test_a_new_footprint_on_the_back_is_refused(two, chip_footprint):
    spec = {"reference": "R9", "library_id": str(chip_footprint), "x": 40.0, "y": 40.0, "layer": "B.Cu"}
    _refused(two, [GOOD, spec], "back_side_add_unsupported", "R9", "front")


def test_the_library_add_on_the_back_leaves_every_item_on_the_front(tmp_path, chip_footprint):
    """Why the tool refuses it: goes red when kicad_tools learns to mirror (then lift the refusal, issue 563)."""
    from kicad_tools.schema import PCB

    pcb = PCB.create(width=50.0, height=50.0)
    pcb.add_footprint_from_file(chip_footprint, "R9", 20.0, 20.0, layer="B.Cu")
    path = tmp_path / "back.kicad_pcb"
    write_layer.save_pcb(pcb, path)
    node = placement_anchor.read_parts(write_layer.load(path))[0].node
    assert node.find("layer").values[0] == "B.Cu"
    pads = [c for c in node.children if not c.is_atom and c.name == "pad"]
    assert pads and all("F.Cu" in p.find("layers").values and "B.Cu" not in p.find("layers").values for p in pads)


def test_the_edge_tool_refuses_an_unknown_key(two):
    result = _refused(two, [{"reference": "R1", "edge": "left", "rotation": 90}], "invalid_spec", "'rotation'",
                      "along_mm", "offset_mm", tool="place_footprints_at_edge")
    assert result["problems"][0]["reference"] == "R1"


def test_the_descriptions_state_the_refusals():
    mcp = MCPServer("test")
    placement_toolset.build(mcp)
    texts = {t.name: t.description for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]
    for key in KEYS:
        assert key in texts["place_footprints"]
    assert "unknown key" in texts["place_footprints"] and "other side" in texts["place_footprints"]
    assert "unknown key" in texts["place_footprints_at_edge"]
