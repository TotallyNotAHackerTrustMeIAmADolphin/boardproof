"""Issue 836: a read-only answer that reads clean names what it did not look at."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import floating_connections, net_voltage_limits, write_layer
from boardproof.footprint_library_diff import compare_board
from boardproof.redundant_copper import find_redundant_copper
from boardproof.toolsets import library as library_toolset
from boardproof.toolsets import placement as placement_toolset
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from boardproof.toolsets.routing import parse_krt_blocking_lines, suggest_placement_fixes_for_congestion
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
    _add(pcb, '(arc (start 110 95) (mid 120 97) (end 130 95) (width 0.25) (layer "F.Cu") (net ""))')
    result = find_redundant_copper(pcb)
    assert result["status"] == "none_found" and result["tracks_without_net_not_checked"] == 3, result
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
    _add(pcb, _zone("", 130), '(zone (net "") (layer "F.Cu") (keepout (tracks not_allowed)) (polygon (pts (xy 150 100) (xy 160 100) (xy 160 110))))')
    result = find_zone_fill_pieces(pcb)
    assert result["status"] == "listed" and result["zones_without_net_not_listed"] == 1, result
    assert result["summary"]["coverage_complete"] is False
    assert "zones_without_net_not_listed" not in find_zone_fill_pieces(pcb, nets=["/A"])
    _add(pcb, _footprint("R1", 170)[:-1] + " " + _zone("", 190) + ")")
    assert find_zone_fill_pieces(pcb)["zones_without_net_not_listed"] == 2


def test_library_comparison_names_a_pattern_that_matches_no_footprint(project):
    pcb = Path(project["pcb_path"])
    _add(pcb, _footprint("R1", 110))
    assert "unmatched_references" not in compare_board(pcb, "R1")
    assert compare_board(pcb, "R1,U99,C*")["unmatched_references"] == ["U99", "C*"]


def test_congestion_names_a_failing_net_that_is_not_on_the_board(project):
    log = "[1/1] Routing /FOREIGN (id=3)\n  Blocking obstacles: /OTHER(12 pad)\n"
    result = suggest_placement_fixes_for_congestion(project["pcb_path"], log)
    assert result["suggestion_count"] == 0, result
    assert result["not_suggested"] == {"pairs": 1, "named": [["/FOREIGN", "/OTHER"]],
                                       "nets_without_footprint": {"count": 2, "named": ["/FOREIGN", "/OTHER"]}}
    assert "unread_blockers" not in result


def test_congestion_counts_every_pair_without_a_suggestion_and_names_ten(project):
    pcb = Path(project["pcb_path"])
    nets = ["/A", "/B", "/C"]
    _add(pcb, *(_footprint(f"R{i}", 110 + 3 * i).replace('(layers "F.Cu" "F.Mask")', f'(layers "F.Cu" "F.Mask") (net "{net}")')
                for i, net in enumerate(nets)))
    blockers = ", ".join(f"/{name}(3 pad)" for name in ("B", "C"))
    log = f"[1/1] Routing /A (id=3)\n  Blocking obstacles: {blockers}\n"
    cut = suggest_placement_fixes_for_congestion(str(pcb), log, max_suggestions=1)
    assert cut["suggestion_count"] == 1 and cut["not_suggested"]["pairs"] == 1, cut
    assert "not_suggested" not in suggest_placement_fixes_for_congestion(str(pcb), log)
    many = "[1/1] Routing /A (id=3)\n  Blocking obstacles: " + ", ".join(f"/N{i}(1 pad)" for i in range(12)) + "\n"
    result = suggest_placement_fixes_for_congestion(str(pcb), many)["not_suggested"]
    assert result["pairs"] == 12 and len(result["named"]) == 10, result
    assert result["nets_without_footprint"]["count"] == 12 and len(result["nets_without_footprint"]["named"]) == 10, result


def test_autoplacement_counts_the_footprints_without_a_reference(project):
    pcb = Path(project["pcb_path"])
    _add(pcb, _footprint("R1", 110))
    propose = _tool(placement_toolset, "propose_autoplacement")
    assert "without_reference_not_placed" not in propose(str(pcb))
    _add(pcb, _footprint("", 130))
    origin = _tool(placement_toolset, "propose_autoplacement")(str(pcb))["origin_mm"]
    result = propose(str(pcb))
    left = result["without_reference_not_placed"]
    assert left["count"] == 1 and len(left["at_mm"]) == 1 and list(result["proposed_positions"]) == ["R1"], result
    assert left["at_mm"] == [[pytest.approx(130 - origin[0]), pytest.approx(80 - origin[1])]]
    assert "without_reference_not_placed" not in propose(str(pcb), refs=["R1"])



def test_autoplacement_lists_at_most_twenty_places_and_counts_all(project):
    pcb = Path(project["pcb_path"])
    _add(pcb, _footprint("R1", 110), *(_footprint("", 112 + 3 * i) for i in range(21)))
    left = _tool(placement_toolset, "propose_autoplacement")(str(pcb))["without_reference_not_placed"]
    assert left["count"] == 21 and len(left["at_mm"]) == 20, left


def test_floating_connections_names_the_parts_kept_off_the_board(project):
    sheet = project["schematic_path"]
    tool = {name: _tool(schematic_toolset, name) for name in ("add_symbols", "add_labels", "get_symbol_pins", "set_symbol_flags")}
    tool["add_symbols"](sheet, [{"lib_id": "Device:R", "x": x, "y": 50.8, "ref": ref, "value": "1k"} for ref, x in (("R1", 50.8), ("R2", 76.2))])
    pins = [p for s in tool["get_symbol_pins"](sheet, ["R1", "R2"])["symbols"] for p in s["pins"]]
    tool["add_labels"](sheet, [{"kind": "label", "text": "IN", "x": p["x"], "y": p["y"], "snap": False, "stub": False} for p in pins[:3]])
    before = floating_connections.check(sheet)
    assert before["summary"]["parts"] == 2 and "parts_not_in_netlist" not in before, before
    assert tool["set_symbol_flags"](sheet, [{"reference": "R2", "on_board": False}], allow_connectivity_change=True)["ok"]
    after = floating_connections.check(sheet)
    assert after["summary"]["parts"] == 1, after
    assert [(p["reference"], p["reason"]) for p in after["parts_not_in_netlist"]] == [("R2", "excluded from the board")], after


def test_floating_connections_names_a_part_left_out_on_a_further_top_level_sheet(project, tmp_path):
    root = Path(project["schematic_path"])
    top = root.parent / "top2.kicad_sch"
    shutil.copyfile(project_toolset._project_create(str(tmp_path / "e"), "empty")["schematic_path"], top)
    add = _tool(schematic_toolset, "add_symbols")
    add(str(root), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "1k"}])
    add(str(top), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R900", "value": "1k"}])
    flags = _tool(schematic_toolset, "set_symbol_flags")
    assert flags(str(top), [{"reference": "R900", "on_board": False}], allow_connectivity_change=True, standalone=True)["ok"]
    pro = Path(project["project_path"])
    data = json.loads(pro.read_text(encoding="utf-8"))
    data.setdefault("schematic", {})["top_level_sheets"] = [
        {"filename": s.name, "name": s.name, "uuid": write_layer.load(s).find_children("uuid")[0].get_string(0)} for s in (root, top)]
    write_layer.save_project(data, pro)
    result = floating_connections.check(str(root))
    assert [p["reference"] for p in result["parts_not_in_netlist"]] == ["R900"], result


def test_floating_connections_is_incomplete_when_the_left_out_parts_cannot_be_told(project, monkeypatch):
    sheet = project["schematic_path"]
    _tool(schematic_toolset, "add_symbols")(sheet, [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "1k"}])

    def broken(*_args):
        raise KeyError("unreadable")

    monkeypatch.setattr(net_voltage_limits, "outside_the_netlist", broken)
    result = floating_connections.check(sheet)
    assert result["status"] == "incomplete" and "parts_left_out_unknown" in result["incomplete"][-1]["reason"], result


_HEAD = "[1/1] Routing /A (id=3)\n  Blocking obstacles: "


@pytest.mark.parametrize(("items", "names"), [
    ("A(3 pad), B(2 track)", ["A", "B"]),
    ("A(2 track, 1 pad)", ["A"]),
    ("A(2 track, 1 pad), B(1 pad)", ["A", "B"]),
    ("A(12 track, 4 pad), /X/B(3 track, 2 pad) [x7]", ["A", "/X/B"]),
    ("Net-(C29-Pad2)(0), GND(1 pad)", ["Net-(C29-Pad2)", "GND"]),
])
def test_the_router_forms_of_a_blocker_are_all_read(items, names):
    unread: list[str] = []
    found = parse_krt_blocking_lines(_HEAD + items, unread)
    assert list(found["/A"]) == names and unread == [], (found, unread)
    assert set(found["/A"].values()) == {7 if "[x7]" in items else 1}


def test_congestion_counts_what_the_parser_does_not_read(project):
    log = _HEAD + "/B(2 via), /C(1 pad), /D[3], /E(1 pad)\n"
    result = suggest_placement_fixes_for_congestion(project["pcb_path"], log)
    assert result["unread_blockers"] == {"count": 2, "first": "/B(2 via)"}, result
    assert [pair[1] for pair in result["not_suggested"]["named"]] == ["/C"], result
    only = suggest_placement_fixes_for_congestion(project["pcb_path"], _HEAD + "/B(2 via)\n")
    assert only["unread_blockers"]["count"] == 1, only
    stray = suggest_placement_fixes_for_congestion(project["pcb_path"], "Blocking obstacles: /B(1 pad)\n")
    assert stray["unread_blockers"] == {"count": 1, "first": "/B(1 pad)"}, stray


def test_a_failing_net_whose_blockers_are_all_unread_stays_in_the_answer(project):
    log = "[1/1] Routing /FOREIGN (id=3)\n  Blocking obstacles: /B(2 via)\n"
    result = suggest_placement_fixes_for_congestion(project["pcb_path"], log)
    assert result["not_suggested"]["nets_without_footprint"] == {"count": 1, "named": ["/FOREIGN"]}, result
    assert result["unread_blockers"]["count"] == 1 and "pairs found" not in result["note"], result
    assert suggest_placement_fixes_for_congestion("/does/not/exist.kicad_pcb", log)["status"] == "incomplete"
