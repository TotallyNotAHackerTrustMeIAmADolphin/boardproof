"""Issue 836: a read-only answer that reads clean names what it did not look at."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import write_layer
from boardproof.footprint_library_diff import compare_board
from boardproof.redundant_copper import find_redundant_copper
from boardproof.toolsets import library as library_toolset
from boardproof.toolsets import placement as placement_toolset
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets.routing import suggest_placement_fixes_for_congestion
from boardproof.zone_fill_pieces import find_zone_fill_pieces


def _tool(module, name: str):
    mcp = MCPServer("gaps")
    module.build(mcp)
    return next(t.fn for t in mcp._tool_manager.list_tools() if t.name == name)


@pytest.fixture
def project(tmp_path) -> dict:
    return project_toolset._project_create(str(tmp_path / "p"), "demo")


def _add(pcb: Path, *texts: str) -> None:
    root = write_layer.load(pcb)
    for text in texts:
        root.append(parse_string(text))
    write_layer.save(root, pcb)


def _segment(y: float, net: str) -> str:
    return f'(segment (start 110 {y}) (end 130 {y}) (width 0.25) (layer "F.Cu") (net "{net}"))'


def _footprint(reference: str, x: float) -> str:
    return (f'(footprint "Nowhere:Part" (layer "F.Cu") (at {x} 80) (property "Reference" "{reference}" (at 0 0 0) (layer "F.SilkS")) '
            '(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask")))')


def test_portability_of_a_folder_without_a_table_is_incomplete(tmp_path):
    result = _tool(library_toolset, "check_project_portability")(str(tmp_path))
    assert result["status"] == "incomplete" and "no sym-lib-table or fp-lib-table" in result["reason"], result
    assert "global" in result["not_checked"]


def test_portability_names_the_global_tables_beside_a_clean_project_table(tmp_path):
    (tmp_path / "lib.pretty").mkdir()
    _tool(library_toolset, "register_library_asset")(str(tmp_path), footprint_lib_path=str(tmp_path / "lib.pretty"))
    result = _tool(library_toolset, "check_project_portability")(str(tmp_path))
    assert result["status"] == "ok" and "global" in result["not_checked"], result


def test_redundant_copper_counts_the_tracks_on_no_net(project):
    pcb = Path(project["pcb_path"])
    _add(pcb, _segment(80, "/A"))
    clean = find_redundant_copper(pcb)
    assert "tracks_without_net_not_checked" not in clean and clean["summary"]["coverage_complete"], clean
    _add(pcb, _segment(90, ""), _segment(90.05, ""))
    result = find_redundant_copper(pcb)
    assert result["status"] == "none_found" and result["tracks_without_net_not_checked"] == 2, result
    assert result["summary"]["coverage_complete"] is False
    assert "tracks_without_net_not_checked" not in find_redundant_copper(pcb, nets=["/A"])


def _zone(net: str, x: int) -> str:
    corners = f"(xy {x} 100) (xy {x + 10} 100) (xy {x + 10} 110) (xy {x} 110)"
    return (f'(zone (net "{net}") (layer "F.Cu") (polygon (pts {corners})) '
            f'(filled_polygon (layer "F.Cu") (pts {corners})))')


def test_zone_fill_pieces_counts_the_zones_on_no_net(project):
    pcb = Path(project["pcb_path"])
    _add(pcb, _zone("/A", 110))
    clean = find_zone_fill_pieces(pcb)
    assert "zones_without_net_not_listed" not in clean and clean["summary"]["coverage_complete"], clean
    _add(pcb, _zone("", 130))
    result = find_zone_fill_pieces(pcb)
    assert result["status"] == "listed" and result["zones_without_net_not_listed"] == 1, result
    assert result["summary"]["coverage_complete"] is False
    assert "zones_without_net_not_listed" not in find_zone_fill_pieces(pcb, nets=["/A"])


def test_library_comparison_names_a_pattern_that_matches_no_footprint(project):
    pcb = Path(project["pcb_path"])
    _add(pcb, _footprint("R1", 110))
    assert "unmatched_references" not in compare_board(pcb, "R1")
    assert compare_board(pcb, "R1,U99,C*")["unmatched_references"] == ["U99", "C*"]


def test_congestion_names_a_failing_net_that_is_not_on_the_board(project):
    log = "[1/1] Routing /FOREIGN (id=3)\n  Blocking obstacles: /OTHER(12 pad)\n"
    result = suggest_placement_fixes_for_congestion(project["pcb_path"], log)
    assert result["suggestion_count"] == 0 and result["failing_nets_without_footprint"] == ["/FOREIGN"], result


def test_autoplacement_counts_the_footprints_without_a_reference(project):
    pcb = Path(project["pcb_path"])
    _add(pcb, _footprint("R1", 110))
    propose = _tool(placement_toolset, "propose_autoplacement")
    assert "without_reference_not_placed" not in propose(str(pcb))
    _add(pcb, _footprint("", 130))
    result = propose(str(pcb))
    assert result["without_reference_not_placed"] == 1 and list(result["proposed_positions"]) == ["R1"], result
    assert "without_reference_not_placed" not in propose(str(pcb), refs=["R1"])


def test_project_open_names_the_other_project_files_of_a_folder(project):
    pro = Path(project["project_path"])
    assert "other_project_files" not in project_toolset._project_open(str(pro.parent))
    write_layer.save_project(json.loads(pro.read_text(encoding="utf-8")), pro.parent / "zzz.kicad_pro")
    assert project_toolset._project_open(str(pro.parent))["other_project_files"] == ["zzz.kicad_pro"]
    assert "other_project_files" not in project_toolset._project_open(str(pro))
