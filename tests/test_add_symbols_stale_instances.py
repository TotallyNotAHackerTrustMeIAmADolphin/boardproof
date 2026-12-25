"""add_symbols failed with write_not_verified on a sheet that holds stale instance data (GitHub issue 107).

Reproduction (a downstream two-sheet design, KiCad 10.0.7): ``add_symbols`` of one resistor on an
attached sub-sheet refused with "7 node(s) of <sheet> would not survive the write: symbol:<uuid>, ...".
Cause, read from the raw S-expressions of that sheet: eight of its symbols carried
``(instances (project .. (path "/<the sheet's own uuid>" ..)))`` although the sheet is used below the root
(placed while the sheet was alone, or copied in by hand). ``add_symbols`` re-keys instance data from the
sheet's own uuid to the use path(s) (issue 79) and did so for the symbols that were already there, so
the "tools only add" token check (build ticket 38) saw those symbols changed and refused. The fix re-keys
only the symbols the call adds, as the tool text says; the refusals name check, subjects, expected and actual.

Fixtures are built through the tools and the write layer on ``tmp_path`` (never a raw text edit).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_authoring, write_layer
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


def _spec(file: str, name: str, y: float) -> dict:
    return {"file": file, "name": name, "x": 101.6, "y": y, "pins": PIN}


def _symbols(sheet: Path) -> list:
    return [c for c in write_layer.load(sheet).children if not c.is_atom and c.name == "symbol"]


def _instance_paths(sheet: Path) -> dict[str, list[str]]:
    found = {}
    for symbol in _symbols(sheet):
        ref = [p for p in symbol.find_children("property") if p.get_string(0) == "Reference"][0].get_string(1)
        found[ref] = [path.get_string(0) for inst in symbol.find_children("instances")
                      for proj in inst.find_children("project") for path in proj.find_children("path")]
    return found


def test_the_reload_check_of_the_sheet_tools_names_the_node_it_lost(tmp_path, monkeypatch):
    """create_sheets' reload self-check, fed a write that lost the last node, names the check, the
    node and the direction (expected as written, not read back)."""
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    root = Path(made["schematic_path"])
    real = write_layer.load

    def corrupt(path):
        loaded = real(path)
        if ".tmp" in Path(path).name:
            loaded.children.pop()
        return loaded

    monkeypatch.setattr(write_layer, "load", corrupt)
    result = sheet_authoring.create_sheets(str(root), [{"file": "a.kicad_sch"}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert result["check"] == "reload_equals_serialised"
    assert "reload_equals_serialised" in result["reason"] and "not read back" in result["reason"]
    assert "a.kicad_sch" in result["reason"]


def test_add_symbols_lists_no_stale_symbols_on_a_clean_sheet(tmp_path):
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    root = Path(made["schematic_path"])
    result = _tools()["add_symbols"](str(root), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "1k"}])
    assert result["status"] == "ok" and result["stale_instance_symbols"] == []


# ---- the sheet_editing reload checks (B1): a write that does not read back names check and node


@pytest.fixture
def labelled_sheet(tmp_path) -> Path:
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    root = Path(made["schematic_path"])
    placed = _tools()["add_labels"](str(root), [{"kind": "label", "text": "NETX", "x": 50.8, "y": 50.8}])
    assert placed["status"] == "ok", placed
    return root


def _delete_label(sheet: Path) -> dict:
    return _tools()["delete_labels"](str(sheet), [{"texts": ["NETX"]}], allow_connectivity_change=True)


def test_sheet_editing_verify_callback_names_the_check_and_the_node(labelled_sheet, monkeypatch):
    """`_expected_verify`: the temporary file read back is not the tree that was serialised."""
    real = write_layer.load

    def corrupt(path):
        loaded = real(path)
        # the temporary sibling of the real sheet only: the netlist check saves scratch copies elsewhere
        if Path(path).parent == labelled_sheet.parent and ".tmp" in Path(path).name and loaded.children:
            loaded.children.pop()
        return loaded

    monkeypatch.setattr(write_layer, "load", corrupt)
    before = labelled_sheet.read_bytes()
    result = _delete_label(labelled_sheet)
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert result["check"] == "reload_equals_serialised"
    assert "did not reload as the edited tree" in result["reason"] and "not read back" in result["reason"]
    assert labelled_sheet.read_bytes() == before


def test_sheet_editing_final_reload_names_the_check_and_the_node(labelled_sheet, monkeypatch):
    """`_run`'s own read-back of the replaced file (the temporary file verified fine)."""
    real_load, real_save, armed = write_layer.load, write_layer.save, []

    def save(root, path, **kw):
        out = real_save(root, path, **kw)
        if Path(path) == labelled_sheet:  # not the scratch copies of the connectivity check
            armed.append(True)
        return out

    def corrupt(path):
        loaded = real_load(path)
        if armed and Path(path) == labelled_sheet and loaded.children:
            loaded.children.pop()
        return loaded

    monkeypatch.setattr(write_layer, "save", save)
    monkeypatch.setattr(write_layer, "load", corrupt)
    result = _delete_label(labelled_sheet)
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert result["check"] == "reload_equals_serialised"
    assert "does not read back as the edited tree" in result["reason"] and "not read back" in result["reason"]


def test_add_symbols_description_states_the_stale_cap():
    mcp = MCPServer("t")
    schematic_toolset.build(mcp)
    (tool,) = [t for t in mcp._tool_manager.list_tools() if t.name == "add_symbols"]  # type: ignore[attr-defined]
    text = " ".join(tool.description.split())
    assert "stale_instance_symbols lists its first 20 references with stale_instance_symbols_count" in text
    assert "(references, first 20 unless detail=true, with stale_instance_symbols_count;" in text
