"""add_sheet_symbols links an existing sheet that has sheets of its own, or refuses it by name (issue 825).

Measured on the base with kicad-cli 10.0.9: a child with one sheet below, or with a grandchild, was refused
``sheet_tree_incomplete`` "sheet file missing" for a file that exists, because the scratch copy held the added
sheet alone.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_authoring, sheet_tree, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset

PINS = [{"name": "A", "direction": "input"}]
FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture
def root(tmp_path) -> Path:
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    assert made["status"] == "created", made
    return Path(made["schematic_path"])


def _sheets(root: Path, *files: str) -> list[Path]:
    result = sheet_authoring.create_sheets(str(root), [{"file": f} for f in files])
    assert result["status"] == "ok", result
    return [root.parent / f for f in files]


def _below(holder: Path, name: str, sheet_name: str = "Below") -> None:
    """A sheet symbol on ``holder`` as KiCad writes it in a sheet that is edited alone."""
    node = write_layer.load(holder)
    uid = node.find_children("uuid")[0].get_string(0)
    plan = {"name": sheet_name, "x": 50.8, "y": 50.8, "width": 30.48, "height": 10.16, "pins": []}
    node.append(sheet_authoring.sheet_node(plan, name, holder.stem, [("/" + uid, "2")]))
    write_layer.save(node, holder, sub_sheets=False)


def _dangling_label(sheet: Path) -> None:
    mcp = MCPServer("t")
    schematic_toolset.build(mcp)
    tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]
    made = tools["add_labels"](str(sheet), [{"kind": "global", "x": 101.6, "y": 101.6, "text": "LOOSE", "shape": "input", "snap": False}])
    assert made["status"] == "ok", made


def _add(parent: Path, file: str = "mid.kicad_sch", **kw) -> dict:
    return sheet_authoring.add_sheet_symbols(str(parent), [{"file": file, "name": "Mid", "x": 101.6, "y": 50.8, "pins": PINS}], **kw)


def _bytes(folder: Path) -> dict:
    return {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def _refused(parent: Path, *words: str, code: str = "sheet_tree_incomplete", file: str = "mid.kicad_sch", **kw) -> dict:
    project = Path(kw.get("root_sch") or parent).parent
    before = _bytes(project)
    result = _add(parent, file, **kw)
    assert result["ok"] is False and result["code"] == code, result
    for word in words:
        assert word in result["reason"], (word, result["reason"])
    assert _bytes(project) == before
    return result


@pytest.mark.parametrize("depth", [1, 2])
def test_a_sheet_with_sheets_below_is_linked_with_them(root, depth):
    mid, leaf, deep = _sheets(root, "mid.kicad_sch", "leaf.kicad_sch", "deep.kicad_sch")
    _below(mid, "leaf.kicad_sch")
    if depth == 2:
        _below(leaf, "deep.kicad_sch", "Deep")
    # violations the lower sheet shows already: they belong to the baseline, not to the insert
    _dangling_label(leaf if depth == 1 else deep)
    result = _add(root)
    assert result["status"] == "ok", result
    want = ["demo.kicad_sch", "mid.kicad_sch", "leaf.kicad_sch"] + (["deep.kicad_sch"] if depth == 2 else [])
    assert result["sheets"] == want and result["verified"]["sheet_tree_whole"] is True
    assert "/Mid/Below/" in result["verified"]["netlist_sheets"]
    assert sheet_tree.walk(root).problems == ()


def test_a_sheet_below_in_another_folder_is_linked(root):
    (root.parent / "hw").mkdir()
    mid, _leaf = _sheets(root, "hw/mid.kicad_sch", "leaf.kicad_sch")
    _below(mid, "../leaf.kicad_sch")
    result = _add(root, "hw/mid.kicad_sch")
    assert result["status"] == "ok", result
    assert sorted(result["sheets"]) == ["demo.kicad_sch", "hw/mid.kicad_sch", "leaf.kicad_sch"]


@pytest.mark.parametrize("deeper", [False, True])
def test_a_missing_file_below_is_refused_by_name(root, deeper):
    mid, leaf = _sheets(root, "mid.kicad_sch", "leaf.kicad_sch")
    if deeper:
        _below(mid, "leaf.kicad_sch")
    _below(leaf if deeper else mid, "gone.kicad_sch")
    _refused(root, "mid.kicad_sch cannot be added", "sheet file missing: gone.kicad_sch")


def test_an_unreadable_file_below_is_refused_by_name(root):
    mid, leaf = _sheets(root, "mid.kicad_sch", "leaf.kicad_sch")
    _below(mid, "leaf.kicad_sch")
    leaf.write_bytes(b"not a schematic")
    _refused(root, "leaf.kicad_sch could not be parsed")


@pytest.mark.parametrize("name", ["../outside.kicad_sch", "../proj/leaf.kicad_sch"])
def test_a_sheet_below_that_leaves_the_project_folder_is_refused(root, name):
    mid, leaf = _sheets(root, "mid.kicad_sch", "leaf.kicad_sch")
    shutil.copyfile(leaf, root.parent.parent / "outside.kicad_sch")
    _below(mid, name)
    _refused(root, f"sheet file {name} (in mid.kicad_sch) is absolute or leaves the project folder")


def test_an_absolute_name_below_is_refused(root):
    mid, leaf = _sheets(root, "mid.kicad_sch", "leaf.kicad_sch")
    _below(mid, leaf.resolve().as_posix())
    _refused(root, "is absolute or leaves the project folder")


def test_a_name_kicad_may_rewrite_below_is_refused(root):
    mid, = _sheets(root, "mid.kicad_sch")
    _below(mid, "${VARIANT}.kicad_sch")
    _refused(root, "${VARIANT}.kicad_sch", "KiCad may rewrite")


@pytest.mark.skipif(not hasattr(os, "symlink") or os.name == "nt", reason="needs symbolic links")
def test_a_linked_file_below_is_refused(root):
    mid, leaf = _sheets(root, "mid.kicad_sch", "leaf.kicad_sch")
    (root.parent / "alias.kicad_sch").symlink_to(leaf.name)
    _below(mid, "alias.kicad_sch")
    _refused(root, "sheet file alias.kicad_sch (in mid.kicad_sch) is reached through a link")


@pytest.mark.parametrize("through", [False, True])
def test_a_sheet_that_holds_the_root_is_refused(root, through):
    mid, leaf = _sheets(root, "mid.kicad_sch", "leaf.kicad_sch")
    if through:
        _below(mid, "leaf.kicad_sch")
    _below(leaf if through else mid, "demo.kicad_sch")
    _refused(root, "it holds demo.kicad_sch", "contain itself")


@pytest.mark.parametrize("held", ["sub.kicad_sch", "demo.kicad_sch"])
def test_a_sheet_that_holds_the_parent_or_a_sheet_above_it_is_refused(root, held):
    sub, mid = _sheets(root, "sub.kicad_sch", "mid.kicad_sch")
    assert _add(root, "sub.kicad_sch")["status"] == "ok"
    _below(mid, held)
    _refused(sub, f"it holds {held}", "contain itself", root_sch=str(root))


@pytest.mark.parametrize("alias", [False, True])
def test_a_sheet_below_that_the_project_already_holds_is_refused(root, alias):
    """Its ERC violations would count twice in the baseline, and hide as many new ones."""
    if alias and os.name == "nt":
        pytest.skip("needs symbolic links")
    leaf, mid = _sheets(root, "leaf.kicad_sch", "mid.kicad_sch")
    _dangling_label(leaf)
    if alias:
        (root.parent / "alias.kicad_sch").symlink_to(leaf.name)
    _below(root, "alias.kicad_sch" if alias else "leaf.kicad_sch")
    _below(mid, "leaf.kicad_sch")
    _refused(root, "it holds", "already a sheet of this project")


@pytest.mark.parametrize("other", ["second", "leaf"])
def test_a_sheet_below_that_two_added_sheets_hold_is_refused(root, other):
    leaf, mid, second = _sheets(root, "leaf.kicad_sch", "mid.kicad_sch", "second.kicad_sch")
    _below(mid, "leaf.kicad_sch")
    _below(second, "leaf.kicad_sch")
    before = _bytes(root.parent)
    specs = [{"file": f, "name": n, "x": x, "y": 50.8, "pins": PINS}
             for f, n, x in (("mid.kicad_sch", "Mid", 101.6), (f"{other}.kicad_sch", "Other", 152.4))]
    result = sheet_authoring.add_sheet_symbols(str(root), specs)
    assert result["ok"] is False and result["code"] == "sheet_tree_incomplete", result
    assert "leaf.kicad_sch" in result["reason"] and "another sheet of this call" in result["reason"], result
    assert _bytes(root.parent) == before


def test_symbols_below_with_instance_data_are_refused_with_the_reason(root):
    """The committed simple_led sheet as the lower sheet: its instance data names the path it had alone."""
    mid, = _sheets(root, "mid.kicad_sch")
    shutil.copyfile(FIXTURES / "simple_led.kicad_sch", root.parent / "parts.kicad_sch")
    _below(mid, "parts.kicad_sch")
    result = _refused(root, "parts.kicad_sch", "instance data", "not those of the sheets below it")
    assert "annotate" not in result["reason"]


def _top_level(root: Path, *others: str) -> None:
    project = root.with_suffix(".kicad_pro")
    data = json.loads(project.read_text())
    data.setdefault("schematic", {})["top_level_sheets"] = [
        {"filename": name, "name": name.split(".")[0], "uuid": write_layer.load(root.parent / name).find_children("uuid")[0].get_string(0)}
        for name in (root.name, *others)]
    write_layer.save_project(data, project)


@pytest.mark.parametrize("shape", ["other holds it", "it is a top sheet"])
def test_a_sheet_below_that_a_further_top_level_sheet_reads_is_refused(root, shape):
    mid, other, leaf = _sheets(root, "mid.kicad_sch", "other.kicad_sch", "leaf.kicad_sch")
    held = leaf if shape == "other holds it" else other
    _dangling_label(held)
    if held == leaf:
        _below(other, "leaf.kicad_sch")
    _below(mid, held.name)
    _top_level(root, "other.kicad_sch")
    _refused(root, f"it holds {held.name}", "already a sheet of this project")


@pytest.mark.parametrize("childless", [True, False])
def test_an_added_sheet_that_is_a_further_top_level_sheet_is_refused(root, childless):
    mid, _leaf = _sheets(root, "mid.kicad_sch", "leaf.kicad_sch")
    _dangling_label(mid)
    if not childless:
        _below(mid, "leaf.kicad_sch")
    _top_level(root, "mid.kicad_sch")
    _refused(root, "a top-level sheet of this project", code="sheet_already_referenced")


def test_a_sheet_below_that_a_top_level_sheet_is_under_another_name_is_refused(root):
    """A hard link: one file under two paths that no resolving makes equal."""
    mid, leaf = _sheets(root, "mid.kicad_sch", "leaf.kicad_sch")
    os.link(leaf, root.parent / "second.kicad_sch")
    _below(mid, "leaf.kicad_sch")
    _top_level(root, "second.kicad_sch")
    _refused(root, "it holds leaf.kicad_sch", "already a sheet of this project")
