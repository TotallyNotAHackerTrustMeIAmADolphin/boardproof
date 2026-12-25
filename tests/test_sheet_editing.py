"""delete_* / move_* / set_property_positions (GitHub issue 84), with real kicad-cli.

The downstream project reworked a sheet of 36 symbols, about 107 wires and about 60 labels five
times in one day by resetting it to its skeleton, because the toolset could only add. These tests
build a small sheet through the tools (project_create, add_symbols, add_wires, add_labels,
add_junctions), change it in place, and read the result back from the file and from kicad-cli's
netlist. Pin positions are cross-checked against the netlist: a label placed exactly on a computed
pin position must put that pin on the label's net.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_authoring, sheet_editing, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from boardproof import sheet_tree


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


def _tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture
def tools() -> dict:
    return _tools()


def _wire(p1, p2):
    return {"p1": list(p1), "p2": list(p2), "route": "direct", "snap": False}


@pytest.fixture
def sheet(tmp_path, tools) -> Path:
    """R1 (50.8, 50.8), R2 (76.2, 50.8), C1 (101.6, 50.8), all upright. Pins: R1.1 (50.8, 46.99),
    R1.2 (50.8, 54.61), R2.1 (76.2, 46.99), R2.2 (76.2, 54.61). Net NETA joins R1.1 and R2.1 over a wire
    in three segments with the label NETA on the top segment; GNDX (two labels) joins R1.2 and R2.2
    through two stubs; C1 is placed and wired to nothing; one stray junction."""
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    sch = Path(made["schematic_path"])
    assert tools["add_symbols"](str(sch), [
        {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "10k"},
        {"lib_id": "Device:R", "x": 76.2, "y": 50.8, "ref": "R2", "value": "1k"},
        {"lib_id": "Device:C", "x": 101.6, "y": 50.8, "ref": "C1", "value": "1u"},
    ])["status"] == "ok"
    assert tools["add_wires"](str(sch), [
        _wire((50.8, 46.99), (50.8, 40.64)), _wire((50.8, 40.64), (76.2, 40.64)), _wire((76.2, 40.64), (76.2, 46.99)),
        _wire((50.8, 54.61), (50.8, 59.69)), _wire((76.2, 54.61), (76.2, 59.69)),
    ])["status"] == "ok"
    assert tools["add_labels"](str(sch), [
        {"kind": "label", "x": 63.5, "y": 40.64, "text": "NETA", "snap": False},
        {"kind": "label", "x": 50.8, "y": 59.69, "text": "GNDX", "snap": False},
        {"kind": "label", "x": 76.2, "y": 59.69, "text": "GNDX", "snap": False},
    ])["status"] == "ok"
    assert tools["add_junctions"](str(sch), [[120.65, 80.01]])["status"] == "ok"
    return sch


def _root(sch: Path):
    return write_layer.load(sch)


def _nodes(sch: Path, tag: str):
    return [c for c in _root(sch).children if not c.is_atom and c.name == tag]


def _symbol(sch: Path, ref: str):
    return next(s for s in _nodes(sch, "symbol") if sheet_editing._ref(s) == ref)


def _nets(sch: Path) -> dict:
    tree = sheet_authoring._require_tree(sheet_authoring.find_root(sch, None))
    return sheet_editing.read_nets(tree, sch, None)


def _bytes(sch: Path) -> dict:
    return {p.name: p.read_bytes() for p in sch.parent.iterdir() if p.is_file()}


def test_delete_wires_that_would_orphan_a_pin_is_refused_and_leaves_the_file_untouched(sheet):
    before = _bytes(sheet)
    result = sheet_editing.delete("wire", str(sheet), [{"region": [75, 54, 77, 60]}], None, remove_dangling=False,
                                  allow_connectivity_change=False, dry_run=False)
    assert result["ok"] is False and result["code"] == "connectivity_changed", result
    types = {c["type"] for c in result["connectivity"]["changes"]["items"]}
    assert {"split", "orphaned"} <= types, types
    assert _bytes(sheet) == before


def test_set_property_positions_text_says_the_result_is_short_by_default(tools):
    """Issue 193: the tool description and the skill say what the default result holds and that detail lists the rest."""
    from pathlib import Path as _P
    import inspect
    import boardproof.toolsets.schematic as mod
    src = " ".join(inspect.getsource(mod).split())
    assert "Returns a short result by default: count" in src and "detail true lists every entry" in src
    skill = " ".join((_P(__file__).resolve().parents[1] / ".claude" / "skills" / "kicad-schematic" / "SKILL.md").read_text(encoding="utf-8").split())
    assert "the default result is short: counts, every changed reference and the first 20 entries; `detail: true` lists every entry" in skill
    assert sheet_editing.PROPERTY_SAMPLE == 20


# --------------------------------------------------------------------------- self-checks


def test_the_reload_check_fires_on_a_corrupted_write(sheet, monkeypatch):
    real = write_layer.load
    before = _bytes(sheet)

    def corrupt(path):
        root = real(path)
        if ".tmp" in Path(path).name:
            root.children.pop()
        return root

    monkeypatch.setattr(write_layer, "load", corrupt)
    result = sheet_editing.delete("junction", str(sheet), [{"region": [100, 75, 125, 85]}], None, remove_dangling=False,
                                  allow_connectivity_change=False, dry_run=False)
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    monkeypatch.undo()
    assert _bytes(sheet) == before
    assert not [p for p in sheet.parent.iterdir() if p.name.endswith(".tmp")]


def _corrupted_write_is_refused(sheet, monkeypatch, tool, args):
    real = write_layer.load
    before = _bytes(sheet)

    def corrupt(path):
        root = real(path)
        if ".tmp" in Path(path).name:
            root.children.pop()
        return root

    monkeypatch.setattr(write_layer, "load", corrupt)
    result = _tools()[tool](str(sheet), *args)
    assert result["ok"] is False and result["code"] == "write_not_verified", (tool, result)
    monkeypatch.undo()
    assert _bytes(sheet) == before


def test_delete_symbols_corrupted_write_is_refused(sheet, monkeypatch):
    _corrupted_write_is_refused(sheet, monkeypatch, "delete_symbols", ([{"references": ["C1"]}],))


def test_delete_wires_corrupted_write_is_refused(sheet, monkeypatch):
    _corrupted_write_is_refused(sheet, monkeypatch, "delete_wires", ([{"net": "NETA"}], True))


def test_delete_labels_corrupted_write_is_refused(sheet, monkeypatch):
    _corrupted_write_is_refused(sheet, monkeypatch, "delete_labels", ([{"texts": ["NETA"]}], True))


def test_delete_junctions_corrupted_write_is_refused(sheet, monkeypatch):
    _corrupted_write_is_refused(sheet, monkeypatch, "delete_junctions", ([{"region": [100, 75, 125, 85]}],))


def test_move_symbols_corrupted_write_is_refused(sheet, monkeypatch):
    _corrupted_write_is_refused(sheet, monkeypatch, "move_symbols", ([{"references": ["C1"], "offset": [2.54, 0]}],))


def test_move_labels_corrupted_write_is_refused(sheet, monkeypatch):
    _corrupted_write_is_refused(sheet, monkeypatch, "move_labels", ([{"texts": ["NETA"], "offset": [-2.54, 0]}],))


def test_set_property_positions_corrupted_write_is_refused(sheet, monkeypatch):
    _corrupted_write_is_refused(sheet, monkeypatch, "set_property_positions", ([{"references": ["C1"], "properties": {"Value": {"angle": 90}}}],))


def test_the_staged_check_fires_when_the_mutation_touches_more_than_it_selected(sheet, monkeypatch):
    real = sheet_editing._remove

    def greedy(parent, doomed):
        extra = [c for c in parent.children if not c.is_atom and c.name == "wire"][:1]
        real(parent, [*doomed, *extra])

    monkeypatch.setattr(sheet_editing, "_remove", greedy)
    before = _bytes(sheet)
    result = sheet_editing.delete("junction", str(sheet), [{"region": [100, 75, 125, 85]}], None, remove_dangling=False,
                                  allow_connectivity_change=True, dry_run=False)
    assert result["ok"] is False and result["code"] == "write_not_verified" and "not selected" in result["reason"], result
    assert _bytes(sheet) == before


def test_the_connectivity_check_fires_when_the_comparison_is_blind(sheet, monkeypatch):
    """Mutation check of the guard (issue 100 item 5): the same delete is refused with the real comparison and
    goes through with the comparison disabled, so the test names the one line it guards."""
    before = _bytes(sheet)
    args = ("label", str(sheet), [{"texts": ["NETA"]}], None)
    kwargs = {"remove_dangling": False, "allow_connectivity_change": False, "dry_run": False}
    refused = sheet_editing.delete(*args, **kwargs)
    assert refused["ok"] is False and refused["code"] == "connectivity_changed", refused
    assert _bytes(sheet) == before
    monkeypatch.setattr(sheet_editing, "compare_nets", lambda *a, **k: [])
    blind = sheet_editing.delete(*args, **kwargs)
    assert blind["ok"] is True and _bytes(sheet) != before  # what the absence of the comparison looks like


def test_positions_change_but_instance_data_is_untouched_on_an_attached_sheet(tmp_path, tools):
    made = project_toolset._project_create(str(tmp_path / "tree"), "tree")
    root = Path(made["schematic_path"])
    assert tools["create_sheets"](str(root), [{"file": "child.kicad_sch"}])["status"] == "ok"
    child = root.parent / "child.kicad_sch"
    assert tools["add_symbols"](str(child), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "1k"},
                                             {"lib_id": "Device:R", "x": 76.2, "y": 50.8, "ref": "R2", "value": "1k"}])["status"] == "ok"
    assert tools["add_wires"](str(child), [_wire((50.8, 54.61), (76.2, 46.99))])["status"] == "ok"
    attach = tools["add_sheet_symbols"](str(root), [{"file": "child.kicad_sch", "name": "Child", "x": 101.6, "y": 50.8,
                                                      "pins": [{"name": "A", "direction": "input"}]}])
    assert attach["status"] == "ok", attach
    instances_before = [write_layer.serialise(s.find_children("instances")[0], compact=True) for s in _nodes(child, "symbol")]

    result = tools["move_symbols"](str(child), [{"references": ["R2"], "offset": [2.54, 2.54]}], root_sch=str(root))
    assert result["ok"] is True and result["connectivity"]["changed"] is False, result
    assert sheet_editing._at(_symbol(child, "R2"))[:2] == (78.74, 53.34)
    assert [write_layer.serialise(s.find_children("instances")[0], compact=True) for s in _nodes(child, "symbol")] == instances_before
    tree = sheet_tree.walk(root)
    comps = sheet_tree.netlist_components(root)
    assert sheet_tree.netlist_disagreement(tree, [c["ref"] for c in comps]) == []
    # and the same call without root_sch finds the project from the folder
    assert tools["delete_labels"](str(child), [{"texts": ["X"]}])["code"] == "not_found"


def test_get_symbol_pins_is_registered_read_only():
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    tool = next(t for t in mcp._tool_manager.list_tools() if t.name == "get_symbol_pins")  # type: ignore[attr-defined]
    assert tool.annotations.read_only_hint is True
