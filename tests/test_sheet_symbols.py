"""move_sheet_symbols and rename_sheet (build ticket 524), with real kicad-cli.

Reproduction: an imported root sheet had blocks off the page, and no tool moved, resized or renamed a sheet symbol that
exists. The fixture is ``tests/sheet_symbol_fixture.py``; what kicad-cli reports is read with ``rename_fixture.nets``.
"""

from __future__ import annotations

import copy
import json
import types
from collections import Counter
from pathlib import Path

import pytest

from boardproof import (
    kicad_cli,
    pin_wiring,
    sheet_authoring,
    sheet_editing as se,
    sheet_symbols,
    sheet_tree,
    write_layer,
)
from tests import sheet_symbol_fixture as F
from tests.rename_fixture import children, copy_of, nets, snapshot, tools as make_tools


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture(scope="module")
def template(tmp_path_factory) -> Path:
    return F.build(tmp_path_factory.mktemp("t524"))


@pytest.fixture
def root(template, tmp_path) -> Path:
    return copy_of(template, tmp_path / "p")


@pytest.fixture
def tools() -> dict:
    return make_tools()


def _sheet(sch: Path, name: str):
    return next(s for s in children(sch, "sheet") if sheet_tree.sheet_name_property(s) == name)


def _refused(result: dict, code: str, before: dict, sch: Path) -> dict:
    assert result["ok"] is False and result["code"] == code, result
    assert snapshot(sch) == before
    return result


def _save(root: Path, change) -> None:
    node = write_layer.load(root)
    change(node)
    write_layer.save(node, root)


# --------------------------------------------------------------------------- move and resize


@pytest.mark.parametrize("spec", [{"width": 5.08}])
def test_an_edge_too_short_for_a_pin_is_refused(root, tools, spec):
    before = snapshot(root)
    result = _refused(tools["move_sheet_symbols"](str(root), [{"sheet": "B", **spec}]), "pin_off_edge", before, root)
    assert "5.08 mm along" in result["reason"]


@pytest.mark.parametrize(("moves", "more", "code"), [
    ([{"sheet": "A", "to": [1, 2], "offset": [1, 2]}], {}, "invalid_spec"),
    ([{"sheet": "A", "offset": [1.27, 0]}, {"sheet": "A", "width": 40.64}], {}, "invalid_spec"),
    ([{"sheet": "A", "offset": [1.27, 0]}, {"sheet": "NOPE", "offset": [1.27, 0]}], {}, "sheet_not_found"),
])
def test_a_bad_request_is_refused_and_writes_nothing(root, tools, moves, more, code):
    before = snapshot(root)
    _refused(tools["move_sheet_symbols"](str(root), moves, **more), code, before, root)


# --------------------------------------------------------------------------- the guards


def test_the_position_check_fires_when_a_move_changes_more_than_positions(root, tools, monkeypatch):
    real = sheet_symbols._move_one

    def greedy(where, spec, node):
        out = real(where, spec, node)
        node.children[:] = [c for c in node.children if c.is_atom or c.name != "dnp"]
        return out
    monkeypatch.setattr(sheet_symbols, "_move_one", greedy)
    before = snapshot(root)
    result = _refused(tools["move_sheet_symbols"](str(root), [{"sheet": "B", "offset": [25.4, 0]}]), "write_not_verified", before, root)
    assert result["check"] == "only_position_changed"


def test_the_staged_check_fires_when_a_move_touches_a_node_it_did_not_select(root, tools, monkeypatch):
    real = sheet_symbols._follow

    def greedy(old, node, *more):
        se._set_at(se._kids(node, "symbol")[0], 25.4, 25.4)
        return real(old, node, *more)
    monkeypatch.setattr(sheet_symbols, "_follow", greedy)
    before = snapshot(root)
    result = tools["move_sheet_symbols"](str(root), [{"sheet": "B", "offset": [25.4, 0]}], allow_connectivity_change=True)
    assert "was not selected" in _refused(result, "write_not_verified", before, root)["reason"]


@pytest.mark.parametrize(("tool", "items"), [("move_sheet_symbols", [{"sheet": "B", "offset": [2.54, 0]}]), ("rename_sheet", [{"sheet": "B", "new": "Z"}])])
def test_a_new_erc_violation_is_refused(root, monkeypatch, tool, items):
    real, seen = sheet_authoring.erc_census, []

    def census(path):
        seen.append(path)
        return real(path) + Counter({("pin_not_driven", "error"): len(seen) - 1})
    monkeypatch.setattr(sheet_authoring, "erc_census", census)
    before = snapshot(root)
    result = _refused(getattr(sheet_symbols, tool)(str(root), items), "write_not_verified", before, root)
    assert result["check"] == "erc_unchanged" and result["erc_new_violations"] == {"pin_not_driven/error": 1}


@pytest.mark.parametrize(("tool", "items"), [("move_sheet_symbols", [{"sheet": "B", "offset": [2.54, 0]}]), ("rename_sheet", [{"sheet": "B", "new": "Z"}])])
def test_a_corrupted_write_is_refused_and_leaves_the_sheet_alone(root, monkeypatch, tool, items):
    real, before = write_layer.load, snapshot(root)

    def corrupt(path):
        node = real(path)
        if ".tmp" in Path(path).name and Path(path).parent == root.parent:
            node.children.pop()
        return node
    monkeypatch.setattr(write_layer, "load", corrupt)
    result = getattr(sheet_symbols, tool)(str(root), items)
    monkeypatch.undo()
    assert _refused(result, "write_not_verified", before, root)["check"] == "reload_equals_serialised"


# --------------------------------------------------------------------------- rename_sheet


def test_a_rename_reports_the_nets_kicad_names_differently(root, tools):
    before, before_nets = snapshot(root), nets(root)
    result = tools["rename_sheet"](str(root), [{"sheet": "A", "new": "Input stage"}])
    assert result["ok"] is True and result["written"] is True and result["count"] == 1, result
    assert result["nets_renamed"] == [
        {"net": "/A/IN", "now": "/Input stage/IN", "pins": ["R1.2", "R10.1"], "cause": "path"},
        {"net": "/A/LOC", "now": "/Input stage/LOC", "pins": ["R11.1"], "cause": "path"}]
    assert result["nets_renamed_count"] == 2 and result["nets_renamed_truncated"] is False and result["warnings"] == []
    renamed = {r["net"]: r["now"] for r in result["nets_renamed"]}
    assert nets(root) == {renamed.get(n, n): pins for n, pins in before_nets.items()}
    after = snapshot(root)
    assert {n for n in after if after[n] != before[n]} == {root.name}
    assert sheet_tree.sheet_file_property(_sheet(root, "Input stage"))[0] == "a.kicad_sch"


def _project(root: Path, **settings) -> None:
    pro = root.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    data.setdefault("net_settings", {}).update(settings)
    write_layer.save_project(data, pro)


def test_a_net_class_rule_that_would_be_orphaned_refuses_unless_allowed(root, tools):
    _project(root, netclass_patterns=[{"netclass": "Fast", "pattern": "/A/*"}, {"netclass": "Slow", "pattern": "/Z/*"}, {"netclass": "Any", "pattern": "/*"}],
             netclass_assignments={"/A/LOC": ["Fast"]})
    before = snapshot(root)
    result = _refused(tools["rename_sheet"](str(root), [{"sheet": "A", "new": "Z"}]), "net_rule_orphaned", before, root)
    assert {"rule": "netclass_assignment", "netclass": "Fast", "net": "/A/LOC", "now": "/Z/LOC"} in result["orphaned_rules"]
    assert {"rule": "netclass_pattern", "pattern": "/A/*", "netclass": "Fast", "net": "/A/IN", "now": "/Z/IN"} in result["orphaned_rules"]
    allowed = tools["rename_sheet"](str(root), [{"sheet": "A", "new": "Z"}], allow_orphaned_net_rules=True)
    assert allowed["ok"] is True, allowed
    assert {w["code"]: {r.get("pattern", r["net"]) for r in w["rules"]} for w in allowed["warnings"]} == {
        "net_rule_orphaned": {"/A/LOC", "/A/*"}, "net_rule_gained": {"/Z/*"}}


def _after(monkeypatch, change) -> None:
    """``change`` the netlist kicad-cli gives for the edited sheet, as if KiCad had not followed."""
    real = se.read_nets
    monkeypatch.setattr(se, "read_nets", lambda tree, sheet, new, capture=None: (lambda n: change(n) if new is not None else n)(real(tree, sheet, new, capture)))


def test_a_netlist_that_groups_the_pins_differently_refuses_the_rename(root, tools, monkeypatch):
    before = snapshot(root)
    _after(monkeypatch, lambda n: {**{k: v for k, v in n.items() if k != "/LINK"}, "/LINK": frozenset({("R10", "2")}), "/X": frozenset({("R20", "1")})})
    _refused(tools["rename_sheet"](str(root), [{"sheet": "A", "new": "Z"}]), "connectivity_changed", before, root)


def test_a_net_without_annotated_pins_must_be_found_under_its_expected_name():
    empty = frozenset()
    assert sheet_symbols._net_names({"/A/X": empty}, {"/Z/X": empty}, [("/", "/"), ("/A/", "/Z/")]) == [{"net": "/A/X", "now": "/Z/X", "pins": [], "cause": "path"}]
    with pytest.raises(sheet_authoring.SheetAuthoringError, match="annotate"):
        sheet_symbols._net_names({"/A/X": empty}, {"/A/X": empty}, [("/", "/"), ("/A/", "/Z/")])


def test_the_name_check_fires_when_a_rename_changes_more_than_the_name(root, tools, monkeypatch):
    real = write_layer.set_string

    def greedy(node, index, value):
        real(node, index, value)
        if value == "Z":
            se._set_at(node, 1.27, 1.27)
    monkeypatch.setattr(write_layer, "set_string", greedy)
    before = snapshot(root)
    result = _refused(tools["rename_sheet"](str(root), [{"sheet": "A", "new": "Z"}]), "write_not_verified", before, root)
    assert result["check"] == "only_name_changed"


# --------------------------------------------------------------------------- buses (review 1: findings 1, 2, 8)


def _node(tag: str, *points) -> write_layer.SExp:
    """A wire or bus between two points, or a bus entry from ``points[0]`` with the size ``points[1]``."""
    if tag == "bus_entry":
        num = sheet_authoring._num
        return sheet_authoring._n(tag, sheet_authoring._n("at", *map(num, points[0])), sheet_authoring._n("size", *map(num, points[1])),
                                  sheet_authoring._n("stroke", sheet_authoring._n("width", num(0)), sheet_authoring._n("type", sheet_authoring._y("default"))), sheet_authoring._uuid())
    node = pin_wiring.wire_node(*points)
    node.name = tag
    return node


def _insert(root: Path, *nodes) -> None:
    _save(root, lambda sheet: sheet.children.__setitem__(slice(-1, -1), list(nodes)))


def test_a_bus_entry_a_moved_pin_leaves_on_a_wire_is_refused_whatever_the_erc_severities(root, tools):
    """KiCad joins a bus entry to the middle of a bus only. Mutant: a bus entry joins the body of a wire -> ok, and the entry is cut off."""
    _insert(root, _node("bus_entry", F.A_OUT, (2.54, 2.54)))
    pro = root.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    data.setdefault("erc", {}).setdefault("rule_severities", {}).update({"wire_dangling": "ignore", "unconnected_wire_endpoint": "ignore"})
    write_layer.save_project(data, pro)
    before = snapshot(root)
    result = _refused(tools["move_sheet_symbols"](str(root), [{"sheet": "A", "offset": [-2.54, 0]}]), "drag_crosses_connection", before, root)
    assert result["crossings"][0]["point"] == list(F.A_OUT)


def test_a_bus_entry_on_the_body_of_a_bus_moves_with_it():
    """In memory: a bus on a moved pin, an entry on its middle and the wire at the entry's end are one group."""
    sheet = write_layer.SExp.list("kicad_sch", _node("bus", (0, 0), (25.4, 0)), _node("bus_entry", (12.7, 0), (2.54, 2.54)), _node("wire", (15.24, 2.54), (15.24, 12.7)))
    groups = set(sheet_symbols._groups(sheet).values())
    assert [sorted(k[0] for k in g) for g in groups] == [["bus", "bus_entry", "wire"]] and sheet_symbols._crossings(sheet) == {}


# --------------------------------------------------------------------------- the other findings of review 1 on a move


def test_an_item_that_is_lost_is_never_silent():
    old = write_layer.SExp.list("kicad_sch", _node("wire", (0, 0), (10, 0)), _node("wire", (0, 20), (10, 20)))
    new = copy.deepcopy(old)
    new.children.pop()
    assert sheet_symbols._group_changes(old, new, set()) == [{"type": "wiring_changed", "parts": []}]


def _move_in_memory(root: Path, change, **spec) -> tuple[dict, object]:
    sheet = write_layer.load(root)
    node = next(s for s in se._kids(sheet, "sheet") if sheet_tree.sheet_name_property(s) == "A")
    change(node)
    where, spec, node = sheet_symbols._specs(sheet, [{"sheet": "A", **spec}], "moves", sheet_symbols._MOVE_KEYS)[0]
    return sheet_symbols._move_one(where, spec, node)[0], node


def test_a_pin_on_the_grid_stays_on_it_beside_one_that_is_not(root):
    """IN and the corner are off the grid in x, OUT is on it. Mutant: snap the corner unless every pin is on the grid."""
    def shift(node):
        se._set_at(node, 101.0, 50.8)
        write_layer.set_number(node.find_children("size")[0], 0, 31.08)
        se._set_at(node.find_children("pin")[0], 101.0, 55.88)
    row, _moved = _move_in_memory(root, shift, offset=[2.54, 2.54])
    assert row["at"] == [103.54, 53.34] and row["pins"][1]["at"] == [134.62, 58.42]
    row, _moved = _move_in_memory(root, lambda n: (shift(n), [n.children.remove(p) for p in n.find_children("pin")]), offset=[0, 2.54])
    assert row["at"] == [101.0, 53.34]  # nothing was asked in x


def test_a_text_at_the_right_edge_moves_with_it(root):
    def place(node):
        se._set_at(next(p for p in node.find_children("property") if p.get_string(0) == "Sheetname"), 133.35, 60.96)
    row, _moved = _move_in_memory(root, place, width=40.64)
    assert row["name_at"] == [143.51, 60.96] and row["file_at"][0] == 101.6


def _twice(node, tag, name=None):
    found = [c for c in node.find_children(tag) if name is None or c.get_string(0) == name]
    node.children.append(copy.deepcopy(found[0]))


@pytest.mark.parametrize(("change", "spec", "says"), [
    (lambda n: write_layer.set_number(n.find_children("pin")[0].find_children("at")[0], 2, 45), {"width": 40.64}, "names no edge"),
    (lambda n: n.find_children("pin")[0].children.remove(n.find_children("pin")[0].find_children("uuid")[0]), {"offset": [2.54, 0]}, "no uuid of its own"),
    (lambda n: _twice(n, "pin"), {"offset": [2.54, 0]}, "no uuid of its own"),
    (lambda n: n.children.remove(n.find_children("uuid")[0]), {"offset": [2.54, 0]}, "no uuid of its own"),
    (lambda n: _twice(n, "property", "Sheetname"), {"name_at": [1, 1]}, "fields, not one"),
], ids=["pin without an edge", "pin without a uuid", "pin uuid twice", "sheet without a uuid", "two name fields"])
def test_a_sheet_symbol_whose_change_cannot_be_checked_is_refused(root, change, spec, says):
    with pytest.raises(sheet_authoring.SheetAuthoringError, match=says):
        _move_in_memory(root, change, **spec)


@pytest.mark.parametrize("spell", [str, str.upper], ids=["same", "other case"])
def test_two_sheet_symbols_with_one_uuid_are_refused(root, spell):
    """KiCad reads a uuid without regard to case."""
    sheet = write_layer.load(root)
    a, b = se._kids(sheet, "sheet")
    write_layer.set_string(a.find_children("uuid")[0], 0, "abcdef01-0000-4000-8000-000000000001")
    write_layer.set_string(b.find_children("uuid")[0], 0, spell(se._uuid(a)))
    for name in "AB":  # either spelling may be the selected one
        with pytest.raises(sheet_authoring.SheetAuthoringError, match="no uuid of its own"):
            sheet_symbols._specs(sheet, [{"sheet": name, "new": "Z"}], "renames", {"sheet", "new"})


# --------------------------------------------------------------------------- the other findings of review 1 on a rename


def test_each_half_of_the_sheet_list_check_fires(root, tools, monkeypatch):
    """Mutants: do not compare the renamed sheet, do not compare the others, accept a sheet that is not listed."""
    real = sheet_symbols._listed
    before = snapshot(root)

    def changed(old, new):
        def listed(sheet, parent, node):
            return {p: new if name == old else name for p, name in real(sheet, parent, node).items() if not (name == old and new is None)}
        return listed
    for old, new in (("/Z/", "/A/"), ("/Z/", "/ZZ/"), ("/B/", None)):
        monkeypatch.setattr(sheet_symbols, "_listed", changed(old, new))
        result = _refused(tools["rename_sheet"](str(root), [{"sheet": "A", "new": "Z"}]), "write_not_verified", before, root)
        assert result["check"] == "sheet_listed", (old, new)
    calls = []
    monkeypatch.setattr(sheet_symbols, "_listed", lambda *a: calls.append(1) or changed("/B/", "/C/" if len(calls) == 2 else "/B/")(*a))
    assert _refused(tools["rename_sheet"](str(root), [{"sheet": "A", "new": "Z"}]), "write_not_verified", before, root)["check"] == "sheet_listed"


@pytest.mark.parametrize("new", ["a{slash}b"])
def test_a_name_kicad_shows_differently_is_refused(root, tools, new):
    before = snapshot(root)
    assert _refused(tools["rename_sheet"](str(root), [{"sheet": "A", "new": new}]), "write_not_verified", before, root)["check"] == "sheet_listed"


# --------------------------------------------------------------------------- delta review 1


def test_nets_of_two_sheets_with_one_name_are_told_apart_by_their_pins_only():
    """Mutants: take the first of the possible names; pair a net that could have two names."""
    paths, pins, empty = [("/", "/"), ("/A/", "/A/"), ("/A/", "/Q/")], frozenset({("R1", "1")}), frozenset()
    assert sheet_symbols._net_names({"/A/X": pins}, {"/Q/X": pins}, paths) == [{"net": "/A/X", "now": "/Q/X", "pins": ["R1.1"], "cause": "path"}]
    with pytest.raises(sheet_authoring.SheetAuthoringError, match="cannot be told apart"):
        sheet_symbols._net_names({"/A/X": empty}, {"/A/X": empty, "/Q/X": empty}, paths)


@pytest.mark.parametrize("content", [
    {"net_settings": {"netclass_assignments": {"/A/LOC": [1]}}},
    {"net_settings": {"netclass_patterns": [{"pattern": 1, "netclass": "Fast"}]}}])
def test_net_rules_in_a_shape_kicad_does_not_write_are_refused(root, monkeypatch, content):
    monkeypatch.setattr(sheet_symbols, "json", types.SimpleNamespace(loads=lambda text: content))
    with pytest.raises(sheet_authoring.SheetAuthoringError) as refused:
        sheet_symbols._rule_warnings(sheet_tree.walk(root), [], [], False)
    assert refused.value.code == "project_file_unreadable"


def test_a_class_assigned_as_one_name_is_read_too(root, monkeypatch):
    """Net settings before version 4 hold one class name per net, empty for none."""
    content = {"net_settings": {"netclass_assignments": {"/A/LOC": "Fast", "/A/IN": ""}, "netclass_patterns": None}}
    monkeypatch.setattr(sheet_symbols, "json", types.SimpleNamespace(loads=lambda text: content))
    assert sheet_symbols._assigned(sheet_tree.walk(root)) == {"/A/LOC": {"Fast"}, "/A/IN": set()}
