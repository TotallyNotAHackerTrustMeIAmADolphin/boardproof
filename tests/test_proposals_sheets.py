"""Issue 829: a proposal refuses, by the sheet's name, what its confirm would refuse for a sheet.

The project is KiCad's ``complex_hierarchy`` demo (root plus ``ampli_ht.kicad_sch``), given a label that sits on no pin and a
field ``Probe`` to rename, so that every proposal answers ``ok`` with a token on the whole project (the control). The label
stubs have nothing to move there: their proposal still refuses a project it cannot prove whole.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import assembly_variants, kicad_cli, label_stubs, project_rename, write_layer
from boardproof.toolsets import schematic
from tests import test_whole_sheets as ws

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

root = ws.root  # the fixture
REF = "P102"
DNP = [{"name": "V1", "symbols": [{"reference": REF, "dnp": True}]}]
FIELD = [{"name": "V1", "symbols": [{"reference": REF, "fields": {"Probe": "2"}}]}]


@pytest.fixture
def tools(root):
    tools = ws._tools(schematic)
    added = tools["set_properties"](str(root), [{"reference": REF, "set": {"Probe": "1"}}])
    assert added["ok"], added
    return tools


def _unloadable(root: Path) -> None:
    ws._unknown_token(root.parent / ws.CHILD)


def _top_missing(root: Path) -> None:
    ws._top_sheets(root, root.name, "gone.kicad_sch")


BROKEN = [(_unloadable, ws.CHILD), (_top_missing, "gone.kicad_sch")]

PROPOSALS = {
    "variants": lambda t, r: t["propose_assembly_variants"](str(r), DNP),
    "variants_field": lambda t, r: t["propose_assembly_variants"](str(r), FIELD),
    "rename_property": lambda t, r: t["propose_rename_property"](str(r), "Probe", "Probe2"),
    "label_stubs": lambda t, r: t["propose_label_stubs"](str(r)),
    "rename_project": lambda t, r: t["propose_rename_project"](str(r.parent), "renamed"),
}


def _files(root: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in root.parent.iterdir() if p.is_file() and p.suffix != ".kicad_prl"}


def _refused(result: dict, name: str) -> None:
    assert (result["ok"], result.get("code")) == (False, "sheet_tree_incomplete"), result
    assert name in result["reason"] and "kicad-cli failed" not in result["reason"], result
    assert not result.get("revision_token") and "sheet_problems" in result, result


@pytest.mark.parametrize("proposal", PROPOSALS)
def test_the_whole_project_is_proposed_as_before(root, tools, proposal):
    result = PROPOSALS[proposal](tools, root)
    assert result["ok"], result


@pytest.mark.parametrize(("broken", "name"), BROKEN)
@pytest.mark.parametrize("proposal", ["variants", "variants_field", "rename_property", "label_stubs"])
def test_a_proposal_refuses_by_the_sheets_name(root, tools, broken, name, proposal):
    broken(root)
    before = _files(root)
    _refused(PROPOSALS[proposal](tools, root), name)
    assert _files(root) == before


def test_the_project_rename_refuses_an_unloadable_sheet_by_the_same_code(root, tools):
    _unloadable(root)
    _refused(PROPOSALS["rename_project"](tools, root), ws.CHILD)


def test_the_title_block_refuses_an_unloadable_sheet_by_the_same_code(root, tools):
    _unloadable(root)
    before = _files(root)
    _refused(tools["set_title_block"](str(root), [{"sheet": root.name, "title": "T"}]), ws.CHILD)
    assert _files(root) == before


@pytest.mark.parametrize(("proposal", "confirm"), [
    ("variants", "confirm_assembly_variants"), ("rename_property", "confirm_rename_property"), ("rename_project", "confirm_rename_project"),
])
def test_the_confirm_asks_the_question_before_anything_is_written(root, tools, monkeypatch, proposal, confirm):
    token = PROPOSALS[proposal](tools, root)["revision_token"]

    def refuses(*_args, **_kwargs):
        raise kicad_cli.SheetsNotWholeError("sheets not whole: kicad-cli was not run: the-sheet.kicad_sch")

    monkeypatch.setattr(kicad_cli, "require_whole_sheets", refuses)
    before = _files(root)
    where = str(root.parent) if proposal == "rename_project" else str(root)
    _refused(tools[confirm](where, token), "the-sheet.kicad_sch")
    assert _files(root) == before


def test_the_confirm_of_the_label_stubs_asks_the_question(root, tools, monkeypatch):
    pins, _bodies, _unread = label_stubs.read_parts(write_layer.load(root))
    point = next(p for p in pins if p.kind == "symbol").point
    added = tools["add_labels"](str(root), [{"kind": "label", "text": "PROBE", "x": point[0], "y": point[1], "stub": False}])
    assert added.get("written"), added
    token = PROPOSALS["label_stubs"](tools, root)["revision_token"]
    assert token

    def refuses(*_args, **_kwargs):
        raise kicad_cli.SheetsNotWholeError("sheets not whole: kicad-cli was not run: the-sheet.kicad_sch")

    monkeypatch.setattr(kicad_cli, "require_whole_sheets", refuses)
    before = _files(root)
    _refused(tools["confirm_label_stubs"](str(root), token), "the-sheet.kicad_sch")
    assert _files(root) == before


def test_a_refusal_of_the_question_keeps_its_code_and_text_in_the_project_rename(root, tools, monkeypatch):
    def refuses(*_args, **_kwargs):
        raise kicad_cli.SheetsNotWholeError("sheets not whole: kicad-cli was not run: the-sheet.kicad_sch")

    monkeypatch.setattr(kicad_cli, "run_erc", refuses)
    result = project_rename.propose_rename_project(str(root.parent), "renamed")
    assert (result["ok"], result["code"], result["written"]) == (False, "sheet_tree_incomplete", False), result
    assert "the-sheet.kicad_sch" in result["reason"] and "kicad-cli failed" not in result["reason"], result


def test_a_refusal_of_the_question_keeps_its_code_and_text_in_the_variants_bom(root, tmp_path, monkeypatch):
    def refuses(*_args, **_kwargs):
        raise kicad_cli.SheetsNotWholeError("sheets not whole: kicad-cli was not run: the-sheet.kicad_sch")

    monkeypatch.setattr(kicad_cli, "require_whole_sheets", refuses)
    with pytest.raises(assembly_variants.SheetAuthoringError, match="the-sheet.kicad_sch") as raised:
        assembly_variants._bom(root, None, [], tmp_path)
    assert raised.value.code == "sheet_tree_incomplete"


def test_dnp_on_further_top_level_sheets_is_refused_by_the_proposal(root, tools):
    """The confirm's copy for kicad-cli's BOM does not hold a further top-level sheet, so it would refuse."""
    ws._other_top_sheet(root)
    before = _files(root)
    result = PROPOSALS["variants"](tools, root)
    assert (result["ok"], result["code"]) == (False, "sheet_tree_incomplete") and "other.kicad_sch" in result["reason"], result
    assert not result.get("revision_token"), result
    assert _files(root) == before
    assert PROPOSALS["variants_field"](tools, root)["ok"]  # nothing is read from that copy
