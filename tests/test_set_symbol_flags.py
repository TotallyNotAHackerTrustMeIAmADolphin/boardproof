"""set_symbol_flags (GitHub issue 273), with real kicad-cli.

A peer needed ``in_bom no`` on two net-tie symbols (KiCad's parity check: "exclude from BOM differs") and no tool could set
the real flags: ``set_properties`` only sets fields. These tests set in_bom, dnp and on_board on placed symbols in one call
and read the result back from the raw file, from kicad-cli's netlist and from its ERC, then probe the fail-open checklist
(docs/dispatch/fail-open-checklist.md) item by item.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, kicad_lock, sheet_editing, sheet_flags, write_layer
from boardproof.sheet_authoring import SheetAuthoringError
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests.test_set_properties import (
    LM324,
    _bytes,
    _root,
    _units,
)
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
    """R1 (50.8, 50.8), R2 (76.2, 50.8), C1 (101.6, 50.8); R1.1 and R2.1 share the local label NETA."""
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    sch = Path(made["schematic_path"])
    assert tools["add_symbols"](str(sch), [
        {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "10k"},
        {"lib_id": "Device:R", "x": 76.2, "y": 50.8, "ref": "R2", "value": "1k"},
        {"lib_id": "Device:C", "x": 101.6, "y": 50.8, "ref": "C1", "value": "1u"},
    ])["status"] == "ok"
    assert tools["add_wires"](str(sch), [
        {"p1": [50.8, 46.99], "p2": [50.8, 40.64], "route": "direct", "snap": False},
        {"p1": [50.8, 40.64], "p2": [76.2, 40.64], "route": "direct", "snap": False},
        {"p1": [76.2, 40.64], "p2": [76.2, 46.99], "route": "direct", "snap": False},
    ])["status"] == "ok"
    assert tools["add_labels"](str(sch), [{"kind": "label", "x": 63.5, "y": 40.64, "text": "NETA", "snap": False}])["status"] == "ok"
    return sch


@pytest.fixture
def two_units(sheet, tools) -> Path:
    spec = {**LM324, "y": 90.17}
    assert tools["add_symbols"](str(sheet), [{**spec, "x": 50.8, "unit": 1}, {**spec, "x": 101.6, "unit": 2}])["status"] == "ok"
    return sheet


def _flags(sch: Path, ref: str) -> list[dict[str, str]]:
    """The raw (in_bom ..), (dnp ..), (on_board ..) texts of every unit of ``ref``, by unit."""
    out = []
    for node in _units(sch, ref):
        out.append({n: write_layer.serialise(node.find_children(n)[0], compact=True) for n in sheet_flags.FLAGS})
    return out


def _netlist(sch: Path, tmp_path: Path) -> dict[str, list[str]]:
    """kicad-cli's netlist: reference -> names of its flag properties; an absent reference is not in the netlist."""
    out = kicad_cli.export_netlist(sch, tmp_path / "probe.net")
    comps = sheet_editing._components_of(write_layer.load(out))
    return {c["ref"]: sorted(c["properties"]) for c in comps}


def _lines(sch: Path) -> list[str]:
    return sch.read_text(encoding="utf-8").splitlines()


def _set(tools, sch, items, **kw):
    return tools["set_symbol_flags"](str(sch), items, **kw)


# --------------------------------------------------------------------------- the acceptance case


def test_dry_run_writes_nothing_and_says_what_would_happen(sheet, tools):
    before = _bytes(sheet)
    result = _set(tools, sheet, [{"reference": "R1", "dnp": True}], dry_run=True)
    assert result["ok"] is True and result["written"] is False and "updated" not in result, result
    assert result["would_update"][0]["flags"]["dnp"]["action"] == "changed"
    assert _bytes(sheet) == before


def test_a_flag_that_already_has_the_asked_value_writes_nothing(sheet, tools):
    before = _bytes(sheet)
    result = _set(tools, sheet, [{"reference": "R1", "in_bom": True, "dnp": False, "on_board": True}])
    assert result["ok"] is True and result["written"] is False and "nothing was written" in result["note"], result
    assert {f["action"] for f in result["updated"][0]["flags"].values()} == {"unchanged"}
    assert _bytes(sheet) == before


# --------------------------------------------------------------------------- refusals write nothing


_REFUSED = [
    ([], "invalid_spec", "non-empty list"),
    ("R1", "invalid_spec", "non-empty list"),
    ([{"reference": "R1"}], "invalid_spec", "at least one of"),
    ([{"reference": "R1", "in_bom": "no"}], "invalid_spec", "true or false"),
    ([{"reference": "R1", "dnp": 1}], "invalid_spec", "true or false"),
    ([{"reference": "R1", "uuid": "x", "dnp": True}], "invalid_spec", "exactly one"),
    ([{"dnp": True}], "invalid_spec", "exactly one"),
    ([{"reference": "R1", "exclude_from_sim": True}], "invalid_spec", "exclude_from_sim"),
    ([{"reference": "R1", "dnp": True, "colour": "red"}], "invalid_spec", "keys from"),
    ([{"reference": "R1", "dnp": True}, {"reference": "R1", "in_bom": False}], "invalid_spec", "again"),
    ([{"reference": "R9", "dnp": True}], "not_found", "R9"),
    ([{"reference": "R1\n", "dnp": True}], "not_found", "R1"),
    ([{"reference": " R1", "dnp": True}], "not_found", "R1"),
    ([{"reference": "R1 ", "dnp": True}], "not_found", "R1"),
    ([{"uuid": "00000000-0000-0000-0000-000000000000", "dnp": True}], "not_found", "uuid"),
]


def test_a_refusal_has_its_code_and_writes_nothing(sheet, tools):
    """One project for the whole table: no case writes anything (issue 618)."""
    with RefusalTable(sheet.parent) as table:
        for items, code, needle in _REFUSED:
            with table.case(items):
                result = _set(tools, sheet, items)
                assert result["ok"] is False and result["code"] == code and needle in result["reason"], (items, result)


def test_a_refusal_in_a_later_item_leaves_the_earlier_ones_unwritten(sheet, tools):
    before = _bytes(sheet)
    result = _set(tools, sheet, [{"reference": "R1", "dnp": True}, {"reference": "NOPE", "dnp": True}])
    assert result["ok"] is False and result["code"] == "not_found"
    assert _bytes(sheet) == before


def test_standalone_must_be_a_boolean(sheet, tools):
    before = _bytes(sheet)
    result = _set(tools, sheet, [{"reference": "R1", "dnp": True}], standalone="yes")
    assert result["ok"] is False and result["code"] == "invalid_spec"
    assert _bytes(sheet) == before


def test_a_power_symbol_is_refused_because_the_netlist_cannot_show_its_flags(sheet, tools):
    assert tools["add_symbols"](str(sheet), [{"lib_id": "power:GND", "x": 50.8, "y": 120.0, "ref": "#PWR01"}])["status"] == "ok"
    power = next(n for n in _root(sheet).children if not n.is_atom and n.name == "symbol" and sheet_editing._ref(n).startswith("#"))
    before = _bytes(sheet)
    result = _set(tools, sheet, [{"uuid": sheet_editing._uuid(power), "in_bom": True, "dnp": True}])
    assert result["ok"] is False and result["code"] == "power_symbol_flags", result
    assert _bytes(sheet) == before


# --------------------------------------------------------------------------- on_board changes the nets


def _add_label(tools, sheet, kind: str) -> None:
    spec = {"kind": kind, "x": 63.5, "y": 40.64, "text": "NETA", "snap": False}
    if kind != "label":
        spec["shape"] = "input"
    assert tools["add_labels"](str(sheet), [spec])["status"] == "ok"


def test_the_netlist_check_refuses_a_symbol_with_no_instance_record_at_all():
    check = sheet_flags._netlist_follows([{"uuid": "u1", "asked": {"dnp"}, "in_bom": True, "dnp": True, "on_board": True}], {})
    with pytest.raises(SheetAuthoringError) as caught:
        check([{"ref": "R1", "value": "", "fields": {}, "properties": ["dnp"]}])
    assert caught.value.code == "write_not_verified" and "no instance" in str(caught.value)


@pytest.mark.parametrize("kind", ["global"])
def test_on_board_false_drops_the_pins_from_the_nets_so_it_needs_the_opt_in(sheet, tools, tmp_path, kind):
    """Label scope (checklist 9) and net members (8): the netlist before and after decides, as the netlist of the pipeline sees it."""
    if kind != "label":
        _add_label(tools, sheet, kind)
    before = _bytes(sheet)
    refused = _set(tools, sheet, [{"reference": "R1", "on_board": False}])
    assert refused["ok"] is False and refused["code"] == "connectivity_changed", refused
    assert _bytes(sheet) == before
    done = _set(tools, sheet, [{"reference": "R1", "on_board": False}], allow_connectivity_change=True)
    assert done["ok"] is True and done["written"] is True and done["connectivity"]["changed"] is True, done
    assert _flags(sheet, "R1")[0]["on_board"] == "(on_board no)"
    assert "R1" not in _netlist(sheet, tmp_path) and "R2" in _netlist(sheet, tmp_path)
    back = _set(tools, sheet, [{"reference": "R1", "on_board": True}], allow_connectivity_change=True)
    assert back["ok"] is True and back["updated"][0]["flags"]["on_board"]["previous"] is False
    assert "R1" in _netlist(sheet, tmp_path)


def test_in_bom_and_dnp_of_a_symbol_that_ends_off_board_cannot_be_read_back_and_are_refused(sheet, tools):
    before = _bytes(sheet)
    together = _set(tools, sheet, [{"reference": "R1", "on_board": False, "dnp": True}], allow_connectivity_change=True)
    assert together["ok"] is False and together["code"] == "flag_not_verifiable" and "dnp" in together["reason"], together
    assert _bytes(sheet) == before
    assert _set(tools, sheet, [{"reference": "R1", "on_board": False}], allow_connectivity_change=True)["ok"] is True
    after = _bytes(sheet)
    refused = _set(tools, sheet, [{"reference": "R1", "in_bom": False}])
    assert refused["ok"] is False and refused["code"] == "flag_not_verifiable", refused
    assert _bytes(sheet) == after
    # a flag that does not change is no change to show
    same = _set(tools, sheet, [{"reference": "R1", "in_bom": True}])
    assert same["ok"] is True and same["written"] is False


# --------------------------------------------------------------------------- multi-unit parts (checklist 1)


# --------------------------------------------------------------------------- the tree (checklist 2, 13)


# --------------------------------------------------------------------------- hidden pins, lib_name (checklist 3, 4)


# --------------------------------------------------------------------------- the file as it is (older formats, odd values)


def _drop_flag_node(sch: Path, ref: str, name: str) -> None:
    root = _root(sch)
    node = next(n for n in root.children if not n.is_atom and n.name == "symbol" and sheet_editing._ref(n) == ref)
    node.children.remove(node.find_children(name)[0])
    write_layer.save(root, sch)


def test_a_missing_flag_node_reads_as_the_default_and_is_never_invented(sheet, tools):
    _drop_flag_node(sheet, "R1", "dnp")
    before = _bytes(sheet)
    same = _set(tools, sheet, [{"reference": "R1", "dnp": False}])
    assert same["ok"] is True and same["written"] is False and same["updated"][0]["flags"]["dnp"]["action"] == "unchanged", same
    refused = _set(tools, sheet, [{"reference": "R1", "dnp": True}])
    assert refused["ok"] is False and refused["code"] == "flag_node_missing", refused
    assert _bytes(sheet) == before


# --------------------------------------------------------------------------- the guards and the self-check: each goes red when broken


def test_set_symbol_flags_corrupted_write_is_refused(sheet, monkeypatch):
    real = write_layer.load
    before = _bytes(sheet)

    def corrupt(path):
        root = real(path)
        if ".tmp" in Path(path).name:
            root.children.pop()
        return root

    monkeypatch.setattr(write_layer, "load", corrupt)
    result = _tools()["set_symbol_flags"](str(sheet), [{"reference": "C1", "dnp": True}])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    monkeypatch.undo()
    assert _bytes(sheet) == before


def test_the_staged_check_fires_when_a_flag_edit_touches_an_unselected_symbol(sheet, monkeypatch):
    real_run = sheet_editing.run

    def run(path, root_sch, mutate, **kw):
        def wrapped(sh, new):
            out = mutate(sh, new)
            c1 = next(s for s in sh.symbols if sheet_editing._ref(s) == "C1")
            write_layer.set_symbol(c1.find_children("dnp")[0], 0, "yes")
            return out

        return real_run(path, root_sch, wrapped, **kw)

    monkeypatch.setattr(sheet_editing, "run", run)
    before = _bytes(sheet)
    result = _tools()["set_symbol_flags"](str(sheet), [{"reference": "R1", "in_bom": False}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and "not selected" in result["reason"], result
    assert _bytes(sheet) == before


def test_the_netlist_comparison_fires_when_a_flag_edit_changes_connectivity(sheet, monkeypatch):
    real_run = sheet_editing.run

    def run(path, root_sch, mutate, **kw):
        def wrapped(sh, new):
            out = mutate(sh, new)
            r1 = next(s for s in sh.symbols if sheet_editing._ref(s) == "R1")
            sheet_editing._set_at(r1, 90.0, 90.0)
            return out

        return real_run(path, root_sch, wrapped, **kw)

    monkeypatch.setattr(sheet_editing, "run", run)
    result = _tools()["set_symbol_flags"](str(sheet), [{"reference": "R1", "dnp": True}])
    assert result["ok"] is False and result["code"] == "connectivity_changed", result


def _patch_netlist(monkeypatch, change):
    real = sheet_editing._components_of
    monkeypatch.setattr(sheet_editing, "_components_of", lambda parsed: change(real(parsed)))


def _refused_by_the_netlist(result, *needles):
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["check"] == "netlist_follows_flags", result
    for needle in needles:
        assert needle in result["reason"], (needle, result["reason"])


def test_the_netlist_check_fires_when_in_bom_is_not_followed(sheet, monkeypatch):
    _patch_netlist(monkeypatch, lambda comps: [{**c, "properties": [p for p in c["properties"] if p != "exclude_from_bom"]} for c in comps])
    before = _bytes(sheet)
    _refused_by_the_netlist(_tools()["set_symbol_flags"](str(sheet), [{"reference": "R1", "in_bom": False}]), "R1", "in_bom no", "lacks exclude_from_bom")
    assert _bytes(sheet) == before


def test_the_netlist_check_fires_when_in_bom_true_is_not_followed(sheet, tools, monkeypatch):
    assert _set(tools, sheet, [{"reference": "R1", "in_bom": False}])["ok"] is True
    _patch_netlist(monkeypatch, lambda comps: [{**c, "properties": ["exclude_from_bom"]} for c in comps])
    before = _bytes(sheet)
    _refused_by_the_netlist(_tools()["set_symbol_flags"](str(sheet), [{"reference": "R1", "in_bom": True}]), "R1", "in_bom yes", "has exclude_from_bom")
    assert _bytes(sheet) == before


def test_the_netlist_check_fires_when_dnp_is_not_followed(sheet, tools, monkeypatch):
    _patch_netlist(monkeypatch, lambda comps: [{**c, "properties": [p for p in c["properties"] if p != "dnp"]} for c in comps])
    before = _bytes(sheet)
    _refused_by_the_netlist(_set(tools, sheet, [{"reference": "R1", "dnp": True}]), "R1", "dnp yes", "lacks dnp")
    assert _bytes(sheet) == before


def test_the_netlist_check_fires_when_dnp_false_is_not_followed(sheet, tools, monkeypatch):
    assert _set(tools, sheet, [{"reference": "R1", "dnp": True}])["ok"] is True
    _patch_netlist(monkeypatch, lambda comps: [{**c, "properties": ["dnp"]} for c in comps])
    before = _bytes(sheet)
    _refused_by_the_netlist(_set(tools, sheet, [{"reference": "R1", "dnp": False}]), "R1", "dnp no", "has dnp")
    assert _bytes(sheet) == before


def test_the_netlist_check_fires_when_an_off_board_symbol_is_still_in_the_netlist(sheet, tools, monkeypatch):
    real = sheet_editing.read_nets

    def nets(tree, sheet_path, replacement, capture=None):
        out = real(tree, sheet_path, replacement, capture)
        if capture is not None and replacement is not None:
            capture["components"] = capture["components"] + [{"ref": "R1", "value": "10k", "fields": {}, "properties": []}]
        return out

    monkeypatch.setattr(sheet_editing, "read_nets", nets)
    before = _bytes(sheet)
    _refused_by_the_netlist(_set(tools, sheet, [{"reference": "R1", "on_board": False}], allow_connectivity_change=True), "R1", "still has the component")
    assert _bytes(sheet) == before


@pytest.mark.parametrize("extra,count", [(1, 2), (-1, 0)])
def test_the_netlist_check_fires_when_the_reference_is_not_exactly_one_component(sheet, monkeypatch, extra, count):
    def change(comps):
        if extra > 0:
            return comps + [c for c in comps if c["ref"] == "R1"]
        return [c for c in comps if c["ref"] != "R1"]

    _patch_netlist(monkeypatch, change)
    before = _bytes(sheet)
    _refused_by_the_netlist(_tools()["set_symbol_flags"](str(sheet), [{"reference": "R1", "dnp": True}]), f"R1: {count} components")
    assert _bytes(sheet) == before


def test_only_the_asked_flags_are_compared_with_the_netlist(sheet, tools, monkeypatch):
    """An unasked flag the netlist disagrees with (a symbol with exclude_from_bom already) does not fail a call about dnp."""
    _patch_netlist(monkeypatch, lambda comps: [{**c, "properties": c["properties"] + ["exclude_from_bom"]} for c in comps])
    assert _set(tools, sheet, [{"reference": "R1", "dnp": True}])["ok"] is True


def test_the_drift_guard_refuses_while_kicad_holds_the_lock_file(sheet, tools):
    lock = kicad_lock.lock_file_for(sheet)
    lock.write_text(json.dumps({"hostname": "other-host", "username": "other-user"}), encoding="utf-8")
    before = _bytes(sheet)
    result = _set(tools, sheet, [{"reference": "R1", "dnp": True}])
    assert result["ok"] is False and result["code"] == "file_open_in_kicad", result
    assert _bytes(sheet) == before
    lock.unlink()
    assert _set(tools, sheet, [{"reference": "R1", "dnp": True}])["written"] is True


def test_a_dry_run_does_not_need_the_file_to_be_unlocked_and_still_checks_the_netlist(sheet, tools, monkeypatch):
    _patch_netlist(monkeypatch, lambda comps: [{**c, "properties": []} for c in comps])
    result = _set(tools, sheet, [{"reference": "R1", "dnp": True}], dry_run=True)
    _refused_by_the_netlist(result, "R1")
