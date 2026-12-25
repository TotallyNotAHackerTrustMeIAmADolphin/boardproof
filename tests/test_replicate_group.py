"""replicate_group (GitHub issue 94): copy a group with its wires and labels n times on a grid.

Fixtures are built through the tools (and ``write_layer`` for the twin sheet use) on ``tmp_path`` copies of
one module-scoped template; nothing here edits KiCad text. Every position and reference below is read from
the saved file's raw ``(at ...)`` and instance nodes, the nets from kicad-cli's netlist.

The branch (a relay with two resistors, ten of them on a pitch of 17.78 mm is the ticket's example):
K1 Relay:G5Q-1A at (50.8, 50.8), pins 5 (45.72, 43.18), 3 (55.88, 43.18), 1 (45.72, 58.42), 2 (55.88, 58.42);
R1 at (45.72, 33.02) wired to pin 5 with the local label IN1 on its free pin; R2 at (55.88, 33.02) wired to
pin 3 with the global label VBUS on its free pin; pin 1 wired to the local label COIL1; pin 2 wired to a GND
symbol. The group region is x 43.18..58.42, y 26.67..66.04.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_editing, sheet_replicate, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests._fixture_copy import copy_fixture
from tests._refusal_table import RefusalTable

REGION = {"x1": 43.18, "y1": 26.67, "x2": 58.42, "y2": 66.04}
PITCH = {"dx": 17.78, "dy": 0}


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
def tools() -> dict:
    return _tools()


def _fill(tools: dict, sch: Path) -> None:
    assert tools["add_symbols"](str(sch), [
        {"lib_id": "Relay:G5Q-1A", "x": 50.8, "y": 50.8, "ref": "K1", "value": "G5Q"},
        {"lib_id": "Device:R", "x": 45.72, "y": 33.02, "ref": "R1", "value": "1k"},
        {"lib_id": "Device:R", "x": 55.88, "y": 33.02, "ref": "R2", "value": "2k"},
        {"lib_id": "power:GND", "x": 55.88, "y": 63.5, "ref": "#PWR01", "value": "GND"}])["status"] == "ok"
    assert tools["add_wires"](str(sch), [
        {"p1": [45.72, 36.83], "p2": [45.72, 43.18], "route": "direct", "snap": False},
        {"p1": [55.88, 36.83], "p2": [55.88, 43.18], "route": "direct", "snap": False},
        {"p1": [45.72, 58.42], "p2": [45.72, 63.5], "route": "direct", "snap": False},
        {"p1": [55.88, 58.42], "p2": [55.88, 63.5], "route": "direct", "snap": False}])["status"] == "ok"
    assert tools["add_labels"](str(sch), [
        {"kind": "label", "x": 45.72, "y": 29.21, "text": "IN1", "snap": False, "stub": False},
        {"kind": "global", "x": 55.88, "y": 29.21, "text": "VBUS", "shape": "input", "snap": False, "stub": False},
        {"kind": "label", "x": 45.72, "y": 63.5, "text": "COIL1", "snap": False, "stub": False}])["status"] == "ok"


@pytest.fixture(scope="module")
def template(tmp_path_factory, tools) -> Path:
    base = tmp_path_factory.mktemp("replicate")
    made = project_toolset._project_create(str(base / "proj"), "demo")
    sch = Path(made["schematic_path"])
    _fill(tools, sch)
    return sch


@pytest.fixture
def sheet(template, tmp_path) -> Path:
    dest = tmp_path / "proj"
    copy_fixture(template.parent, dest)
    return dest / template.name


@pytest.fixture(scope="module")
def hier_template(tmp_path_factory, tools) -> Path:
    """The branch on the sheet ``sub.kicad_sch`` that the root sheet uses once."""
    base = tmp_path_factory.mktemp("replicate_hier")
    made = project_toolset._project_create(str(base / "proj"), "demo")
    root = Path(made["schematic_path"])
    assert tools["create_sheets"](str(root), [{"file": "sub.kicad_sch"}])["status"] == "ok"
    spec = {"file": "sub.kicad_sch", "name": "Sub", "x": 152.4, "y": 50.8, "width": 25.4, "height": 25.4, "pins": [{"name": "SER", "direction": "input"}]}
    assert tools["add_sheet_symbols"](str(root), [spec])["status"] == "ok"
    _fill(tools, root.parent / "sub.kicad_sch")
    return root


@pytest.fixture
def hier(hier_template, tmp_path) -> Path:
    dest = tmp_path / "proj"
    copy_fixture(hier_template.parent, dest)
    return dest / hier_template.name


def _bytes(sch: Path) -> dict:
    return {p.name: p.read_bytes() for p in sch.parent.iterdir() if p.is_file()}


def _run(tools, sch, **kw):
    args = {"region": REGION, "copies": 2, "pitch": PITCH}
    args.update(kw)
    return tools["replicate_group"](str(sch), **args)


# --------------------------------------------------------------------------- numbering rules


@pytest.mark.parametrize("numbered, code", [(["NOPE"], "not_found"), (["VBUS"], "not_numbered_text"), ("every", "invalid_spec"),
                                            (["IN1", "IN1"], "invalid_spec"), ([1], "invalid_spec")])
def test_a_bad_numbering_list_refuses_with_nothing_written(sheet, tools, numbered, code):
    before = _bytes(sheet)
    result = _run(tools, sheet, numbered_labels=numbered)
    assert result["ok"] is False and result["code"] == code, result
    assert _bytes(sheet) == before


def test_a_counted_label_that_exists_already_refuses(sheet, tools):
    assert tools["add_labels"](str(sheet), [{"kind": "label", "x": 120.0, "y": 100.0, "text": "IN3", "snap": False, "stub": False}])["status"] == "ok"
    before = _bytes(sheet)
    result = _run(tools, sheet, copies=2)
    assert result["ok"] is False and result["code"] == "label_exists" and result["would_be"] == "IN3", result
    assert _bytes(sheet) == before


# --------------------------------------------------------------------------- refusals


def test_a_pitch_smaller_than_the_group_refuses(sheet, tools):
    before = _bytes(sheet)
    result = _run(tools, sheet, pitch={"dx": 12.7, "dy": 0})
    assert result["ok"] is False and result["code"] == "overlaps_existing" and "meets the original" in result["overlaps"][0], result
    assert _bytes(sheet) == before


def test_a_copy_off_the_page_refuses(sheet, tools):
    before = _bytes(sheet)
    result = _run(tools, sheet, copies=20)  # A4 is 297 mm wide: 43.18 + 20 * 17.78 + 15.24 > 297 hits at copy 14
    assert result["ok"] is False and result["code"] == "outside_page", result
    assert _bytes(sheet) == before


def test_a_region_that_cuts_a_wire_refuses_and_names_it(sheet, tools):
    before = _bytes(sheet)
    result = _run(tools, sheet, region={**REGION, "y2": 40.0})  # cuts the wires from R1 and R2 down to the relay
    assert result["ok"] is False and result["code"] == "crosses_region" and any(c.startswith("wire") for c in result["crossing"]), result
    assert _bytes(sheet) == before


def test_a_symbol_with_pins_on_both_sides_of_the_boundary_refuses(sheet, tools):
    result = _run(tools, sheet, region={**REGION, "y2": 55.0})  # K1's pins 1 and 2 are at y 58.42
    assert result["ok"] is False and result["code"] == "crosses_region" and any("K1" in c for c in result["crossing"]), result


def test_a_hierarchical_label_in_the_region_refuses(sheet, tools):
    assert tools["add_labels"](str(sheet), [{"kind": "hier", "x": 48.26, "y": 63.5, "text": "H1", "shape": "input", "snap": False, "stub": False}])["status"] == "ok"
    before = _bytes(sheet)
    result = _run(tools, sheet)
    assert result["ok"] is False and result["code"] == "unsupported_in_region", result
    assert _bytes(sheet) == before


def test_an_empty_region_refuses(sheet, tools):
    result = _run(tools, sheet, region={"x1": 150, "y1": 150, "x2": 160, "y2": 160})
    assert result["ok"] is False and result["code"] == "empty_group", result


_BAD_ARGS = [
    ("region missing key", {"region": {"x1": 0, "y1": 0, "x2": 5}}),
    ("region not an object", {"region": [0, 0, 5, 5]}),
    ("region no area", {"region": {"x1": 0, "y1": 0, "x2": 0, "y2": 5}}),
    ("region nan", {"region": {"x1": float("nan"), "y1": 0, "x2": 5, "y2": 5}}),
    ("region bool", {"region": {"x1": True, "y1": 0, "x2": 5, "y2": 5}}),
    ("copies zero", {"copies": 0}),
    ("copies a float", {"copies": 2.0}),
    ("copies a bool", {"copies": True}),
    ("copies too many", {"copies": 101}),
    ("pitch zero", {"pitch": {"dx": 0, "dy": 0}}),
    ("pitch missing", {"pitch": {"dx": 1.27}}),
    ("pitch not finite", {"pitch": {"dx": float("inf"), "dy": 0}}),
    ("grid zero", {"grid": 0}),
    ("dry_run not a bool", {"dry_run": "yes"}),
]


def test_bad_arguments_refuse_with_nothing_written(sheet, tools):
    """One project for the whole table: no case writes anything (issue 618)."""
    with RefusalTable(sheet.parent) as table:
        for name, kw in _BAD_ARGS:
            with table.case(name):
                result = _run(tools, sheet, **kw)
                assert result["ok"] is False and result["code"] in ("invalid_spec", "off_grid"), (name, result)


def test_a_missing_sheet_refuses(tmp_path, tools):
    assert _run(tools, tmp_path / "nope.kicad_sch")["code"] == "file_not_found"


# --------------------------------------------------------------------------- hierarchy (issue 79)


def test_instance_data_that_is_not_proven_for_every_use_refuses(hier, tools):
    sub = hier.parent / "sub.kicad_sch"
    top = write_layer.load(sub)
    k1 = next(s for s in top.children if not s.is_atom and s.name == "symbol" and sheet_editing._ref(s) == "K1")
    k1.children[:] = [c for c in k1.children if c.is_atom or c.name != "instances"]
    write_layer.save(top, sub)
    before = _bytes(sub)
    result = _run(tools, sub, copies=1, root_sch=str(hier))
    assert result["ok"] is False and result["code"] == "unproven_instance_data", result
    assert _bytes(sub) == before


def test_the_staged_check_fires_when_a_copy_is_written_without_its_wires(sheet, tools, monkeypatch):
    """Mutant: a corrupted write drops the wires of copy 2 (they are announced as added but not in the tree)."""
    real = sheet_replicate._insert
    state = {"n": 0}

    def drop_some_wires(root, node):
        if node.name == "wire":
            state["n"] += 1
            if state["n"] > 4:  # the second copy's wires
                return
        real(root, node)

    monkeypatch.setattr(sheet_replicate, "_insert", drop_some_wires)
    before = _bytes(sheet)
    result = _run(tools, sheet, copies=2)
    assert result["ok"] is False and result["code"] in ("write_not_verified",), result
    assert before == _bytes(sheet)


# --------------------------------------------------------------------------- the self-checks fire


def test_the_netlist_oracle_fires_when_a_copy_connects_differently_from_the_original(sheet, tools, monkeypatch):
    """Mutant: the wires of copy 2 are not moved (they stay on the original's). The file is a consistent drawing and
    every node is announced, only kicad-cli says the copy's pins are not wired like the original's."""
    real = sheet_replicate._shift

    def forget_wires_of_copy_two(node, dx, dy):
        if node.name == "wire" and abs(dx - 2 * 17.78) < 1e-6:
            return
        real(node, dx, dy)

    monkeypatch.setattr(sheet_replicate, "_shift", forget_wires_of_copy_two)
    before = _bytes(sheet)
    result = _run(tools, sheet, copies=2)
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["check"] == "netlist_follows_plan", result
    assert any("copy 2 connects differently" in p for p in result["problems"]), result["problems"]
    assert before == _bytes(sheet)


def test_the_netlist_oracle_fires_when_a_copy_lands_on_existing_objects(sheet, tools, monkeypatch):
    """Mutant: the overlap guards are bypassed (a pitch of 10.16 mm puts copy 1 on top of the original). The copy
    then joins the original's nets in kicad-cli, which is not the netlist before plus the copies."""
    monkeypatch.setattr(sheet_replicate, "_shift_box", lambda box, dx, dy: (1000.0, 1000.0, 1001.0, 1001.0))
    monkeypatch.setattr(sheet_replicate, "_page", lambda root: None)
    before = _bytes(sheet)
    result = _run(tools, sheet, copies=1, pitch={"dx": 10.16, "dy": 0})
    assert result["ok"] is False and result["code"] in ("write_not_verified", "connectivity_changed"), result
    assert result.get("check", "netlist_follows_plan") == "netlist_follows_plan"
    assert before == _bytes(sheet)


def test_the_reference_check_fires_when_two_parts_get_the_same_reference(sheet, tools, monkeypatch):
    """Mutant: the counter does not count: every R gets R9. The netlist compares pins, so it cannot see two parts
    under one reference (the written file passes it); the reference check does."""
    real = sheet_replicate._render_ref
    monkeypatch.setattr(sheet_replicate, "_render_ref", lambda prefix, number, digits: real(prefix, 9, digits) if prefix == "R" else real(prefix, number, digits))
    before = _bytes(sheet)
    result = _run(tools, sheet, copies=2)
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["check"] == "references_unique", result
    assert before == _bytes(sheet)


def test_the_netlist_oracle_fires_when_a_copy_lands_on_the_original_net(sheet, tools, monkeypatch):
    """Mutant: the label of copy 2 keeps the source text although the plan numbered it. The file then joins the
    nets of copy 2 and the original (a count that runs into an existing net), which is not what the plan says."""
    original = sheet_replicate._plan_labels

    def keep_text_of_copy_two(*args, **kwargs):
        original(*args, **kwargs)
        args[-1].new_text[(2, "COIL1")] = "COIL1"

    monkeypatch.setattr(sheet_replicate, "_plan_labels", keep_text_of_copy_two)
    before = _bytes(sheet)
    result = _run(tools, sheet, copies=2)
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["check"] == "netlist_follows_plan", result
    assert before == _bytes(sheet)


def test_the_staged_check_fires_when_the_call_touches_an_old_node(sheet, tools, monkeypatch):
    """Mutant: the shift also moves the original wires (a clone that shares its children with the source)."""
    real = sheet_replicate._clone

    def shallow(node):
        new = real(node)
        if node.name == "wire":
            write_layer.set_number(node.find_children("pts")[0].find_children("xy")[0], 0, 99.0)  # touches the ORIGINAL
        return new

    monkeypatch.setattr(sheet_replicate, "_clone", shallow)
    before = _bytes(sheet)
    result = _run(tools, sheet, copies=1)
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert before == _bytes(sheet)


def test_a_reused_uuid_is_caught(sheet, tools, monkeypatch):
    """Mutant: no new uuids (the clone keeps the source's): the staged check sees a node that is not new."""
    monkeypatch.setattr(sheet_replicate, "_fresh_uuids", lambda node, used: None)
    before = _bytes(sheet)
    result = _run(tools, sheet, copies=1)
    assert result["ok"] is False, result
    assert before == _bytes(sheet)


def test_the_component_check_fires_when_a_copy_does_not_carry_its_sources_fields(sheet, tools, monkeypatch):
    """Mutant: the copy's Value is changed. Pins and nets are as planned; only the component table differs."""
    real = sheet_replicate._copy_symbol

    def other_value(node, copy, plan):
        new, refs = real(node, copy, plan)
        prop = sheet_editing._property(new, "Value")
        if prop is not None and sheet_editing._ref(new).startswith("R"):
            write_layer.set_string(prop, 1, "CHANGED")
        return new, refs

    monkeypatch.setattr(sheet_replicate, "_copy_symbol", other_value)
    before = _bytes(sheet)
    result = _run(tools, sheet, copies=1)
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["check"] == "netlist_follows_plan", result
    assert before == _bytes(sheet)


def test_a_local_power_symbol_in_the_group_refuses(sheet, tools, monkeypatch):
    monkeypatch.setattr(sheet_replicate, "_lib_power", lambda root, symbol: "local")
    before = _bytes(sheet)
    result = _run(tools, sheet)
    assert result["ok"] is False and result["code"] == "local_power_in_group", result
    assert _bytes(sheet) == before


def test_the_original_branch_is_untouched_by_the_copies(sheet, tools):
    """Every node that was on the sheet is byte-equal afterwards (the staged check, read here from the files)."""
    before = {sheet_editing._uuid(c): write_layer.serialise(c, compact=True) for c in write_layer.load(sheet).children if not c.is_atom and sheet_editing._uuid(c)}
    assert _run(tools, sheet, copies=3)["ok"] is True
    after = {sheet_editing._uuid(c): write_layer.serialise(c, compact=True) for c in write_layer.load(sheet).children if not c.is_atom and sheet_editing._uuid(c)}
    assert all(after[u] == text for u, text in before.items())
    assert len(after) == len(before) + 3 * 11  # per copy: 4 symbols, 4 wires, 2 local labels, 1 global label


def test_the_highest_reference_is_taken_from_every_sheet_of_the_tree(hier, tools):
    sub = hier.parent / "sub.kicad_sch"
    assert tools["add_symbols"](str(hier), [{"lib_id": "Device:R", "x": 20.32, "y": 100.0, "ref": "R7", "value": "9k"}])["status"] == "ok"
    result = _run(tools, sub, copies=1, root_sch=str(hier))
    assert result["ok"] is True, result
    assert result["created"]["copies"][0]["references"]["R1"] == "R8" and result["created"]["copies"][0]["references"]["R2"] == "R9"
