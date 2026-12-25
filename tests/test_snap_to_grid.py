"""snap_to_grid (GitHub issue 95): off-grid connection points moved onto the grid, with real kicad-cli.

The template project is built once through the tools (off the grid on purpose: R1 sits 0.1 mm and 0.05 mm
off, with a wire, a label and a no-connect marker on its pins, a floating junction and label off the grid,
two parts on the grid). Every test works on its own copy. Positions are read back from the raw ``(at ...)``
and ``(pts ...)`` nodes and the pin maths on them, never from a kicad_tools property.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_authoring, sheet_editing, sheet_grid, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests._fixture_copy import copy_fixture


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


@pytest.fixture(scope="module")
def template(tmp_path_factory) -> Path:
    tools = _tools()
    base = tmp_path_factory.mktemp("snap") / "proj"
    sch = Path(project_toolset._project_create(str(base), "demo")["schematic_path"])
    assert tools["add_symbols"](str(sch), [
        {"lib_id": "Device:R", "x": 50.9, "y": 50.75, "ref": "R1", "value": "10k"},
        {"lib_id": "Device:R", "x": 101.6, "y": 50.8, "ref": "R2", "value": "1k"},
        {"lib_id": "Device:R", "x": 127.0, "y": 50.8, "ref": "R3", "value": "2k"},
    ])["status"] == "ok"
    assert tools["add_wires"](str(sch), [{"p1": [50.9, 46.94], "p2": [50.9, 40.7], "route": "direct", "snap": False}])["status"] == "ok"
    assert tools["add_labels"](str(sch), [{"kind": "label", "x": 50.9, "y": 40.7, "text": "N1", "snap": False},
                                          {"kind": "label", "x": 86.4, "y": 20.3, "text": "FL", "snap": False}])["status"] == "ok"
    assert tools["add_no_connects"](str(sch), [{"references": ["R1"], "pins": ["2"]}])["status"] == "ok"
    assert tools["add_junctions"](str(sch), [[76.25, 50.85]])["status"] == "ok"
    return sch


@pytest.fixture
def sheet(template, tmp_path) -> Path:
    copy_fixture(template.parent, tmp_path / "p")
    return tmp_path / "p" / template.name


def _root(sch: Path):
    return write_layer.load(sch)


def _kids(sch: Path, tag: str):
    return [c for c in _root(sch).children if not c.is_atom and c.name == tag]


def _bytes(sch: Path) -> dict:
    return {p.name: p.read_bytes() for p in sch.parent.iterdir() if p.is_file()}


def _snap(sch: Path, **kw) -> dict:
    return _tools()["snap_to_grid"](str(sch), **kw)


# --------------------------------------------------------------------------- detect and move


def test_kicad_cli_reports_the_off_grid_points_before_and_not_after(sheet):
    """ERC is the reference the tool is the fix for: endpoint_off_grid before, none after."""
    def census(sch: Path):
        tree = sheet_authoring._require_tree(sheet_authoring.find_root(sch, None))
        import tempfile

        with tempfile.TemporaryDirectory(prefix="t95-erc-") as tmp:
            copied = sheet_authoring._copy_project(tree, [], Path(tmp) / "p")
            return {kind: n for (kind, _sev), n in sheet_authoring.erc_census(copied).items()}

    assert census(sheet).get("endpoint_off_grid", 0) > 0
    assert _snap(sheet)["ok"] is True
    assert "endpoint_off_grid" not in census(sheet)


# --------------------------------------------------------------------------- refusals


def test_a_snap_that_would_move_a_wire_end_off_its_pin_is_refused(sheet):
    """kinds without symbol: the wire end snaps away from the off-grid pin, the netlist comparison refuses."""
    before = _bytes(sheet)
    out = _snap(sheet, kinds=["wire"])
    assert out["ok"] is False and out["code"] == "connectivity_changed", out
    assert out["connectivity"]["changed"] is True and _bytes(sheet) == before
    assert "allow_connectivity_change" not in _tools()["snap_to_grid"].__code__.co_varnames


def test_a_missing_sheet_is_refused(tmp_path):
    assert _tools()["snap_to_grid"](str(tmp_path / "none.kicad_sch"))["code"] == "file_not_found"


def test_a_sheet_open_in_kicad_is_refused(sheet):
    sheet.with_name("~" + sheet.name + ".lck").write_text("{}")
    before = sheet.read_bytes()
    out = _snap(sheet)
    assert out["ok"] is False and out["code"] == "file_open_in_kicad" and sheet.read_bytes() == before


# --------------------------------------------------------------------------- the guards fire


def test_the_on_grid_scan_fires_when_a_point_is_snapped_to_the_wrong_place(sheet, monkeypatch):
    before = _bytes(sheet)
    monkeypatch.setattr(sheet_grid, "_snap_value", lambda value, grid: sheet_editing._snap(value, grid) + 0.1)
    out = _snap(sheet)
    assert out["ok"] is False and out["code"] == "write_not_verified" and out.get("check") == "on_grid_after", out
    assert _bytes(sheet) == before


def test_a_corrupted_write_is_refused_and_leaves_the_sheet_alone(sheet, monkeypatch):
    real = write_layer.load
    before = _bytes(sheet)

    def corrupt(path):
        root = real(path)
        if ".tmp" in Path(path).name:
            root.children.pop()
        return root

    monkeypatch.setattr(write_layer, "load", corrupt)
    out = _snap(sheet)
    assert out["ok"] is False and out["code"] == "write_not_verified", out
    monkeypatch.undo()
    assert _bytes(sheet) == before
    assert not [p for p in sheet.parent.iterdir() if p.name.endswith(".tmp")]


def test_the_staged_check_fires_when_the_call_touches_more_than_it_moved(sheet, monkeypatch):
    real = sheet_grid._scan

    def greedy(root, kinds, grid):
        symbol = next(c for c in root.children if not c.is_atom and c.name == "symbol" and sheet_editing._ref(c) == "R3")
        write_layer.set_string(symbol.find_children("property")[0], 1, "STRAY")
        return real(root, kinds, grid)

    monkeypatch.setattr(sheet_grid, "_scan", greedy)
    before = _bytes(sheet)
    out = _snap(sheet)
    assert out["ok"] is False and out["code"] == "write_not_verified", out
    assert _bytes(sheet) == before


# --------------------------------------------------------------------------- the tool text's other claims


def test_a_wire_over_pin_a_before_and_over_pin_b_after_is_refused(sheet, monkeypatch):
    """Equal counts per wire hide a swap: the crossing check compares (wire, point) after mapping the points that moved."""
    wire = sheet_editing._uuid(_kids(sheet, "wire")[0])
    calls = iter([{(wire, (101.6, 46.99))}, {(wire, (101.6, 54.61))}])
    monkeypatch.setattr(sheet_grid.sheet_orient, "_crossings", lambda *a, **k: next(calls))
    before = _bytes(sheet)
    out = _snap(sheet)
    assert out["ok"] is False and out["code"] == "snap_creates_connection" and out["crossings"], out
    assert _bytes(sheet) == before


def test_a_crossing_that_moves_with_its_point_is_mapped_not_new():
    moved = {(101.6, 46.99): (101.6, 47.0)}
    assert sheet_grid._fresh_crossings({("w", (101.6, 46.99))}, {("w", (101.6, 47.0))}, lambda x, y: moved.get((x, y), (x, y))) == []
