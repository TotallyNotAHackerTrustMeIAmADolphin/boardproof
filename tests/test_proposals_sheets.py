"""Issue 829: a proposal refuses, by the sheet's name, what its confirm would refuse for a sheet.

The project is KiCad's ``complex_hierarchy`` demo (root plus ``ampli_ht.kicad_sch``), given a label that sits on no pin and a
field ``Probe`` to rename, so that every proposal answers ``ok`` with a token on the whole project (the control). The label
stubs have nothing to move there: their proposal still refuses a project it cannot prove whole.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp

from boardproof import assembly_variants, kicad_cli, label_stubs, project_rename, sheet_authoring, write_layer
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


def _no_kicad_cli(monkeypatch):
    def fails(*_args, **_kwargs):
        raise write_layer.WriteLayerError("kicad_cli_unavailable", "kicad-cli was not found")

    monkeypatch.setattr(write_layer, "parse_check", fails)


def _timeout(monkeypatch):
    def fails(*_args, **_kwargs):
        try:
            raise subprocess.TimeoutExpired("kicad-cli", 1)
        except subprocess.TimeoutExpired as exc:
            raise write_layer.WriteLayerError("parse_check_failed", "kicad-cli sch upgrade did not finish within 1 s") from exc

    monkeypatch.setattr(write_layer, "parse_check", fails)


@pytest.mark.parametrize("fault", [_no_kicad_cli, _timeout])
@pytest.mark.parametrize("proposal", ["variants_field", "rename_property", "label_stubs", "rename_project"])
def test_no_answer_from_kicad_cli_is_not_told_as_a_missing_sheet(root, tools, monkeypatch, fault, proposal):
    fault(monkeypatch)
    before = _files(root)
    result = PROPOSALS[proposal](tools, root)
    assert (result["ok"], result["code"]) == (False, "kicad_cli_failed"), result
    assert not result.get("revision_token") and "no answer" in result["reason"], result
    assert "leaves out" not in result["reason"] and "put it back" not in result["reason"], result
    assert _files(root) == before


@pytest.mark.parametrize(("broken", "name"), BROKEN)
def test_the_refusal_says_the_way_out(root, tools, broken, name):
    broken(root)
    reason = PROPOSALS["rename_property"](tools, root)["reason"]
    assert name in reason and "Repair that sheet or put it back" in reason, reason


def test_a_later_question_without_an_answer_is_no_missing_sheet_either(root, tmp_path, monkeypatch):
    def refuses(*_args, **_kwargs):
        error = kicad_cli.SheetsNotWholeError("sheets not checked: no answer")
        error.no_answer = True
        raise error

    assert sheet_authoring.kicad_cli_refusal(_error(refuses), root)["code"] == "kicad_cli_failed"
    monkeypatch.setattr(kicad_cli, "run_erc", refuses)
    assert project_rename.propose_rename_project(str(root.parent), "renamed")["code"] == "kicad_cli_failed"
    monkeypatch.setattr(kicad_cli, "require_whole_sheets", refuses)
    with pytest.raises(assembly_variants.SheetAuthoringError) as raised:
        assembly_variants._bom(root, None, [], tmp_path)
    assert raised.value.code == "write_not_verified"


def _error(raises) -> Exception:
    try:
        raises()
    except kicad_cli.KicadCliError as exc:
        return exc


@pytest.mark.parametrize("error", [OSError("stand-in"), write_layer.WriteLayerError("verify_failed", "stand-in")])
def test_a_scratch_copy_that_cannot_be_written_is_a_refusal_not_an_exception(root, tools, monkeypatch, error):
    def fails(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(sheet_authoring, "_copy_project", fails)
    result = PROPOSALS["rename_property"](tools, root)
    assert result["ok"] is False and result["code"] == getattr(error, "code", "copy_failed"), result
    assert "stand-in" in result["reason"] and not result.get("revision_token"), result


def _leaving_and_back(root: Path) -> None:
    tree = write_layer.load(root)
    for node in tree.find_children("sheet"):
        file = next(p for p in node.find_children("property") if p.get_string(0) == "Sheetfile")
        write_layer.set_string(file, 1, f"../{root.parent.name}/{ws.CHILD}")
    write_layer.save(tree, root)


@pytest.mark.parametrize("proposal", ["variants", "variants_field"])
def test_what_the_confirm_writes_is_not_refused(root, tools, proposal):
    """The variants' confirm makes no scratch copy of the project, so what only such a copy refuses is no refusal."""
    _leaving_and_back(root)
    result = PROPOSALS[proposal](tools, root)
    assert result["ok"], result
    assert tools["confirm_assembly_variants"](str(root), result["revision_token"])["written"]


def test_label_stubs_with_nothing_to_move_need_no_copy(root, tools):
    _leaving_and_back(root)
    assert PROPOSALS["label_stubs"](tools, root)["ok"]


def _sheets_out_of_the_bom(root: Path) -> None:
    tree = write_layer.load(root)
    for node in tree.find_children("sheet"):
        node.children[node.children.index(node.find_children("in_bom")[0])] = SExp.list("in_bom", write_layer.symbol("no"))
    write_layer.save(tree, root)


def test_a_sheet_that_does_not_hold_the_part_keeps_nothing_out(root, tools):
    ws._other_top_sheet(root)
    _sheets_out_of_the_bom(root)
    result = PROPOSALS["variants_field"](tools, root)
    assert result["ok"], result


def test_a_part_kept_out_of_the_bom_beside_further_top_sheets_is_refused(root, tools):
    flagged = tools["set_symbol_flags"](str(root), [{"reference": REF, "in_bom": False}])
    assert flagged.get("written"), flagged
    ws._other_top_sheet(root)
    result = PROPOSALS["variants_field"](tools, root)
    assert result["ok"] is False and "other.kicad_sch" in result["reason"], result


def test_a_part_below_a_sheet_kept_out_of_the_bom_is_refused_too(root, tools):
    child = write_layer.load(root.parent / ws.CHILD)
    symbol = next(s for s in child.find_children("symbol") if any(
        p.get_string(0) == "Reference" and p.get_string(1).startswith("R") for p in s.find_children("property")))
    path = symbol.find_children("instances")[0].find_children("project")[0].find_children("path")[0]
    ref = path.find_children("reference")[0].get_string(0)
    value = next(p.get_string(1) for p in symbol.find_children("property") if p.get_string(0) == "Value")
    ws._other_top_sheet(root)
    _sheets_out_of_the_bom(root)
    result = tools["propose_assembly_variants"](str(root), [{"name": "V1", "symbols": [{"reference": ref, "fields": {"Value": value + "x"}}]}])
    assert result["ok"] is False and "other.kicad_sch" in result["reason"], result


@pytest.mark.parametrize("error", [PermissionError("denied"), RuntimeError("anything else")])
def test_whatever_is_not_an_answer_of_kicad_is_not_told_as_a_sheet(root, tools, monkeypatch, error):
    def fails(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(write_layer, "parse_check", fails)
    result = PROPOSALS["rename_property"](tools, root)
    assert (result["ok"], result["code"]) == (False, "kicad_cli_failed"), result
    assert "no answer" in result["reason"] and "put it back" not in result["reason"], result


def _out_in_variant(node, path: str | None = None) -> None:
    """``(in_bom no)`` for the variant V1 on the instance path of a symbol or sheet symbol."""
    uses = node.find_children("instances")[0].find_children("project")[0].find_children("path")
    use = next(u for u in uses if path is None or u.get_string(0) == path)
    use.children.append(SExp.list("variant", SExp.list("name", write_layer.string("V1")), SExp.list("in_bom", write_layer.symbol("no"))))


def test_a_part_kept_out_by_its_variant_is_refused(root, tools):
    tree = write_layer.load(root)
    symbol = next(s for s in tree.find_children("symbol")
                  if any(p.get_string(0) == "Reference" and p.get_string(1) == REF for p in s.find_children("property")))
    _out_in_variant(symbol)
    write_layer.save(tree, root)
    ws._other_top_sheet(root)
    result = PROPOSALS["variants_field"](tools, root)
    assert result["ok"] is False and "other.kicad_sch" in result["reason"], result


def test_a_part_below_a_sheet_kept_out_by_its_variant_is_refused(root, tools):
    child = write_layer.load(root.parent / ws.CHILD)
    symbol = next(s for s in child.find_children("symbol") if any(
        p.get_string(0) == "Reference" and p.get_string(1).startswith("R") for p in s.find_children("property")))
    use = symbol.find_children("instances")[0].find_children("project")[0].find_children("path")[0]
    ref = use.find_children("reference")[0].get_string(0)
    above, _, sheet_uuid = use.get_string(0).rpartition("/")
    tree = write_layer.load(root)
    sheet = next(s for s in tree.find_children("sheet") if s.find_children("uuid")[0].get_string(0) == sheet_uuid)
    _out_in_variant(sheet, above)
    write_layer.save(tree, root)
    ws._other_top_sheet(root)
    value = next(p.get_string(1) for p in symbol.find_children("property") if p.get_string(0) == "Value")
    result = tools["propose_assembly_variants"](str(root), [{"name": "V1", "symbols": [{"reference": ref, "fields": {"Value": value + "x"}}]}])
    assert result["ok"] is False and "other.kicad_sch" in result["reason"], result


def test_a_property_rename_that_compares_nothing_needs_no_copy(root, tools):
    """No source of a net class: the confirm makes no scratch copy, so what only such a copy refuses is no refusal."""
    project = root.with_suffix(".kicad_pro")
    data = json.loads(project.read_text(encoding="utf-8"))
    data["net_settings"] = {"classes": [c for c in data["net_settings"]["classes"] if c["name"] == "Default"]}
    write_layer.save_project(data, project)
    root.with_suffix(".kicad_dru").unlink(missing_ok=True)
    _leaving_and_back(root)
    result = PROPOSALS["rename_property"](tools, root)
    assert result["ok"], result
    assert tools["confirm_rename_property"](str(root), result["revision_token"])["written"]
