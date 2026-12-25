"""Reference numbers of add_labels kind power: the tree scan's guards, fail-closed reads, PWR_FLAG, project name
(GitHub issue 183, former issue 141). Fixtures are built through the tools on ``tmp_path``; the unreadable child is a
child file deleted after it was attached (no sheet text is edited)."""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_authoring, symbol_libs, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset

PIN = [{"name": "A", "direction": "input"}]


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


def _refs(sheet: Path) -> list[str]:
    out = []
    for s in [c for c in write_layer.load(sheet).children if not c.is_atom and c.name == "symbol"]:
        out += [p.get_string(1) for p in s.find_children("property") if p.get_string(0) == "Reference"]
    return [r for r in out if r.startswith("#")]


def _tree(tmp_path, name, attach=True):
    root = Path(project_toolset._project_create(str(tmp_path / name), "demo")["schematic_path"])
    assert sheet_authoring.create_sheets(str(root), [{"file": "a.kicad_sch"}])["status"] == "ok"
    if attach:
        assert sheet_authoring.add_sheet_symbols(
            str(root), [{"file": "a.kicad_sch", "name": "A", "x": 101.6, "y": 50.8, "pins": PIN}])["status"] == "ok"
    return root, root.parent / "a.kicad_sch"


def _power(kind_text="power:GND"):
    return [{"kind": "power", "text": kind_text, "x": 50.8, "y": 50.8}]


def test_an_orphan_sheet_does_not_raise_the_number_of_the_tree(tmp_path):
    tools = _tools()
    root, orphan = _tree(tmp_path, "o", attach=False)
    assert tools["add_symbols"](str(orphan), [{"lib_id": "power:GND", "x": 50.8, "y": 50.8, "ref": "#PWR0900"}])["status"] == "ok"
    assert tools["add_labels"](str(root), _power())["status"] == "ok"
    assert _refs(root) == ["#PWR01"]


def test_a_sheet_the_root_does_not_reach_numbers_from_itself_only(tmp_path):
    tools = _tools()
    root, orphan = _tree(tmp_path, "p", attach=False)
    assert tools["add_symbols"](str(root), [{"lib_id": "power:GND", "x": 50.8, "y": 50.8, "ref": "#PWR0603"}])["status"] == "ok"
    assert tools["add_labels"](str(orphan), _power())["status"] == "ok"
    assert _refs(orphan) == ["#PWR01"]


def test_an_unreadable_child_refuses_instead_of_numbering_from_one_sheet(tmp_path):
    tools = _tools()
    root, sub = _tree(tmp_path, "u")
    assert tools["add_symbols"](str(sub), [{"lib_id": "power:GND", "x": 50.8, "y": 50.8, "ref": "#PWR0603"}])["status"] == "ok"
    sub.unlink()  # the child the root's sheet symbol names is gone: the tree does not read whole
    before = root.read_bytes()
    got = tools["add_labels"](str(root), _power())
    assert got["status"] == "incomplete" and got["code"] == "unproven_instance_data", got
    assert "sheet tree" in got["reason"] and "nothing was written" in got["reason"], got
    assert root.read_bytes() == before


def test_a_tree_file_that_fails_to_load_refuses(tmp_path, monkeypatch):
    tools = _tools()
    root, sub = _tree(tmp_path, "l")
    real = write_layer.load

    def flaky(p, *a, **k):
        if Path(p).name == sub.name:
            raise OSError("locked")
        return real(p, *a, **k)

    monkeypatch.setattr(write_layer, "load", flaky)
    got = tools["add_labels"](str(root), _power())
    assert got["status"] == "incomplete" and got["code"] == "unproven_instance_data", got
    assert "nothing was written" in got["reason"], got


def test_pwr_flag_gets_a_flg_reference_counted_apart_from_pwr(tmp_path):
    tools = _tools()
    root, sub = _tree(tmp_path, "f")
    assert tools["add_labels"](str(sub), _power()[:1] + [
        {"kind": "power", "text": "power:PWR_FLAG", "x": 76.2, "y": 50.8}])["status"] == "ok"
    assert tools["add_symbols"](str(root), [{"lib_id": "power:PWR_FLAG", "x": 50.8, "y": 76.2, "ref": "#FLG0104"}])["status"] == "ok"
    assert tools["add_labels"](str(sub), [{"kind": "power", "text": "power:PWR_FLAG", "x": 101.6, "y": 50.8}])["status"] == "ok"
    assert _refs(sub) == ["#PWR01", "#FLG01", "#FLG0105"], _refs(sub)


def test_the_root_sheet_names_its_project_in_the_instance_data(tmp_path):
    tools = _tools()
    root, _sub = _tree(tmp_path, "n", attach=False)
    assert tools["add_labels"](str(root), _power())["status"] == "ok"
    names = [pr.get_string(0) for s in write_layer.load(root).children if not s.is_atom and s.name == "symbol"
             for i in s.find_children("instances") for pr in i.find_children("project")]
    assert names == ["demo"], names


def test_a_sub_sheet_with_its_own_project_file_is_numbered_from_the_parent_tree(tmp_path):
    import shutil

    tools = _tools()
    root, sub = _tree(tmp_path, "own")
    assert tools["add_symbols"](str(root), [{"lib_id": "power:GND", "x": 50.8, "y": 50.8, "ref": "#PWR0603"}])["status"] == "ok"
    shutil.copy(root.with_suffix(".kicad_pro"), sub.with_suffix(".kicad_pro"))  # what KiCad leaves when a sub-sheet is opened alone
    got = tools["add_labels"](str(sub), _power())
    assert got["status"] == "ok", got
    assert _refs(sub) == ["#PWR0604"], _refs(sub)


def test_a_sub_sheet_with_its_own_project_file_does_not_repeat_a_root_reference(tmp_path):
    import shutil

    tools = _tools()
    root, sub = _tree(tmp_path, "own2")
    assert tools["add_symbols"](str(root), [{"lib_id": "power:GND", "x": 50.8, "y": 50.8, "ref": "#PWR01"}])["status"] == "ok"
    shutil.copy(root.with_suffix(".kicad_pro"), sub.with_suffix(".kicad_pro"))
    assert tools["add_labels"](str(sub), _power())["status"] == "ok"
    assert _refs(sub) == ["#PWR02"], _refs(sub)


def _scan_with(monkeypatch, tmp_path, found=None, raises=None):
    sheet = tmp_path / "s.kicad_sch"  # never read: discover_projects is replaced

    def fake(_path):
        if raises:
            raise raises
        return found

    monkeypatch.setattr(sheet_authoring, "discover_projects", fake)
    return schematic_toolset._highest_power_numbers(sheet)


def test_the_scan_refuses_a_project_around_the_sheet_that_does_not_read_whole(monkeypatch, tmp_path):
    with pytest.raises(schematic_toolset._ReferenceScanUnreadable, match="does not read whole"):
        _scan_with(monkeypatch, tmp_path, {"contains": [], "excluded": [], "unreadable": ["/p/x.kicad_sch: sheet file missing"]})


def test_the_scan_refuses_two_projects_holding_the_sheet(monkeypatch, tmp_path):
    class T:
        files: list = []

    with pytest.raises(schematic_toolset._ReferenceScanUnreadable, match="several projects"):
        _scan_with(monkeypatch, tmp_path, {"contains": [("/a/a.kicad_sch", T()), ("/b/b.kicad_sch", T())], "excluded": [], "unreadable": []})


def test_the_scan_refuses_when_the_project_lookup_raises(monkeypatch, tmp_path):
    with pytest.raises(schematic_toolset._ReferenceScanUnreadable, match="could not be looked up"):
        _scan_with(monkeypatch, tmp_path, raises=RuntimeError("boom"))


def test_a_flag_symbol_of_a_project_library_is_numbered_as_a_flag(tmp_path):
    import shutil

    tools = _tools()
    root = Path(project_toolset._project_create(str(tmp_path / "lib"), "demo")["schematic_path"])
    power = next(d / "power.kicad_sym" for d in schematic_toolset.symbol_libs.kicad_symbol_dirs() if (d / "power.kicad_sym").is_file())
    shutil.copy(power, root.parent / "myflags.kicad_sym")  # a copy of KiCad's file: its PWR_FLAG carries Reference #FLG
    table = write_layer.parse_string(
        '(sym_lib_table (version 7) (lib (name "myflags")(type "KiCad")(uri "${KIPRJMOD}/myflags.kicad_sym")(options "")(descr "")))')
    write_layer.save_bytes(table.to_string().encode("utf-8"), root.parent / "sym-lib-table", verify=lambda tmp: None)
    got = tools["add_labels"](str(root), [{"kind": "power", "text": "myflags:PWR_FLAG", "x": 50.8, "y": 50.8},
                                          {"kind": "power", "text": "power:GND", "x": 76.2, "y": 50.8}])
    assert got["status"] == "ok", got
    assert _refs(root) == ["#FLG01", "#PWR01"], _refs(root)


def test_a_library_symbol_that_fails_to_load_is_a_structured_refusal(tmp_path, monkeypatch):
    from kicad_tools.schematic.models.schematic import Schematic

    root = Path(project_toolset._project_create(str(tmp_path / "bad"), "demo")["schematic_path"])

    def boom(self, lib_id):
        raise RuntimeError("library file damaged")

    monkeypatch.setattr(Schematic, "_load_symbol_def", boom)
    monkeypatch.setattr(symbol_libs, "_global_tables", list)  # a user's global table would name the file, and the patched lookup is not used
    before = root.read_bytes()
    got = _tools()["add_labels"](str(root), _power())
    assert got["status"] == "incomplete" and got["code"] == "reference_prefix_unknown", got
    assert "library file damaged" in got["reason"] and root.read_bytes() == before


def test_a_definition_without_a_reference_field_reports_the_prefix_unknown(tmp_path, monkeypatch):
    from kicad_tools.schematic.models.symbol import SymbolDef

    root = Path(project_toolset._project_create(str(tmp_path / "noref"), "demo")["schematic_path"])
    monkeypatch.setattr(SymbolDef, "get_embedded_sexp", lambda self, *a, **k: '(symbol "GND")')
    got = _tools()["add_labels"](str(root), _power())
    assert got["status"] == "incomplete" and got["code"] == "reference_prefix_unknown", got
    assert "no Reference field" in got["reason"]
