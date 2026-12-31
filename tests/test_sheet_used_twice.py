"""A sheet used twice: one symbol is two parts, and every writing tool names both (issue 892).

The project is KiCad's ``complex_hierarchy`` demo: ``ampli_ht.kicad_sch`` is used twice, so its symbol R201 is also R301.
Each test works on a copy; what KiCad reads is taken from ``kicad-cli``'s netlist of the root.

The table of the ticket (writing tool, called on the child or the root):

=====================  ==========================================  ==========================================
tool                   child sheet                                 root sheet
=====================  ==========================================  ==========================================
set_properties         both named (``shared_symbols``)             a root symbol is one part: nothing added
set_symbol_flags       both named                                  as above
set_property_positions both named                                  as above
rotate_items           both named                                  as above
mirror_items           both named                                  as above
move_symbols           both named                                  as above
delete_symbols         both named                                  as above
replace_symbols        both named                                  as above
add_symbols            both named (same reference, issue 183)      one part: nothing added
assign_footprints      refused, names the root                     refuses half a mapping, takes both
=====================  ==========================================  ==========================================
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, write_layer
from boardproof.toolsets import schematic as schematic_toolset
from tests._kicad_demos import copy_demo

pytestmark = pytest.mark.usefixtures("_need_kicad_cli")
FOOTPRINT = "Resistor_SMD:R_0603_1608Metric"
BOTH = ["R201", "R301"]


@pytest.fixture
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture(scope="module")
def tools() -> dict:
    mcp = MCPServer("t")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture
def project(kicad_demos_dir, tmp_path) -> tuple[Path, Path]:
    """(root sheet, the sheet used twice) of a fresh copy."""
    folder = copy_demo(kicad_demos_dir, "complex_hierarchy", tmp_path / "p")
    return folder / "complex_hierarchy.kicad_sch", folder / "ampli_ht.kicad_sch"


def _netlist(root: Path) -> str:
    out = root.parent / "oracle.net"
    subprocess.run([str(kicad_cli.find_kicad_cli()), "sch", "export", "netlist", "--format", "kicadsexpr", "-o", str(out), str(root)],
                   capture_output=True, check=True, timeout=120)
    text = out.read_text(encoding="utf-8")
    out.unlink()
    return text


def _component(netlist: str, ref: str) -> str:
    start = netlist.index(f'(ref "{ref}")')
    return netlist[start:netlist.index("(libsource", start)]


def _shared(result: dict) -> list[list[str]]:
    return [row["references"] for row in result.get("shared_symbols", [])]


# what each tool of the shared pipeline is asked on the sheet used twice
CHILD_CALLS = {
    "set_properties": {"items": [{"reference": "R201", "set": {"Value": "ONLY201"}}]},
    "set_symbol_flags": {"items": [{"reference": "R201", "dnp": True}]},
    "set_property_positions": {"items": [{"references": ["R201"], "properties": {"Value": {"offset": [2.54, 0]}}}]},
    "rotate_items": {"items": [{"references": ["R201"], "by": 180}], "allow_connectivity_change": True, "move_wires": False},
    "mirror_items": {"items": [{"references": ["R201"], "axis": "x"}], "allow_connectivity_change": True},
    "move_symbols": {"moves": [{"references": ["R201"], "offset": [2.54, 0]}], "allow_connectivity_change": True},
    "delete_symbols": {"selectors": [{"references": ["R201"]}], "allow_connectivity_change": True},
    "replace_symbols": {"replacements": [{"reference": "R201", "lib_id": "Device:R_Small"}], "allow_connectivity_change": True},
}


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("tool", sorted(CHILD_CALLS))
def test_a_tool_on_the_child_names_both_parts(tools, project, tool, dry_run):
    _root, child = project
    result = tools[tool](str(child), **CHILD_CALLS[tool], dry_run=dry_run)
    assert result.get("ok"), result
    assert _shared(result) == [BOTH], result


def test_the_netlist_confirms_that_the_other_part_changed(tools, project):
    root, child = project
    tools["set_properties"](str(child), **CHILD_CALLS["set_properties"])
    assert '(value "ONLY201")' in _component(_netlist(root), "R301")


def test_a_symbol_on_the_root_is_one_part(tools, project):
    root, _child = project
    result = tools["set_properties"](str(root), [{"reference": "C101", "set": {"Value": "X"}}])
    assert result.get("ok"), result
    assert "shared_symbols" not in result


def test_a_call_that_changes_nothing_names_no_part(tools, project):
    _root, child = project
    result = tools["set_symbol_flags"](str(child), [{"reference": "R201", "dnp": False}])
    assert result.get("ok"), result
    assert "shared_symbols" not in result


@pytest.mark.parametrize("dry_run", [True, False])
def test_add_symbols_on_the_child_names_both_parts(tools, project, dry_run):
    _root, child = project
    result = tools["add_symbols"](str(child), [{"lib_id": "Device:R", "x": 25.4, "y": 25.4, "ref": "R901"}], dry_run=dry_run)
    assert result.get("status") == "ok", result
    assert _shared(result) == [["R901", "R901"]], result


def test_assign_footprints_on_the_child_is_refused_and_names_the_root(tools, project):
    root, child = project
    before = child.read_bytes()
    result = tools["assign_footprints"](str(child), {"R201": FOOTPRINT})
    assert result.get("status") == "incomplete", result
    assert result.get("error") == "sheet_used_elsewhere", result
    assert root.name in result["reason"] and "R301" in result["reason"], result
    assert child.read_bytes() == before


def test_assign_footprints_on_the_root_takes_both(tools, project):
    root, _child = project
    result = tools["assign_footprints"](str(root), dict.fromkeys(BOTH, FOOTPRINT))
    assert result.get("status") == "ok", result
    assert sorted(result["assigned"]) == BOTH


def test_a_child_alone_in_a_folder_stays_editable_and_says_what_is_not_known(tools, project, tmp_path):
    """No project holds it: the edit goes on, and the answer says that the file holds more than one reference per symbol."""
    _root, child = project
    alone = tmp_path / "alone"
    alone.mkdir()
    lone = alone / child.name
    lone.write_bytes(child.read_bytes())
    turned = tools["rotate_items"](str(lone), [{"references": ["R201"], "by": 180}], allow_connectivity_change=True, move_wires=False)
    assigned = tools["assign_footprints"](str(lone), {"R201": FOOTPRINT})
    for result in (turned, assigned):
        assert result.get("status") == "ok", result
        assert result.get("parts_unproven"), result
        assert BOTH in _shared(result), result


def test_a_project_that_uses_the_sheet_and_does_not_read_whole_refuses(tools, project):
    root, child = project
    (root.parent / "ampli_ht.kicad_sch").write_bytes(child.read_bytes())
    broken = root.parent / "second.kicad_sch"
    tree = write_layer.load(root)
    for sheet in tree.find_children("sheet")[:1]:
        for prop in sheet.find_children("property"):
            if prop.get_string(0) == "Sheetfile":
                write_layer.set_string(prop, 1, "not_a_sheet.kicad_sch")
    write_layer.save(tree, broken, sub_sheets=False)
    (root.parent / "not_a_sheet.kicad_sch").write_bytes(b"(kicad_sch")
    broken.with_suffix(".kicad_pro").write_bytes(root.with_suffix(".kicad_pro").read_bytes())
    before = child.read_bytes()
    result = tools["rotate_items"](str(child), [{"references": ["R201"], "by": 180}], allow_connectivity_change=True, move_wires=False)
    assert result.get("code") == "sheet_uses_unproven", result
    assert "root_sch" in result["reason"], result
    assert child.read_bytes() == before


def test_a_child_without_its_project_is_edited_with_root_sch(tools, project):
    root, child = project
    result = tools["set_properties"](str(child), **CHILD_CALLS["set_properties"], root_sch=str(root))
    assert result.get("ok"), result
    assert _shared(result) == [BOTH]


# ------------------------------------------------------------------------------------------- add_junctions


def _crossing(sheet: Path) -> list[float]:
    """A point where two wires cross without a junction, read from the raw sheet."""
    tree = write_layer.load(sheet)
    wires = [[(p.get_float(0), p.get_float(1)) for p in w.find("pts").find_children("xy")] for w in tree.find_children("wire")]
    have = {(j.find("at").get_float(0), j.find("at").get_float(1)) for j in tree.find_children("junction")}
    for a, b in wires:
        for c, d in wires:
            if a[1] == b[1] and c[0] == d[0] and min(a[0], b[0]) < c[0] < max(a[0], b[0]) and min(c[1], d[1]) < a[1] < max(c[1], d[1]) \
                    and (c[0], a[1]) not in have:
                return [c[0], a[1]]
    raise AssertionError("no crossing on the demo sheet")


@pytest.fixture
def ecc83(kicad_demos_dir, tmp_path) -> Path:
    return copy_demo(kicad_demos_dir, "ecc83", tmp_path / "e") / "ecc83-pp.kicad_sch"


def test_add_junctions_names_the_nets_it_joins(tools, ecc83):
    point = _crossing(ecc83)
    before = ecc83.read_bytes()
    dry = tools["add_junctions"](str(ecc83), [point], dry_run=True)
    assert ecc83.read_bytes() == before
    assert dry["dry_run"] is True and dry["written"] is False and dry["would_add"] == {"junctions": 1}, dry
    assert dry["nets"]["merged"], dry
    real = tools["add_junctions"](str(ecc83), [point])
    assert real["status"] == "ok" and real["written"] is True and real["nets"]["merged"] == dry["nets"]["merged"], real


# ------------------------------------------------------------------------------------------- cheap guards


def test_add_symbols_refuses_a_unit_the_symbol_lacks(tools, ecc83):
    before = ecc83.read_bytes()
    result = tools["add_symbols"](str(ecc83), [{"lib_id": "Device:R", "x": 25.4, "y": 25.4, "ref": "R901", "unit": 7}])
    assert result.get("status") == "incomplete" and "unit" in result["reason"], result
    assert ecc83.read_bytes() == before


@pytest.mark.parametrize("tool,args", [
    ("add_wires", {"specs": [{"p1": [25.4, 25.4], "p2": [25.4, 25.4]}]}),
    ("add_wires", {"specs": [{"p1": [25.4, 25.4], "p2": [1e300, 25.4]}]}),
    ("add_junctions", {"points": [[1e300, 25.4]]}),
    ("add_junctions", {"points": [[25.4, 25.4], [25.4, 25.4]]}),
    ("add_labels", {"specs": [{"kind": "label", "text": "S", "x": 1e300, "y": 25.4}]}),
    ("add_symbols", {"specs": [{"lib_id": "Device:R", "x": 25.4, "y": -1e300, "ref": "R901"}]}),
])
def test_places_that_make_no_sense_are_refused(tools, ecc83, tool, args):
    before = ecc83.read_bytes()
    result = tools[tool](str(ecc83), **args)
    assert result.get("status") == "incomplete", result
    assert ecc83.read_bytes() == before


def test_add_junctions_refuses_a_junction_the_sheet_has(tools, ecc83):
    point = _crossing(ecc83)
    assert tools["add_junctions"](str(ecc83), [point])["status"] == "ok"
    before = ecc83.read_bytes()
    result = tools["add_junctions"](str(ecc83), [point])
    assert result.get("status") == "incomplete", result
    assert ecc83.read_bytes() == before


def test_assign_footprints_warns_by_name_of_a_footprint_no_library_has(tools, project):
    root, _child = project
    result = tools["assign_footprints"](str(root), {"C101": "Nope:Nothing"})
    assert result.get("status") == "ok", result
    assert "Nope:Nothing" in " ".join(result.get("warnings", [])), result
