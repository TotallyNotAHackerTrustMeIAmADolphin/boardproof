"""place_footprints and place_footprints_at_edge refuse what a spec asks and the tool would not do (issue 559, problem 1)."""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from tests import test_placement_toolset
from tests.test_placement_toolset import _build_and_get_fns
from tests.two_sided_board import board, courtyard, fp, smd
from tests._refusal_table import RefusalTable

C = (-3.0, -3.0, 3.0, 3.0)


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


def test_every_bad_spec_is_listed(two):
    result = _refused(two, [{**GOOD, "side": "bottom"}, GOOD | {"reference": "R2", "flip": True}], "invalid_spec", "side 'bottom'", "'flip'")
    assert result["errors_count"] == 2


@pytest.mark.parametrize("library_id", ["Other:R1"])
def test_another_library_id_on_an_existing_footprint_is_refused(two, library_id):
    _refused(two, [{**GOOD, "library_id": library_id}], "library_id_differs", library_id, "Test:R1")


@pytest.mark.parametrize("new", [True])
def test_a_value_or_library_id_that_is_no_text_is_refused_never_dropped(two, chip_footprint, new):
    """A 0 ohm part given as the number 0 was added with an empty value and status ok. One board for the
    whole table: no case writes anything (issue 618)."""
    spec = {"reference": "R9", "library_id": str(chip_footprint), "x": 40.0, "y": 40.0} if new else GOOD
    with RefusalTable(two.parent) as table:
        for key in ("value", "library_id"):
            for given in (0, 10, 0.0, False, []):
                with table.case((key, given)):
                    _refused(two, [{**spec, key: given}], "invalid_spec", key, repr(given), "text")


def test_the_same_batch_can_be_sent_twice(two, chip_footprint):
    specs = [{"reference": "R9", "library_id": str(chip_footprint), "x": 40.0, "y": 40.0, "layer": "F.Cu", "value": "10k"}]
    first, second = _place(two, specs), _place(two, specs)
    assert first["status"] == "ok" and first["placed_count"] == 1, first
    assert second["status"] == "ok" and second["moved_count"] == 1, second
