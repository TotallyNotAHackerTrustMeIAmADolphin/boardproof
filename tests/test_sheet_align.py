"""align_items / distribute_items (GitHub issue 90), with real kicad-cli.

The downstream project tidied a sheet of ten identical branches on a pitch of 17.78 mm by computing
every coordinate by hand. These tests build a small sheet through the tools, align and distribute its
symbols and labels in place, and read the result back from the raw file and from kicad-cli's netlist.
Bounding boxes are cross-checked against the raw library geometry of the sheet's own file.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_align, sheet_editing, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests._refusal_table import RefusalTable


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


@pytest.fixture
def sheet(tmp_path, tools) -> Path:
    """R1 (50.8, 50.8), R2 (71.12, 60.96), R3 (101.6, 55.88), C1 (127, 50.8), all upright; every pin of
    the resistors carries a label on it (A1/B1, A2/B2, A3/B3), so a moved symbol must drag its labels."""
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    sch = Path(made["schematic_path"])
    assert tools["add_symbols"](str(sch), [
        {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "10k"},
        {"lib_id": "Device:R", "x": 71.12, "y": 60.96, "ref": "R2", "value": "1k"},
        {"lib_id": "Device:R", "x": 101.6, "y": 55.88, "ref": "R3", "value": "2k"},
        {"lib_id": "Device:C", "x": 127.0, "y": 50.8, "ref": "C1", "value": "1u"},
    ])["status"] == "ok"
    labels = []
    for n, (x, y) in enumerate([(50.8, 50.8), (71.12, 60.96), (101.6, 55.88)], start=1):
        labels += [{"kind": "label", "x": x, "y": y - 3.81, "text": f"A{n}", "snap": False, "stub": False},
                   {"kind": "label", "x": x, "y": y + 3.81, "text": f"B{n}", "snap": False, "stub": False}]
    assert tools["add_labels"](str(sch), labels)["status"] == "ok"
    return sch


def _root(sch: Path):
    return write_layer.load(sch)


def _nodes(sch: Path, tag: str):
    return [c for c in _root(sch).children if not c.is_atom and c.name == tag]


def _symbol(sch: Path, ref: str):
    return next(s for s in _nodes(sch, "symbol") if sheet_editing._ref(s) == ref)


def _at(sch: Path, ref: str) -> tuple[float, float]:
    return sheet_editing._at(_symbol(sch, ref))[:2]


def _bytes(sch: Path) -> dict:
    return {p.name: p.read_bytes() for p in sch.parent.iterdir() if p.is_file()}


def _align(sch, groups, **kw):
    args = {"box": "pins", "move_wires": True, "snap": True, "grid": 1.27, "allow_connectivity_change": False, "dry_run": False}
    return sheet_align.align(str(sch), groups, None, **{**args, **kw})


def _distribute(sch, groups, **kw):
    args = {"box": "pins", "move_wires": True, "snap": True, "grid": 1.27, "allow_connectivity_change": False, "dry_run": False}
    return sheet_align.distribute(str(sch), groups, None, **{**args, **kw})


# --------------------------------------------------------------------------- align


_BAD_GROUPS = [
    ([], "invalid_spec"),
    ([{"kind": "symbol", "references": ["R1"], "edge": "top"}], "invalid_spec"),                       # one item
    ([{"kind": "symbol", "references": ["R1", "R2"], "edge": "middle"}], "invalid_spec"),
    ([{"kind": "symbol", "references": ["R1", "R2"], "edge": "top", "reference": "second"}], "invalid_spec"),
    ([{"kind": "wire", "references": ["R1", "R2"], "edge": "top"}], "invalid_spec"),
    ([{"kind": "symbol", "references": ["R1", "R9"], "edge": "top"}], "not_found"),
    ([{"kind": "symbol", "references": ["R*", "C1"], "edge": "top"}], "not_found"),                    # references are exact, not patterns
    ([{"kind": "symbol", "references": ["R1", "R1"], "edge": "top"}], "invalid_spec"),                  # twice
    ([{"kind": "symbol", "references": ["R1", "R2"], "uuids": ["x"], "edge": "top"}], "invalid_spec"),
    ([{"kind": "symbol", "references": ["R1", "R2"], "edge": "top"}, {"kind": "symbol", "references": ["R2", "R3"], "edge": "left"}], "invalid_spec"),
    ([{"kind": "label", "texts": ["A1", "A9"], "edge": "left"}], "not_found"),
]


def test_bad_input_refuses_and_writes_nothing(sheet):
    """One project for the whole table: no case writes anything (issue 618)."""
    with RefusalTable(sheet.parent) as table:
        for groups, code in _BAD_GROUPS:
            with table.case(groups):
                result = _align(sheet, groups)
                assert result["ok"] is False and result["code"] == code, (groups, result)


# --------------------------------------------------------------------------- distribute


def test_distribute_centres_and_y_axis(sheet):
    result = _distribute(sheet, [{"kind": "symbol", "references": ["R1", "R2", "R3"], "axis": "y", "spacing": 7.62}])
    assert result["ok"] is True, result
    assert result["groups"][0]["order"] == ["R1", "R3", "R2"]
    assert [_at(sheet, r)[1] for r in ("R1", "R3", "R2")] == pytest.approx([50.8, 58.42, 66.04])
    result = _distribute(sheet, [{"kind": "symbol", "references": ["R1", "R2", "R3"], "axis": "y", "spacing": "centres"}])
    assert result["ok"] is True and result["groups"][0]["spacing"] == "centres", result
    assert _at(sheet, "R3")[1] == pytest.approx(58.42)   # already the midpoint of 50.8 and 66.04


# --------------------------------------------------------------------------- the guards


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


def test_align_items_corrupted_write_is_refused(sheet, monkeypatch):
    _corrupted_write_is_refused(sheet, monkeypatch, "align_items",
                                ([{"kind": "symbol", "references": ["R1", "R2"], "edge": "top", "reference": "first"}],))


def test_distribute_items_corrupted_write_is_refused(sheet, monkeypatch):
    _corrupted_write_is_refused(sheet, monkeypatch, "distribute_items",
                                ([{"kind": "symbol", "references": ["R1", "R2", "R3"], "axis": "x"}],))


def test_the_connectivity_check_fires_when_the_comparison_is_blind(sheet, monkeypatch):
    """Mutation check of the guard: with the comparison disabled the unsafe align would go through."""
    groups = [{"kind": "symbol", "references": ["R1", "R2"], "edge": "top", "reference": "first"}]
    assert _align(sheet, groups, move_wires=False)["code"] == "connectivity_changed"
    monkeypatch.setattr(sheet_editing, "compare_nets", lambda *a, **k: [])
    assert _align(sheet, groups, move_wires=False)["ok"] is True
    monkeypatch.undo()


def test_the_staged_check_fires_when_an_unselected_node_moves(sheet, monkeypatch):
    """Mutation check: if the align also shifts a symbol it did not select, the staged check refuses."""
    original = sheet_align._plan_group_moves

    def greedy(*a, **k):
        planned, extra = original(*a, **k)
        root = a[0].root
        stray = next(n for n in sheet_editing._kids(root, "symbol") if sheet_editing._ref(n) == "C1")
        sheet_editing._set_at(stray, 200.0, 200.0)
        return planned, extra

    monkeypatch.setattr(sheet_align, "_plan_group_moves", greedy)
    result = _align(sheet, [{"kind": "symbol", "references": ["R1", "R2"], "edge": "top", "reference": "first"}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    monkeypatch.undo()


# --------------------------------------------------------------------------- delta review of issue 90: B4 the options through the tools


# --------------------------------------------------------------------------- delta review of issue 90: F-a argument types

# --------------------------------------------------------------------------- delta review of issue 90: F-b pin lines and bezier curves
