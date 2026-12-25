"""add_symbols and add_labels (power) never report a clean ok about instance data they could not prove (GitHub issue 187).

Reproduction before the fix: attach a sheet below a root, break the project's sheet tree (a sheet file the root names is
gone), run ``add_symbols``: the call said ``ok`` and wrote the new symbols keyed on the sheet's own uuid, which KiCad
treats as stale once a parent uses the sheet; ``_reattach_to_tree`` had returned the text unchanged without a word.

Design: where the sheet is part of a project whose tree cannot prove where it is used, the call is refused
(``unproven_instance_data``, the pattern of replicate_group and rename_ref) and nothing is written; where the own-uuid
path is the right one (root sheet, no project, a sheet no sheet symbol uses yet) the call writes and says so in
``instance_data``. Fixtures are built through the tools and the write layer on ``tmp_path``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_authoring, sheet_tree, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset

PIN = [{"name": "A", "direction": "input"}]
R = [{"lib_id": "Device:R", "x": 101.6, "y": 50.8, "ref": "R3", "value": "3k"}]
GND = [{"kind": "power", "text": "power:GND", "x": 101.6, "y": 76.2}]
LABEL = [{"kind": "label", "text": "NET1", "x": 101.6, "y": 76.2}]


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


def _tools():
    mcp = MCPServer("t")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _own(sheet: Path) -> str:
    return "/" + write_layer.load(sheet).find_children("uuid")[0].get_string(0)


@pytest.fixture
def project(tmp_path) -> tuple[Path, Path]:
    """A root with sub-sheets a and b, a attached, b not attached, no symbols."""
    root = Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])
    assert sheet_authoring.create_sheets(str(root), [{"file": "a.kicad_sch"}, {"file": "b.kicad_sch"}])["status"] == "ok"
    assert sheet_authoring.add_sheet_symbols(
        str(root), [{"file": "a.kicad_sch", "name": "A", "x": 101.6, "y": 50.8, "pins": PIN}])["status"] == "ok"
    return root, root.parent / "a.kicad_sch"


def _broken(project) -> tuple[Path, Path]:
    root, sub = project
    assert sheet_authoring.add_sheet_symbols(
        str(root), [{"file": "b.kicad_sch", "name": "B", "x": 101.6, "y": 101.6, "pins": PIN}])["status"] == "ok"
    (root.parent / "b.kicad_sch").unlink()  # the root names a sheet file that is gone
    assert sheet_tree.walk(root).problems
    return root, sub


# ---------------------------------------------------------------- branch: reattached


# ---------------------------------------------------------------- branch: tree with problems


# ---------------------------------------------------------------- branch: no project / not attached / root


# ---------------------------------------------------------------- branch: failures of the lookup and the walk

def test_an_exception_in_the_walk_of_a_project_is_a_named_refusal_not_a_silent_ok(project, monkeypatch):
    root, sub = project

    def boom(*_a, **_k):
        raise RuntimeError("walk exploded")

    monkeypatch.setattr(sheet_tree, "walk", boom)
    before = sub.read_bytes()
    result = _tools()["add_symbols"](str(sub), R)
    assert result["ok"] is False and result["code"] == "unproven_instance_data", result
    assert result["instance_reason"] == "tree_problems" and "walk exploded" in result["reason"]
    assert sub.read_bytes() == before


def test_a_sheet_held_by_two_projects_is_refused_as_ambiguous(tmp_path):
    outer = Path(project_toolset._project_create(str(tmp_path / "outer"), "outer")["schematic_path"])
    inner = Path(project_toolset._project_create(str(tmp_path / "outer" / "inner"), "inner")["schematic_path"])
    shared = inner.parent / "s.kicad_sch"
    assert sheet_authoring.create_sheets(str(outer), [{"file": "inner/s.kicad_sch"}])["status"] == "ok"
    for root, name in ((outer, "inner/s.kicad_sch"), (inner, "s.kicad_sch")):
        done = sheet_authoring.add_sheet_symbols(str(root), [{"file": name, "name": "S", "x": 101.6, "y": 50.8, "pins": PIN}])
        assert done["status"] == "ok", done
    before = shared.read_bytes()
    result = _tools()["add_symbols"](str(shared), R)
    assert result["ok"] is False and result["code"] == "unproven_instance_data", result
    assert result["instance_reason"] == "root_not_found"
    assert shared.read_bytes() == before


def test_the_tool_texts_state_the_refusal_and_the_result_field():
    tools = _tools()
    for name in ("add_symbols", "add_labels"):
        doc = tools[name].__doc__
        assert "unproven_instance_data" in doc and "instance_data" in doc, name
    assert "unrelated project" in tools["add_symbols"].__doc__
    assert "no_project" in tools["add_symbols"].__doc__ and "not_attached" in tools["add_symbols"].__doc__
