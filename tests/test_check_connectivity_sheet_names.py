"""check_connectivity names a sheet by its path relative to the project root (GitHub issue 184, former issue 119 bullet 4).

Two sheet files with one base name in different folders (a/power.kicad_sch, b/power.kicad_sch) used to
share the name ``power.kicad_sch``, so findings and the kicad_tools records were matched to the wrong
sheet. The project is built only through the tools.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, project_check
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests._fixture_copy import copy_fixture


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture(scope="module")
def tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture(scope="module")
def project(tmp_path_factory, tools) -> Path:
    made = project_toolset._project_create(str(tmp_path_factory.mktemp("sn") / "proj"), "demo")
    root = Path(made["schematic_path"])
    (root.parent / "a").mkdir()
    (root.parent / "b").mkdir()
    assert tools["create_sheets"](str(root), [{"file": "a/power.kicad_sch"}, {"file": "b/power.kicad_sch"}])["status"] == "ok"
    for folder, ref in (("a", "R1"), ("b", "R2")):
        sheet = root.parent / folder / "power.kicad_sch"
        assert tools["add_symbols"](str(sheet), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": ref, "value": "1k"}])["status"] == "ok"
    for i, folder in enumerate(("a", "b")):
        placed = tools["add_sheet_symbols"](str(root), [
            {"file": f"{folder}/power.kicad_sch", "name": f"P{folder}", "x": 50.8 + 50.8 * i, "y": 40.64, "width": 25.4, "height": 25.4, "pins": [{"name": "SIG", "direction": "bidirectional", "side": "left"}]}])
        assert placed["status"] == "ok", placed
    return root


def test_same_base_name_sheets_are_named_by_relative_path(project, tools, tmp_path) -> None:
    copy = tmp_path / "proj"
    copy_fixture(project.parent, copy)
    got = tools["check_connectivity"](str(copy / project.name))
    assert got["status"] == "ok", got
    sheets = {(p["reference"], p["pin_number"]): p["sheet"] for p in got["unconnected_pins"]}
    assert sheets[("R1", "1")] == sheets[("R1", "2")] == "a/power.kicad_sch"
    assert sheets[("R2", "1")] == sheets[("R2", "2")] == "b/power.kicad_sch"


def test_check_project_attributes_each_finding_to_its_own_sheet(project, tmp_path) -> None:
    copy = tmp_path / "proj"
    copy_fixture(project.parent, copy)
    res = project_check.check_project(str(copy / project.name), None, ["connectivity"], schematic_toolset_check(copy / project.name))
    by = {s["sheet"]: s["connectivity"]["unconnected_pins"] for s in res["sheets"]}
    assert {p["reference"] for p in by["a/power.kicad_sch"]} == {"R1"}
    assert {p["reference"] for p in by["b/power.kicad_sch"]} == {"R2"}
    assert not any(res["connectivity_unattributed"].values())


def schematic_toolset_check(root: Path):
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}["check_connectivity"]  # type: ignore[attr-defined]


def test_a_record_with_a_shared_base_name_is_attributed_to_neither_sheet(project) -> None:
    import types

    from boardproof import sheet_tree

    tree = sheet_tree.walk(project)
    stacked = types.SimpleNamespace(type="stacked_symbols", sheet="power.kicad_sch")
    with pytest.raises(ValueError, match="power.kicad_sch"):
        schematic_toolset._refine_connectivity(tree, project, [], [stacked], [])
    # a floating-wire record is re-read raw for every sheet, so its ambiguity changes nothing
    floating = types.SimpleNamespace(type="possible_floating_wire", sheet="power.kicad_sch")
    schematic_toolset._refine_connectivity(tree, project, [], [floating], [])


def test_an_ambiguous_missing_entry_alone_is_incomplete(project) -> None:
    import types

    from boardproof import sheet_tree

    tree = sheet_tree.walk(project)
    entry = types.SimpleNamespace(sheet="power.kicad_sch", reference="R1")
    with pytest.raises(ValueError, match="power.kicad_sch"):
        schematic_toolset._refine_connectivity(tree, project, [], [], [entry])


def test_an_ambiguous_pin_of_a_symbol_without_an_embedded_library_symbol_is_incomplete(project, monkeypatch) -> None:
    import types

    from boardproof import connectivity_check, sheet_tree

    tree = sheet_tree.walk(project)
    pin = types.SimpleNamespace(reference="R1", pin_number="1", sheet="power.kicad_sch")
    # an embedded symbol: the raw reading stands, the ambiguous record is not needed
    schematic_toolset._refine_connectivity(tree, project, [pin], [], [])
    monkeypatch.setattr(connectivity_check, "unembedded_references", lambda root: {"R1"})
    with pytest.raises(ValueError, match="power.kicad_sch"):
        schematic_toolset._refine_connectivity(tree, project, [pin], [], [])


def test_sheets_analysed_here_are_named_by_relative_path_and_never_ambiguous(project, tools, tmp_path, monkeypatch) -> None:
    import kicad_tools.cli.sch_find_unconnected as finder
    import kicad_tools.cli.sch_set_footprint as footprints

    real = finder.analyze_schematic

    def with_stacked(schematic, root_path=None):
        unconnected, issues, missing = real(schematic, root_path=root_path)
        if root_path is None:  # a sheet analysed by this code, not walked by kicad_tools
            issues = [*issues, finder.ConnectionIssue(type="stacked_symbols", description="x", position=(1.0, 1.0), sheet="")]
        return unconnected, issues, missing

    monkeypatch.setattr(finder, "analyze_schematic", with_stacked)
    monkeypatch.setattr(footprints, "_collect_schematic_files", lambda path: [Path(path)])  # no sub-sheet is walked
    copy = tmp_path / "proj"
    copy_fixture(project.parent, copy)
    got = tools["check_connectivity"](str(copy / project.name))
    assert got["status"] == "ok", got
    stacked = sorted(i["sheet"] for i in got["connection_issues"] if i["type"] == "stacked_symbols")
    assert stacked == ["a/power.kicad_sch", "b/power.kicad_sch"]
