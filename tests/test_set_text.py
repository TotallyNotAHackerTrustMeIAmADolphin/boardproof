"""set_text (GitHub issue 114): change the text of existing labels and free text objects.

Fixtures are built through the tools and through ``write_layer`` on ``tmp_path`` copies; nothing
here edits KiCad text. Free text objects have no creating tool, so a test adds one to the loaded
tree and saves it through the write layer.
"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_authoring, sheet_editing, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests._refusal_table import RefusalTable

SExp = write_layer.SExp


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


def _add_free_text(sch: Path, text: str, x: float, y: float, uuid: str) -> None:
    """A free text object, built from a label's effects, saved through the write layer."""
    root = write_layer.load(sch)
    effects = next(c for c in root.children if not c.is_atom and c.name == "label").find_children("effects")[0]
    root.children.append(SExp.list(
        "text", write_layer.string(text), SExp.list("exclude_from_sim", write_layer.symbol("no")),
        SExp.list("at", write_layer.number(x), write_layer.number(y), write_layer.number(0)),
        copy.deepcopy(effects), SExp.list("uuid", write_layer.string(uuid))))
    write_layer.save(root, sch)


@pytest.fixture
def sheet(tmp_path, tools) -> Path:
    """R1 and R2 joined by NETA (label on the top segment); GNDX (two labels) joins their other pins;
    a global label GLOB and a free text NOTE on the sheet."""
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    sch = Path(made["schematic_path"])
    assert tools["add_symbols"](str(sch), [
        {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "10k"},
        {"lib_id": "Device:R", "x": 76.2, "y": 50.8, "ref": "R2", "value": "1k"},
    ])["status"] == "ok"
    assert tools["add_wires"](str(sch), [
        _wire((50.8, 46.99), (50.8, 40.64)), _wire((50.8, 40.64), (76.2, 40.64)), _wire((76.2, 40.64), (76.2, 46.99)),
        _wire((50.8, 54.61), (50.8, 59.69)), _wire((76.2, 54.61), (76.2, 59.69)),
    ])["status"] == "ok"
    assert tools["add_labels"](str(sch), [
        {"kind": "label", "x": 63.5, "y": 40.64, "text": "NETA", "snap": False},
        {"kind": "label", "x": 50.8, "y": 59.69, "text": "GNDX", "snap": False},
        {"kind": "label", "x": 76.2, "y": 59.69, "text": "GNDX", "snap": False},
        {"kind": "global", "x": 120.65, "y": 30.48, "text": "GLOB", "snap": False},
    ])["status"] == "ok"
    _add_free_text(sch, "NOTE", 100.33, 90.17, "11111111-2222-3333-4444-555555555555")
    return sch


def _bytes(sch: Path) -> dict:
    return {p.name: p.read_bytes() for p in sch.parent.iterdir() if p.is_file()}


# --------------------------------------------------------------------------- refusals


_REFUSED = [
    ([{"kind": "label", "old_text": "NOPE", "text": "X"}], "not_found"),
    ([{"uuid": "00000000-0000-0000-0000-000000000000", "text": "X"}], "not_found"),
    ([{"kind": "label", "old_text": "GNDX", "point": [1, 1], "text": "X"}], "not_found"),
    ([{"kind": "global", "old_text": "NETA", "text": "X"}], "not_found"),
    ([{"kind": "label", "old_text": "GNDX", "text": "X"}], "ambiguous"),
    ([], "invalid_spec"),
    ("NETA", "invalid_spec"),
    ([{"kind": "label", "old_text": "NETA"}], "invalid_spec"),
    ([{"kind": "label", "text": "X"}], "invalid_spec"),
    ([{"kind": "wire", "old_text": "NETA", "text": "X"}], "invalid_spec"),
    ([{"kind": "label", "old_text": "NETA", "text": "X", "color": "red"}], "invalid_spec"),
    ([{"kind": "label", "old_text": "NETA", "text": 5}], "invalid_spec"),
    ([{"kind": "label", "old_text": "NETA", "text": "A\nB"}], "invalid_spec"),
    ([{"kind": "label", "old_text": "NETA", "text": "A\x01B"}], "invalid_spec"),
    ([{"kind": "label", "old_text": "NETA", "point": [1], "text": "X"}], "invalid_spec"),
    ([{"kind": "label", "old_text": "NETA", "text": "X"}, {"kind": "label", "old_text": "NETA", "text": "Y"}], "invalid_spec"),
    ([{"kind": "label", "old_text": "NETA", "text": ""}], "empty_text"),
    ([{"kind": "text", "old_text": "NOTE", "text": "   "}], "empty_text"),
]


def test_a_refusal_names_its_code_and_writes_nothing(sheet, tools):
    """One project for the whole table: no case writes anything (issue 618)."""
    with RefusalTable(sheet.parent) as table:
        for items, code in _REFUSED:
            with table.case(items):
                result = tools["set_text"](str(sheet), items, allow_connectivity_change=True)
                assert result["ok"] is False and result["code"] == code, (items, result)


# --------------------------------------------------------------------------- self-checks


def test_a_corrupted_write_is_refused_and_leaves_the_sheet_alone(sheet, monkeypatch):
    real = write_layer.load
    before = _bytes(sheet)

    def corrupt(path):
        root = real(path)
        if ".tmp" in Path(path).name:
            root.children.pop()
        return root

    monkeypatch.setattr(write_layer, "load", corrupt)
    result = _tools()["set_text"](str(sheet), [{"kind": "text", "old_text": "NOTE", "text": "X"}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    monkeypatch.undo()
    assert _bytes(sheet) == before
    assert not [p for p in sheet.parent.iterdir() if p.name.endswith(".tmp")]


def test_the_staged_check_fires_when_the_change_touches_more_than_it_selected(sheet, monkeypatch):
    """A set_string that also renames a symbol's first property is caught before anything is written."""
    real_set = write_layer.set_string
    real_nodes = sheet_editing._text_nodes
    seen: dict = {}

    def nodes(s):
        seen["root"] = s.root
        return real_nodes(s)

    def greedy(node, index, value):
        real_set(node, index, value)
        symbol = next(c for c in seen["root"].children if not c.is_atom and c.name == "symbol")
        real_set(symbol.find_children("property")[0], 1, "STRAY")

    before = _bytes(sheet)
    monkeypatch.setattr(sheet_editing, "_text_nodes", nodes)
    monkeypatch.setattr(write_layer, "set_string", greedy)
    result = _tools()["set_text"](str(sheet), [{"kind": "text", "old_text": "NOTE", "text": "X"}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert _bytes(sheet) == before


def test_the_connectivity_guard_fires_even_when_the_netlist_sees_no_rename(sheet, tools, monkeypatch):
    """A label rename is listed as label_renamed on its own, so a netlist that shows no change cannot let it through."""
    monkeypatch.setattr(sheet_editing, "compare_nets", lambda *a, **k: [])
    before = _bytes(sheet)
    result = tools["set_text"](str(sheet), [{"kind": "label", "old_text": "NETA", "text": "NETB"}])
    assert result["ok"] is False and result["code"] == "connectivity_changed", result
    assert [c["type"] for c in result["connectivity"]["changes"]["items"]] == ["label_renamed"]
    assert _bytes(sheet) == before


@pytest.mark.parametrize(("text", "code"), [
    ("\u200b", "empty_text"), ("\ufeff ", "empty_text"), ("\u3164", "empty_text"), ("\u2800\u115f\u1160\uffa0", "empty_text"),
    ("a" * (sheet_editing.MAX_TEXT_LEN + 1), "invalid_spec"),
])
def test_the_check_refuses_invisible_or_overlong_text(text, code):
    with pytest.raises(sheet_authoring.SheetAuthoringError) as err:
        sheet_editing._check_text_items([{"kind": "text", "old_text": "NOTE", "text": text}])
    assert err.value.code == code


def test_the_check_keeps_text_at_the_cap_and_visible_text_beside_a_format_character():
    sheet_editing._check_text_items([{"kind": "text", "old_text": "NOTE", "text": "a" * sheet_editing.MAX_TEXT_LEN},
                                     {"kind": "text", "old_text": "X", "text": "\u200bA"}])
