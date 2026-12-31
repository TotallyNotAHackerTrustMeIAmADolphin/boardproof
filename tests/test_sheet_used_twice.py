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

import copy
import shutil
import subprocess
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_uses, whole_sheets, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests._kicad_demos import copy_demo
from tests.test_further_sheets_843 import _list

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
    shutil.copyfile(child, lone)
    turned = tools["rotate_items"](str(lone), [{"references": ["R201"], "by": 180}], allow_connectivity_change=True, move_wires=False)
    assigned = tools["assign_footprints"](str(lone), {"R201": FOOTPRINT})
    for result in (turned, assigned):
        assert result.get("status") == "ok", result
        assert result.get("parts_unproven"), result
        assert BOTH in _shared(result), result


def test_a_project_that_uses_the_sheet_and_does_not_read_whole_refuses(tools, project):
    root, child = project
    broken = root.parent / "second.kicad_sch"
    tree = write_layer.load(root)
    for sheet in tree.find_children("sheet")[:1]:
        for prop in sheet.find_children("property"):
            if prop.get_string(0) == "Sheetfile":
                write_layer.set_string(prop, 1, "not_a_sheet.kicad_sch")
    write_layer.save(tree, broken, sub_sheets=False)
    (root.parent / "not_a_sheet.kicad_sch").mkdir()  # a sheet file that cannot be read
    shutil.copyfile(root.with_suffix(".kicad_pro"), broken.with_suffix(".kicad_pro"))
    before = child.read_bytes()
    result = tools["rotate_items"](str(child), [{"references": ["R201"], "by": 180}], allow_connectivity_change=True, move_wires=False)
    assert result.get("code") == "sheet_uses_unproven", result
    assert "second.kicad_sch" in result["reason"], result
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


# ------------------------------------------------------------------------------------------- projects that are not read


def _turn(tools, child: Path, **more) -> dict:
    return tools["rotate_items"](str(child), [{"references": ["R201"], "by": 180}], allow_connectivity_change=True, move_wires=False, **more)


def _broken_project(root: Path, folder: Path, *, reaching: bool) -> Path:
    """A project ``second`` in ``folder`` that does not read whole; with ``reaching`` its sheets still include ampli_ht."""
    tree = write_layer.load(root)
    sheets = tree.find_children("sheet")
    for sheet in sheets[:1] if reaching else sheets:
        for prop in sheet.find_children("property"):
            if prop.get_string(0) == "Sheetfile":
                write_layer.set_string(prop, 1, "not_a_sheet.kicad_sch")
    broken = folder / "second.kicad_sch"
    write_layer.save(tree, broken, sub_sheets=False)
    (folder / "not_a_sheet.kicad_sch").mkdir()  # a sheet file that cannot be read
    shutil.copyfile(root.with_suffix(".kicad_pro"), broken.with_suffix(".kicad_pro"))
    return broken


@pytest.mark.parametrize("with_root", [False, True])
def test_an_unread_project_that_reaches_the_sheet_refuses(tools, project, with_root):
    root, child = project
    _broken_project(root, root.parent, reaching=True)
    before = child.read_bytes()
    result = _turn(tools, child, **({"root_sch": str(root)} if with_root else {}))
    assert result.get("code") == "sheet_uses_unproven" and "second.kicad_sch" in result["reason"], result
    assert child.read_bytes() == before


@pytest.mark.parametrize("with_root", [False, True])
def test_an_unread_project_that_shows_no_use_of_the_sheet_is_named_and_stops_nothing(tools, project, with_root):
    root, child = project
    _broken_project(root, root.parent, reaching=False)
    result = _turn(tools, child, **({"root_sch": str(root)} if with_root else {}))
    assert result.get("ok"), result
    assert "second.kicad_sch" in result.get("parts_unproven", ""), result
    assert _shared(result) == [BOTH], result


def test_paths_that_no_read_project_explains_refuse_beside_an_unread_project(tools, project, tmp_path):
    root, child = project
    folder = tmp_path / "alone"
    (folder / "below").mkdir(parents=True)
    lone = folder / "below" / child.name
    shutil.copyfile(child, lone)
    _broken_project(root, folder, reaching=False)  # above: in the same folder the tools would take it for the sheet's root
    before = lone.read_bytes()
    result = _turn(tools, lone)
    assert result.get("code") == "sheet_uses_unproven", result
    assert lone.read_bytes() == before


def test_the_sheets_own_data_names_the_parts_a_lone_child_holds(tools, project, tmp_path):
    _root, child = project
    folder = tmp_path / "alone"
    folder.mkdir()
    lone = folder / child.name
    shutil.copyfile(child, lone)
    result = _turn(tools, lone)
    assert result.get("ok"), result
    assert result["shared_symbols"][0]["by_the_sheets_own_data"] == BOTH, result


@pytest.mark.parametrize("tool", ["add_symbols", "assign_footprints"])
def test_tools_without_root_sch_refuse_and_do_not_ask_for_it(tools, project, tool):
    root, child = project
    _broken_project(root, root.parent, reaching=True)
    before = child.read_bytes()
    if tool == "add_symbols":
        result = tools[tool](str(child), [{"lib_id": "Device:R", "x": 25.4, "y": 25.4, "ref": "R901"}])
    else:
        result = tools[tool](str(root), dict.fromkeys(BOTH, FOOTPRINT))
    # add_symbols' older check of the instance data speaks first and keeps its own name
    expected = "unproven_instance_data" if tool == "add_symbols" else "sheet_uses_unproven"
    assert expected in (result.get("code"), result.get("error")), result
    assert "give root_sch" not in result["reason"] and "second.kicad_sch" in result["reason"], result
    assert tool == "add_symbols" or "repair" in result["reason"], result
    assert child.read_bytes() == before


@pytest.mark.parametrize("tool", ["rotate_items", "assign_footprints", "add_symbols"])
def test_a_question_that_fails_refuses(tools, project, monkeypatch, tool):
    root, child = project

    def boom(*_args):
        raise OSError("disk gone")

    monkeypatch.setattr(sheet_uses, "_parts_of", boom)
    before = child.read_bytes()
    if tool == "rotate_items":
        result = _turn(tools, child)
    elif tool == "assign_footprints":
        result = tools[tool](str(root), dict.fromkeys(BOTH, FOOTPRINT))
    else:
        result = tools[tool](str(child), [{"lib_id": "Device:R", "x": 25.4, "y": 25.4, "ref": "R901"}])
    assert "sheet_uses_unproven" in (result.get("code"), result.get("error")) and "disk gone" in result["reason"], result
    assert child.read_bytes() == before


def test_further_top_sheets_that_cannot_be_asked_refuse(tools, ecc83, monkeypatch):
    def boom(*_args, **_kwargs):
        raise RuntimeError("no answer")

    monkeypatch.setattr(whole_sheets, "beyond_root", boom)
    result = tools["add_symbols"](str(ecc83), [{"lib_id": "Device:R", "x": 25.4, "y": 25.4, "ref": "R901"}])
    assert result.get("code") == "sheet_tree_incomplete" and "no answer" in result["reason"], result


def test_rename_property_names_both_parts(tools, project):
    root, child = project
    assert tools["set_properties"](str(child), [{"reference": "R201", "set": {"Code": "c"}}])["ok"]
    proposed = tools["propose_rename_property"](str(child), "Code", "Code2")
    assert proposed.get("ok") and _shared(proposed) == [BOTH], proposed
    done = tools["confirm_rename_property"](str(child), proposed["revision_token"])
    assert done.get("ok") and _shared(done) == [BOTH], done


def _second_project(root: Path, child: Path, suffix: str = "9") -> None:
    """A project ``second`` beside ``root`` that uses ``child`` too, its references those of the first with ``suffix``."""
    second = root.parent / "second.kicad_sch"
    top = write_layer.load(root)
    mine, other = top.find_children("uuid")[0].get_string(0), "99999999-0000-0000-0000-000000000001"
    write_layer.set_string(top.find_children("uuid")[0], 0, other)
    write_layer.save(top, second, sub_sheets=False)
    made = Path(project_toolset._project_create(str(root.parent.parent / "other"), "second")["schematic_path"])
    shutil.copyfile(made.with_suffix(".kicad_pro"), second.with_suffix(".kicad_pro"))
    sheet = write_layer.load(child)
    for symbol in sheet.find_children("symbol"):
        for instances in symbol.find_children("instances"):
            added = []
            for old in instances.find_children("project"):
                for path in old.find_children("path"):
                    if mine in (path.get_string(0) or ""):
                        new = copy.deepcopy(path)
                        write_layer.set_string(new, 0, path.get_string(0).replace(mine, other))
                        ref = new.find_children("reference")[0]
                        write_layer.set_string(ref, 0, ref.get_string(0) + suffix)
                        added.append(new)
            if added:
                instances.append(SExp.list("project", write_layer.string("second"), *added))
    write_layer.save(sheet, child)


def test_two_projects_that_share_a_sheet_each_take_their_own_references(tools, project):
    root, child = project
    _second_project(root, child)
    result = tools["assign_footprints"](str(root), dict.fromkeys(BOTH, FOOTPRINT))
    assert result.get("status") == "ok", result
    row = next(r for r in result["shared_symbols"] if "R201" in r["references"])
    assert {"R2019", "R3019"} <= set(row["references"]), result
    assert len(result["projects_sharing_the_sheet"]) == 2, result


def test_a_further_top_sheet_of_the_given_root_is_read(tools, ecc83, kicad_demos_dir, tmp_path):
    other = copy_demo(kicad_demos_dir, "complex_hierarchy", tmp_path / "c")
    for name in ("complex_hierarchy.kicad_sch", "ampli_ht.kicad_sch"):
        shutil.copyfile(other / name, ecc83.parent / name)
    _list(ecc83, ecc83.name, "complex_hierarchy.kicad_sch")
    result = tools["set_properties"](str(ecc83.parent / "ampli_ht.kicad_sch"), [{"reference": "R201", "set": {"Value": "X"}}], root_sch=str(ecc83))
    assert result.get("ok"), result
    assert _shared(result) == [BOTH] and "by_the_sheets_own_data" not in result["shared_symbols"][0], result


def test_a_child_that_two_projects_each_use_once_takes_its_own_references(tools, kicad_demos_dir, tmp_path):
    folder = copy_demo(kicad_demos_dir, "pic_programmer", tmp_path / "pic")
    root, child = folder / "pic_programmer.kicad_sch", folder / "pic_sockets.kicad_sch"
    _second_project(root, child)
    result = tools["assign_footprints"](str(child), {"U6": "Package_DIP:DIP-8_W7.62mm"})
    assert result.get("status") == "ok", result
    assert any({"U6", "U69"} <= set(row["references"]) for row in result["shared_symbols"]), result


def test_data_that_names_the_unread_project_refuses(tools, project):
    root, child = project
    sheet = write_layer.load(child)
    for symbol in sheet.find_children("symbol"):
        for instances in symbol.find_children("instances"):
            paths = [copy.deepcopy(p) for old in instances.find_children("project") for p in old.find_children("path")]
            instances.append(SExp.list("project", write_layer.string("second"), *paths))
    write_layer.save(sheet, child)
    _broken_project(root, root.parent, reaching=False)
    result = _turn(tools, child)
    assert result.get("code") == "sheet_uses_unproven", result


def test_an_unread_further_top_sheet_is_named(tools, project, monkeypatch):
    _root, child = project
    real = whole_sheets.read_project
    monkeypatch.setattr(whole_sheets, "read_project", lambda tree: real(tree)._replace(not_read=("further.kicad_sch: broken",)))
    result = _turn(tools, child)
    assert result.get("code") == "sheet_uses_unproven" and "further.kicad_sch" in result["reason"], result


def test_propose_move_region_names_both_parts(tools, project):
    _root, child = project
    result = tools["propose_move_region"](str(child), {"dx": 0, "dy": -2.54}, references=["R201"])
    assert result.get("ok"), result
    assert _shared(result) == [BOTH], result
