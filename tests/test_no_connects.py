"""add_no_connects and delete_no_connects (GitHub issue 113), with real kicad-cli.

A connector with two wired pins and six open ones is built through the tools; kicad-cli's ERC must
show pin_not_connected for the open pins before and none for the marked ones after, and the netlist
must be the same before and after. Pin points are never taken from a convenience property: the
markers are checked against the raw ``(at ...)`` of the sheet and, above all, against ERC, which
only stops reporting a pin when the marker sits exactly on it. Each guard has a mutation check.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import kicad_cli, no_connects, sheet_authoring, sheet_editing, write_layer
from boardproof.toolsets import project as project_toolset
from tests.test_sheet_editing import _bytes, _nets, _nodes, _tools
from tests._fixture_copy import copy_fixture
from tests._refusal_table import RefusalTable


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture
def tools() -> dict:
    return _tools()


def _erc(sch: Path, tmp_path: Path, kind: str = "pin_not_connected") -> int:
    copy = tmp_path / f"erc{len(list(tmp_path.glob('erc*')))}"
    copy_fixture(sch.parent, copy)
    census = sheet_authoring.erc_census(copy / sch.name)
    return sum(n for (t, _s), n in census.items() if t == kind)


def _markers(sch: Path) -> list[tuple[float, float]]:
    return sorted(sheet_editing._at(n)[:2] for n in _nodes(sch, "no_connect"))


@pytest.fixture
def board(tmp_path, tools) -> Path:
    """J1 (8-pin connector) with pins 1 and 2 wired to labelled stubs; pins 3 to 8 open."""
    made = project_toolset._project_create(str(tmp_path / "proj"), "nc")
    sch = Path(made["schematic_path"])
    assert tools["add_symbols"](str(sch), [
        {"lib_id": "Connector_Generic:Conn_01x08", "x": 50.8, "y": 63.5, "ref": "J1", "value": "Conn"},
    ])["status"] == "ok"
    pins = _pin_points(sch, tools, "J1")
    for number, net in (("1", "NETA"), ("2", "NETB")):
        x, y = pins[number]
        assert tools["add_wires"](str(sch), [{"p1": [x, y], "p2": [x - 5.08, y], "route": "direct", "snap": False}])["status"] == "ok"
        assert tools["add_labels"](str(sch), [{"kind": "label", "x": x - 5.08, "y": y, "text": net, "snap": False}])["status"] == "ok"
    return sch


def _pin_points(sch: Path, tools, ref: str) -> dict[str, tuple[float, float]]:
    entry = tools["get_symbol_pins"](str(sch), [ref])["symbols"][0]
    return {p["number"]: (p["x"], p["y"]) for p in entry["pins"]}


# --------------------------------------------------------------------------- add


def test_fixture_has_open_pins_in_erc(board, tmp_path):
    assert _erc(board, tmp_path) == 6


def test_add_unconnected_leaves_no_pin_not_connected_and_changes_no_net(board, tools, tmp_path):
    before_nets = _nets(board)
    pins = _pin_points(board, tools, "J1")
    result = tools["add_no_connects"](str(board), [{"references": ["J1"]}])
    assert result["ok"] is True and result["written"] is True and result["count"] == 6, result
    assert result["connectivity"]["changed"] is False
    assert [e["pin"] for e in result["added"]] == ["3", "4", "5", "6", "7", "8"]
    # the raw (at ...) of each marker is the pin point
    assert _markers(board) == sorted(pins[str(n)] for n in range(3, 9))
    assert _erc(board, tmp_path) == 0
    assert _nets(board) == before_nets


def test_dry_run_writes_nothing_and_reports_would_add(board, tools):
    before = _bytes(board)
    result = tools["add_no_connects"](str(board), [{"references": ["J1"], "pins": ["3", "4"]}], dry_run=True)
    assert result["ok"] is True and result["written"] is False and len(result["would_add"]) == 2, result
    assert _bytes(board) == before


def test_a_second_call_skips_existing_markers_and_writes_nothing(board, tools):
    assert tools["add_no_connects"](str(board), [{"references": ["J1"]}])["ok"] is True
    before = _bytes(board)
    result = tools["add_no_connects"](str(board), [{"references": ["J1"]}])
    assert result["ok"] is True and result["count"] == 0 and result["written"] is False, result
    assert _bytes(board) == before
    explicit = tools["add_no_connects"](str(board), [{"references": ["J1"], "pins": ["3"]}])
    assert explicit["count"] == 0 and [e["pin"] for e in explicit["already_marked"]] == ["3"], explicit


def test_a_wired_pin_is_refused_as_pin_connected_and_nothing_is_written(board, tools):
    before = _bytes(board)
    result = tools["add_no_connects"](str(board), [{"references": ["J1"], "pins": ["3", "1"]}])
    assert result["ok"] is False and result["code"] == "pin_connected", result
    assert any(p.startswith("J1.1") for p in result["pins"])
    assert _bytes(board) == before


_MISSING = [
    [{"references": ["J9"]}],
    [{"references": ["J1"], "pins": ["3", "99"]}],
    [{"uuids": ["nope"]}],
]


def test_a_missing_reference_pin_or_uuid_refuses_the_whole_call(board, tools):
    """One project for the whole table: no case writes anything (issue 618)."""
    with RefusalTable(board.parent) as table:
        for selectors in _MISSING:
            with table.case(selectors):
                result = tools["add_no_connects"](str(board), selectors)
                assert result["ok"] is False and result["code"] == "not_found", (selectors, result)


_BAD_SELECTORS = [[], [{}], [{"pins": ["1"]}], [{"references": ["J1"], "colour": 1}], [{"references": ["J1"], "pins": []}], "unconnected"]


def test_bad_selectors_are_invalid_spec(board, tools):
    """One project for the whole table: no case writes anything (issue 618)."""
    with RefusalTable(board.parent) as table:
        for selectors in _BAD_SELECTORS:
            with table.case(selectors):
                result = tools["add_no_connects"](str(board), selectors)
                assert result["ok"] is False and result["code"] == "invalid_spec", (selectors, result)


def test_the_erc_self_check_fires_on_a_marker_that_misses_its_pin(board, tools, monkeypatch):
    real = no_connects.marker_node
    monkeypatch.setattr(no_connects, "marker_node", lambda x, y: real(x + 2.54, y + 2.54))
    before = _bytes(board)
    result = tools["add_no_connects"](str(board), [{"references": ["J1"], "pins": ["3"]}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert result.get("check") == "erc_pin_not_connected", result
    monkeypatch.undo()
    assert _bytes(board) == before


def test_add_no_connects_corrupted_write_is_refused(board, tools, monkeypatch):
    real = write_layer.load
    before = _bytes(board)

    def corrupt(path):
        root = real(path)
        if ".tmp" in Path(path).name:
            root.children.pop()
        return root

    monkeypatch.setattr(write_layer, "load", corrupt)
    result = tools["add_no_connects"](str(board), [{"references": ["J1"]}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    monkeypatch.undo()
    assert _bytes(board) == before


def test_the_staged_check_fires_when_the_tool_adds_a_node_it_did_not_report(board, tools, monkeypatch):
    real = sheet_editing.Outcome

    class Sink(set):
        def add(self, item):
            return None

    class Quiet(real):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.added = Sink()

    monkeypatch.setattr(sheet_editing, "Outcome", Quiet)
    before = _bytes(board)
    result = tools["add_no_connects"](str(board), [{"references": ["J1"], "pins": ["3"]}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    monkeypatch.undo()
    assert _bytes(board) == before


def test_other_nodes_and_instance_data_are_untouched(board, tools):
    before = {n: write_layer.serialise(c, compact=True) for n in ("symbol", "wire", "label") for c in _nodes(board, n)}
    assert tools["add_no_connects"](str(board), [{"references": ["J1"]}])["ok"] is True
    after = {n: write_layer.serialise(c, compact=True) for n in ("symbol", "wire", "label") for c in _nodes(board, n)}
    assert after == before


# --------------------------------------------------------------------------- delete


def _marked(board, tools) -> None:
    assert tools["add_no_connects"](str(board), [{"references": ["J1"]}])["count"] == 6


def test_delete_by_reference_and_pin_restores_the_errors(board, tools, tmp_path):
    _marked(board, tools)
    nets = _nets(board)
    result = tools["delete_no_connects"](str(board), [{"references": ["J1"], "pins": ["3", "4"]}])
    assert result["ok"] is True and result["count"] == 2 and result["written"] is True, result
    assert len(_markers(board)) == 4
    assert _erc(board, tmp_path) == 2
    assert _nets(board) == nets
    assert result["connectivity"]["changed"] is False


def test_delete_dry_run_writes_nothing(board, tools):
    _marked(board, tools)
    before = _bytes(board)
    result = tools["delete_no_connects"](str(board), [{"region": [0, 0, 400, 400]}], dry_run=True)
    assert result["ok"] is True and result["written"] is False and len(result["would_delete"]) == 6, result
    assert _bytes(board) == before


_FINDS_NOTHING = [
    [{"uuids": ["nope"]}],
    [{"points": [[1.0, 1.0]]}],
    [{"references": ["J1"], "pins": ["1"]}],      # a wired pin has no marker
    [{"references": ["J9"], "pins": ["3"]}],
    [{"references": ["J1"], "pins": ["99"]}],
    [{"region": [0, 0, 1, 1]}],
]


def test_delete_refuses_a_selector_that_finds_nothing_and_writes_nothing(board, tools):
    """One project for the whole table: no case writes anything (issue 618)."""
    _marked(board, tools)
    with RefusalTable(board.parent) as table:
        for selectors in _FINDS_NOTHING:
            with table.case(selectors):
                result = tools["delete_no_connects"](str(board), selectors)
                assert result["ok"] is False and result["code"] in ("not_found", "selector_matched_nothing"), (selectors, result)


def test_delete_no_connects_corrupted_write_is_refused(board, tools, monkeypatch):
    _marked(board, tools)
    real = write_layer.load
    before = _bytes(board)

    def corrupt(path):
        root = real(path)
        if ".tmp" in Path(path).name:
            root.children.pop()
        return root

    monkeypatch.setattr(write_layer, "load", corrupt)
    result = tools["delete_no_connects"](str(board), [{"region": [0, 0, 400, 400]}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    monkeypatch.undo()
    assert _bytes(board) == before


def test_delete_labels_still_refuses_the_no_connect_kind(board, tools):
    result = tools["delete_labels"](str(board), [{"kind": "no_connect"}])
    assert result["ok"] is False and result["code"] == "invalid_spec", result


def test_a_stray_marker_not_on_a_pin_can_be_deleted_by_point(board, tools):
    assert tools["add_labels"](str(board), [{"kind": "no_connect", "x": 200.66, "y": 120.65}])["status"] == "ok"
    assert [200.66, 120.65] in [list(m) for m in _markers(board)]
    result = tools["delete_no_connects"](str(board), [{"points": [[200.66, 120.65]]}])
    assert result["ok"] is True and result["count"] == 1, result
    assert _markers(board) == []


def test_both_tools_are_registered_as_writing_tools():
    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets import schematic as schematic_toolset

    mcp = MCPServer("test")
    names = schematic_toolset.build(mcp)
    for name in ("add_no_connects", "delete_no_connects"):
        tool = next(t for t in mcp._tool_manager.list_tools() if t.name == name)  # type: ignore[attr-defined]
        assert name in names and tool.annotations.read_only_hint is False
        assert "file_open_in_kicad" in tool.description and "connectivity_changed" in tool.description


def test_an_unannotated_reference_is_refused_as_pin_not_in_netlist(tmp_path, tools):
    made = project_toolset._project_create(str(tmp_path / "unann"), "unann")
    sch = Path(made["schematic_path"])
    assert tools["add_symbols"](str(sch), [{"lib_id": "Connector_Generic:Conn_01x02", "x": 50.8, "y": 50.8, "ref": "J?", "value": "c"}])["status"] == "ok"
    before = _bytes(sch)
    result = tools["add_no_connects"](str(sch), [{"references": ["J?"]}])
    assert result["ok"] is False and result["code"] == "pin_not_in_netlist", result
    assert _bytes(sch) == before


# ------------------------------------------------------------------ review fixes


def test_the_erc_self_check_fires_when_a_violation_type_grows_although_the_drop_is_right(board, tools, monkeypatch):
    """B1: the drop of pin_not_connected is correct, but another violation type gained one."""
    from collections import Counter

    real_init = sheet_editing.Sheet.__init__

    def init(self, root, nets_before=None, erc_for=None):
        real_init(self, root, nets_before, erc_for)
        inner = self.erc_for

        def grown(tree):
            census = Counter(inner(tree))
            if tree is not None:
                census[("label_dangling", "error")] += 1
            return census

        self.erc_for = grown

    monkeypatch.setattr(sheet_editing.Sheet, "__init__", init)
    before = _bytes(board)
    result = tools["add_no_connects"](str(board), [{"references": ["J1"], "pins": ["3"]}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert result["check"] == "erc_pin_not_connected" and result["erc_drop"] == result["expected_drop"] == 1, result
    assert result["erc_grown"] == {"label_dangling": 1}, result
    monkeypatch.undo()
    assert _bytes(board) == before


def test_two_pins_on_one_point_get_one_marker_and_both_entries_carry_its_uuid(board, tools, monkeypatch):
    """F4: the shared-point branch."""
    real = sheet_editing.pin_positions

    def stub(root, symbol, **kw):
        pins = real(root, symbol, **kw)
        by = {p["number"]: p for p in pins}
        if "3" in by and "4" in by:
            by["4"]["x"], by["4"]["y"] = by["3"]["x"], by["3"]["y"]
        return pins

    monkeypatch.setattr(sheet_editing, "pin_positions", stub)
    monkeypatch.setattr(no_connects, "_erc_check", lambda *a, **k: None)
    result = tools["add_no_connects"](str(board), [{"references": ["J1"], "pins": ["3", "4"]}], dry_run=True)
    assert result["ok"] is True and len(result["would_add"]) == 2, result
    first, second = result["would_add"]
    assert first["uuid"] and first["uuid"] == second["uuid"] and "shared" in second["marker"] and "marker" not in first, result


def _descriptions() -> dict[str, str]:
    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets import schematic as schematic_toolset

    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.description for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def test_add_labels_text_names_add_no_connects_as_the_path_that_looks_at_pins():
    # Issue 140: kind no_connect places a marker at a point without looking up a pin.
    text = " ".join(_descriptions()["add_labels"].split())
    assert "kind no_connect puts a marker at the given point and looks up no pin" in text
    assert "add_no_connects" in text


def test_delete_no_connects_text_does_not_promise_an_erc_run_it_does_not_make():
    # Issue 140: the tool compares netlists only; "ERC reports them" was true through a test, not through the tool.
    text = " ".join(_descriptions()["delete_no_connects"].split())
    assert "ERC reports them" not in text
    assert "does not run ERC" in text
