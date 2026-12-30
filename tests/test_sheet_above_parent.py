"""add_sheet_symbols with a child sheet above the folder of its parent sheet (issue 599), with real kicad-cli.

Reproduction: ``hw/mid.kicad_sch`` is a sheet of the project and ``shared.kicad_sch`` lies beside the root sheet;
``../shared.kicad_sch`` raised ``ValueError: ... is not in the subpath of ...`` instead of an answer.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_authoring, sheet_tree, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests.rename_fixture import tools as make_tools


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


def _spec(file: str, name: str, pin: str = "A") -> dict:
    return {"file": file, "name": name, "x": 101.6, "y": 50.8, "pins": [{"name": pin, "direction": "input"}]}


def _resistor(sheet: Path, ref: str, value: str) -> None:
    placed = make_tools()["add_symbols"](str(sheet), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": ref, "value": value}])
    assert placed["status"] == "ok", placed


@pytest.fixture
def root(tmp_path) -> Path:
    """demo.kicad_sch uses hw/mid.kicad_sch; shared.kicad_sch (R1) beside the root is not used yet."""
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    assert made["status"] == "created", made
    root = Path(made["schematic_path"])
    (root.parent / "hw").mkdir()
    assert sheet_authoring.create_sheets(str(root), [{"file": "hw/mid.kicad_sch"}, {"file": "shared.kicad_sch"}])["status"] == "ok"
    _resistor(root.parent / "shared.kicad_sch", "R1", "1k")
    assert sheet_authoring.add_sheet_symbols(str(root), [_spec("hw/mid.kicad_sch", "Mid", "M")])["status"] == "ok"
    return root


def _sheet_files(sheet: Path) -> list[str]:
    return [sheet_tree.sheet_file_property(s)[0] for s in write_layer.load(sheet).find_children("sheet")]


def _files(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def test_a_child_above_the_folder_of_its_parent_is_attached_and_its_parts_are_in_the_netlist(root):
    mid = root.parent / "hw" / "mid.kicad_sch"
    result = sheet_authoring.add_sheet_symbols(str(mid), [_spec("../shared.kicad_sch", "Shared")])
    assert result["status"] == "ok", result
    assert _sheet_files(mid) == ["../shared.kicad_sch"]
    assert result["inserted"][0]["file"] == "shared.kicad_sch" and result["inserted"][0]["symbols_reattached"] == 1
    assert [(c["ref"], c["value"]) for c in sheet_tree.netlist_components(root)] == [("R1", "1k")]
    assert "/Mid/Shared/" in sheet_authoring.netlist_sheet_names(root)
    assert result["sheet_problems"] == [] and result["unreferenced_sheets"] == []


@pytest.mark.parametrize(("file", "part"), [("../shared.kicad_sch", ("R1", "1k")), ("shared.kicad_sch", ("R2", "2k"))])
def test_with_a_file_of_the_same_name_in_both_folders_kicad_reads_the_named_one(root, file, part):
    """A wrong path would not fail here: KiCad would read the other file."""
    near = root.parent / "hw" / "shared.kicad_sch"
    assert sheet_authoring.create_sheets(str(root), [{"file": "hw/shared.kicad_sch"}])["status"] == "ok"
    _resistor(near, "R2", "2k")
    other = near if file.startswith("..") else root.parent / "shared.kicad_sch"
    untouched = other.read_bytes()
    result = sheet_authoring.add_sheet_symbols(str(root.parent / "hw" / "mid.kicad_sch"), [_spec(file, "Shared")])
    assert result["status"] == "ok", result
    assert _sheet_files(root.parent / "hw" / "mid.kicad_sch") == [file]
    assert [(c["ref"], c["value"]) for c in sheet_tree.netlist_components(root)] == [part]
    assert result["unreferenced_sheets"] == [other.relative_to(root.parent).as_posix()]
    assert other.read_bytes() == untouched


def test_a_sheet_in_a_sibling_folder_and_one_beside_the_parent_go_in_one_call(root):
    project = root.parent
    (project / "lib").mkdir()
    made = sheet_authoring.create_sheets(str(root), [{"file": "lib/side.kicad_sch"}, {"file": "hw/near.kicad_sch"}])
    assert made["status"] == "ok", made
    _resistor(project / "lib" / "side.kicad_sch", "R2", "2k")
    _resistor(project / "hw" / "near.kicad_sch", "R3", "3k")
    mid = project / "hw" / "mid.kicad_sch"
    specs = [_spec("../lib/side.kicad_sch", "Side"), {**_spec("near.kicad_sch", "Near", "B"), "y": 101.6},
             # out of the project and back in: written the short way
             {**_spec("../../proj/shared.kicad_sch", "Shared", "C"), "y": 152.4}]
    result = sheet_authoring.add_sheet_symbols(str(mid), specs)
    assert result["status"] == "ok", result
    assert _sheet_files(mid) == ["../lib/side.kicad_sch", "near.kicad_sch", "../shared.kicad_sch"]
    assert sorted((c["ref"], c["value"]) for c in sheet_tree.netlist_components(root)) == [("R1", "1k"), ("R2", "2k"), ("R3", "3k")]


@pytest.mark.parametrize("file", ["../../outer.kicad_sch", "../hw/../../outer.kicad_sch", "../link.kicad_sch", "../linked/outer.kicad_sch",
                                  "../linked/../outer.kicad_sch"])
def test_a_file_outside_the_project_stays_refused_and_nothing_is_written(root, file):
    project = root.parent
    outside = project.parent / "far"
    outside.mkdir()
    for target in (project.parent / "outer.kicad_sch", outside / "outer.kicad_sch"):
        shutil.copyfile(project / "shared.kicad_sch", target)
    try:
        (project / "link.kicad_sch").symlink_to(outside / "outer.kicad_sch")
        (project / "linked").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("this system does not let the test make links")
    before = _files(project.parent)
    result = sheet_authoring.add_sheet_symbols(str(project / "hw" / "mid.kicad_sch"), [_spec(file, "Outer")], str(root))
    assert result["ok"] is False and result["code"] == "sheet_outside_project", result
    assert _files(project.parent) == before


def test_the_sheet_above_that_is_the_root_itself_is_refused(root):
    before = _files(root.parent)
    result = sheet_authoring.add_sheet_symbols(str(root.parent / "hw" / "mid.kicad_sch"), [_spec("../demo.kicad_sch", "Loop")])
    assert result["ok"] is False and result["code"] == "sheet_already_referenced", result
    assert _files(root.parent) == before


def test_a_parent_the_project_reaches_through_a_folder_link_is_refused(root):
    """KiCad reads ``..`` against the folder as the project names it; behind a link that is not where the file lies."""
    project = root.parent
    (project / "deep" / "er").mkdir(parents=True)
    (project / "hw").rename(project / "deep" / "er" / "hw")
    try:
        (project / "hw").symlink_to(project / "deep" / "er" / "hw", target_is_directory=True)
    except OSError:
        pytest.skip("this system does not let the test make links")
    before = _files(project)
    result = sheet_authoring.add_sheet_symbols(str(project / "hw" / "mid.kicad_sch"), [_spec("../../../shared.kicad_sch", "Shared")], str(root))
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert "through a folder link, as hw/mid.kicad_sch" in result["reason"] and "missing" not in result["reason"], result
    assert _files(project) == before


def test_the_interface_check_finds_the_sheet_symbol_of_a_child_above(root, monkeypatch):
    """The check looks the sheet symbol up by its file text: another text than the written one would find none and pass."""
    real = sheet_authoring.label_node
    monkeypatch.setattr(sheet_authoring, "label_node", lambda name, *rest: real("WRONG", *rest))
    before = _files(root.parent)
    result = sheet_authoring.add_sheet_symbols(str(root.parent / "hw" / "mid.kicad_sch"), [_spec("../shared.kicad_sch", "Shared")])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert "../shared.kicad_sch: pin 'A' has no hierarchical label" in result["reason"]
    assert _files(root.parent) == before


def test_the_tool_text_says_how_to_name_a_sheet_above():
    mcp = MCPServer("t")
    schematic_toolset.build(mcp)
    (tool,) = [t for t in mcp._tool_manager.list_tools() if t.name == "add_sheet_symbols"]  # type: ignore[attr-defined]
    text = " ".join((tool.description or "").split())
    assert "../name.kicad_sch is a file above it; outside the project is refused: sheet_outside_project" in text
