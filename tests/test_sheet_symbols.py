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

from boardproof import kicad_cli, pin_wiring, sheet_authoring, sheet_editing as se, sheet_rename, sheet_symbols, sheet_tree, write_layer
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


def _raw(sch: Path, name: str) -> dict:
    """The raw (at), (size), pin and text positions of a sheet symbol."""
    node = _sheet(sch, name)
    size = node.find_children("size")[0]
    return {"at": se._at(node)[:2], "size": (size.get_float(0), size.get_float(1)),
            "pins": {p.get_string(0): se._at(p)[:2] for p in node.find_children("pin")},
            "texts": {p.get_string(0): se._at(p)[:2] for p in node.find_children("property")}}


def _wires(sch: Path) -> set:
    return {tuple(se._wire_ends(w)) for w in children(sch, "wire")}


def _labels(sch: Path) -> dict:
    return {n.get_string(0): se._at(n)[:2] for n in children(sch, "label")}


def _refused(result: dict, code: str, before: dict, sch: Path) -> dict:
    assert result["ok"] is False and result["code"] == code, result
    assert snapshot(sch) == before
    return result


def _save(root: Path, change) -> None:
    node = write_layer.load(root)
    change(node)
    write_layer.save(node, root)


def _unlink(root: Path, tools: dict) -> None:
    """Without the wire from A to B, whose label in the middle keeps one of them from moving alone."""
    assert tools["delete_wires"](str(root), [{"net": "LINK"}], allow_connectivity_change=True)["ok"]
    assert tools["delete_labels"](str(root), [{"texts": ["LINK"]}], allow_connectivity_change=True)["ok"]


# --------------------------------------------------------------------------- move and resize


def test_a_new_size_moves_the_pins_and_texts_of_the_right_and_bottom_edge(root, tools):
    before_nets = nets(root)
    result = tools["move_sheet_symbols"](str(root), [{"sheet": "B", "to": [177.8, 50.8], "width": 50.8, "height": 38.1}, {"sheet": "A", "width": 20.32}])
    assert result["ok"] is True, result
    assert _raw(root, "B") == {"at": (177.8, 50.8), "size": (50.8, 38.1), "pins": {"IN": F.B_IN, "LOOSE": (182.88, 88.9)},
                               "texts": {"Sheetname": (177.8, 50.0884), "Sheetfile": (177.8, 89.4884)}}
    assert _raw(root, "A")["pins"] == {"IN": F.A_IN, "OUT": (121.92, 55.88)}
    assert ((121.92, 55.88), F.B_IN) in _wires(root) and ((182.88, 88.9), (182.88, 96.52)) in _wires(root)
    assert nets(root) == before_nets


def test_the_texts_go_where_asked_and_kicad_no_longer_places_them(root, tools):
    result = tools["move_sheet_symbols"](str(root), [{"sheet": "A", "name_at": [110, 60.5], "file_at": [110, 62.5]}])
    assert result["ok"] is True and (result["moved"][0]["name_at"], result["moved"][0]["file_at"]) == ([110, 60.5], [110, 62.5]), result
    assert _raw(root, "A")["texts"] == {"Sheetname": (110, 60.5), "Sheetfile": (110, 62.5)} and _raw(root, "A")["at"] == (101.6, 50.8)
    assert not _sheet(root, "A").find_children("fields_autoplaced") and _sheet(root, "B").find_children("fields_autoplaced")


def test_elbow_adds_a_jog_in_place_of_a_slanted_wire(root, tools):
    before_nets = nets(root)
    result = tools["move_sheet_symbols"](str(root), [{"sheet": "A", "offset": [-5.08, 25.4]}], wire_mode="elbow")
    assert result["ok"] is True and result["wiring"]["slanted"] == [] and len(result["wiring"]["elbows"]) == 2, result
    assert _wires(root) == {(F.R1_PIN, (96.52, 55.88)), ((96.52, 55.88), (96.52, 81.28)), ((127.0, 55.88), F.B_IN), ((127.0, 55.88), (127.0, 81.28)),
                            (F.B_LOOSE, F.LOOSE_END)}
    assert nets(root) == before_nets


def test_a_dragged_label_in_the_middle_of_a_wire_that_would_slant_is_a_connectivity_change(root, tools):
    """The label LINK sits on the body of the wire: a slant leaves it behind."""
    before = snapshot(root)
    result = _refused(tools["move_sheet_symbols"](str(root), [{"sheet": "A", "offset": [0, 25.4]}]), "connectivity_changed", before, root)
    assert any(c["type"] == "wiring_split" for c in result["connectivity"]["changes"]["items"])


def test_leaving_the_wiring_is_refused_also_where_the_netlist_shows_nothing(root, tools):
    """B.LOOSE joins no symbol pin. Mutant: drop the geometry comparison -> the netlist alone says nothing changed."""
    _unlink(root, tools)
    before, before_nets = snapshot(root), nets(root)
    move = [{"sheet": "B", "offset": [25.4, 0]}]
    result = _refused(tools["move_sheet_symbols"](str(root), move, wire_mode="leave"), "connectivity_changed", before, root)
    assert [c["type"] for c in result["connectivity"]["changes"]["items"]] == ["wiring_split"]
    allowed = tools["move_sheet_symbols"](str(root), move, wire_mode="leave", allow_connectivity_change=True)
    assert allowed["ok"] is True and allowed["written"] is True and allowed["connectivity"]["changed"] is True, allowed
    assert (F.B_LOOSE, F.LOOSE_END) in _wires(root) and nets(root) == before_nets


def test_landing_on_other_wiring_is_refused_also_where_the_netlist_shows_nothing(root, tools):
    """The end of LOOSE's stub would land on the label FREE, which has no symbol pin either."""
    assert tools["add_labels"](str(root), [F.label("FREE", (182.88, 109.22))])["status"] == "ok"
    before = snapshot(root)
    result = _refused(tools["move_sheet_symbols"](str(root), [{"sheet": "A", "offset": [0, 25.4]}, {"sheet": "B", "offset": [0, 25.4]}]), "connectivity_changed", before, root)
    assert [c["type"] for c in result["connectivity"]["changes"]["items"]] == ["wiring_joined"]


def test_a_pin_on_the_body_of_a_wire_is_refused_even_when_allowed(root, tools):
    """kicad-cli joins no pin to the middle of a wire, so neither netlist nor geometry groups show it (issue 529)."""
    assert tools["add_wires"](str(root), [F.wire((203.2, 40.64), (203.2, 139.7))])["status"] == "ok"
    before = snapshot(root)
    result = tools["move_sheet_symbols"](str(root), [{"sheet": "B", "offset": [25.4, 38.1]}], wire_mode="leave", allow_connectivity_change=True)
    _refused(result, "drag_crosses_connection", before, root)
    assert result["crossings"][0]["point"] == [203.2, 93.98]


def test_a_junction_elsewhere_on_the_wire_does_not_join_the_pin(root, tools):
    """Mutant: any junction on the sheet exempts the crossing."""
    _insert(root, _node("wire", (203.2, 40.64), (203.2, 139.7)), _junction(203.2, 119.38))
    before = snapshot(root)
    result = tools["move_sheet_symbols"](str(root), [{"sheet": "B", "offset": [25.4, 38.1]}], wire_mode="leave", allow_connectivity_change=True)
    _refused(result, "drag_crosses_connection", before, root)
    assert [c["point"] for c in result["crossings"]] == [[203.2, 93.98]]


def test_a_wire_that_would_shrink_to_a_point_is_refused(root, tools):
    before = snapshot(root)
    result = tools["move_sheet_symbols"](str(root), [{"sheet": "A", "offset": [-38.1, 0]}])
    _refused(result, "wire_collapses", before, root)


@pytest.mark.parametrize("spec", [{"height": 5.08}, {"width": 5.08}])
def test_an_edge_too_short_for_a_pin_is_refused(root, tools, spec):
    before = snapshot(root)
    result = _refused(tools["move_sheet_symbols"](str(root), [{"sheet": "B", **spec}]), "pin_off_edge", before, root)
    assert "5.08 mm along" in result["reason"]


def test_a_dry_run_and_a_move_that_is_done_already_write_nothing(root, tools):
    before = snapshot(root)
    preview = tools["move_sheet_symbols"](str(root), [{"sheet": "B", "offset": [25.4, 0]}], dry_run=True)
    assert preview["ok"] is True and preview["written"] is False and preview["would_move"][0]["at"] == [203.2, 50.8], preview
    same = tools["move_sheet_symbols"](str(root), [{"sheet": "B", "to": [177.8, 50.8], "width": 30.48}])
    assert same["ok"] is True and same["written"] is False and "nothing to write" in same["note"], same
    assert snapshot(root) == before


@pytest.mark.parametrize(("moves", "more", "code"), [
    ([], {}, "invalid_spec"),
    ([{"sheet": "A"}], {}, "invalid_spec"),
    ([{"to": [1, 2]}], {}, "invalid_spec"),
    ([{"sheet": "A", "to": [1, 2], "offset": [1, 2]}], {}, "invalid_spec"),
    ([{"sheet": "A", "to": [1]}], {}, "invalid_spec"),
    ([{"sheet": "A", "offset": [float("nan"), 0]}], {}, "invalid_spec"),
    ([{"sheet": "A", "width": 0}], {}, "invalid_spec"),
    ([{"sheet": "A", "width": True}], {}, "invalid_spec"),
    ([{"sheet": "A", "colour": "red"}], {}, "invalid_spec"),
    ([{"sheet": "A", "offset": [1.27, 0]}, {"sheet": "A", "width": 40.64}], {}, "invalid_spec"),
    ([{"sheet": "A", "offset": [1.27, 0]}], {"wire_mode": "stub"}, "invalid_spec"),
    ([{"sheet": "A", "offset": [1.27, 0]}], {"dry_run": "yes"}, "invalid_spec"),
    ([{"sheet": "NOPE", "offset": [1.27, 0]}], {}, "sheet_not_found"),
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


# --------------------------------------------------------------------------- a parent below the root, in a subfolder, used twice


TWIN = "11111111-1111-4111-8111-111111111111"


@pytest.fixture(scope="module")
def nested_template(template, tmp_path_factory) -> Path:
    """root -> Mid and Mid2 (both sub/mid.kicad_sch) -> Leaf (sub/leaf.kicad_sch: R50 on the local label LOC)."""
    root, tools = copy_of(template, tmp_path_factory.mktemp("t524n") / "p"), make_tools()
    mid, leaf = root.parent / "sub" / "mid.kicad_sch", root.parent / "sub" / "leaf.kicad_sch"
    mid.parent.mkdir()
    F.ok(tools["create_sheets"](str(root), [{"file": "sub/mid.kicad_sch"}, {"file": "sub/leaf.kicad_sch"}]))
    F.ok(tools["add_symbols"](str(leaf), [F.resistor("R50", 50.8, 50.8)]))
    F.ok(tools["add_labels"](str(leaf), [F.label("LOC", (50.8, 46.99))]))
    F.ok(tools["add_sheet_symbols"](str(root), [{"file": "sub/mid.kicad_sch", "name": "Mid", "x": 25.4, "y": 127.0, "pins": [{"name": "P", "direction": "input"}]}]))
    F.ok(tools["add_sheet_symbols"](str(mid), [{"file": "leaf.kicad_sch", "name": "Leaf", "x": 50.8, "y": 50.8, "pins": [{"name": "Q", "direction": "input"}]}], root_sch=str(root)))

    def twin(node):
        source = next(s for s in se._kids(node, "sheet") if sheet_tree.sheet_name_property(s) == "Mid")
        other = copy.deepcopy(source)
        write_layer.set_string(next(p for p in se._kids(other, "property") if p.get_string(0) == "Sheetname"), 1, "Mid2")
        write_layer.set_string(other.find_children("uuid")[0], 0, TWIN)
        se._set_at(other, 76.2, 127.0)
        node.children.insert(node.children.index(source) + 1, other)
    _save(root, twin)
    return root


@pytest.fixture
def nested(nested_template, tmp_path) -> tuple[Path, Path]:
    root = copy_of(nested_template, tmp_path / "n")
    return root, root.parent / "sub" / "mid.kicad_sch"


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


def test_a_net_that_takes_the_name_of_another_sheet_is_reported_as_kicad_lists_it(root, tools):
    """Without the label LINK the net between A and B is named after one of them, and KiCad picks by name."""
    assert tools["delete_labels"](str(root), [{"texts": ["LINK"]}], allow_connectivity_change=True)["ok"]
    assert "/A/OUT" in nets(root)
    result = tools["rename_sheet"](str(root), [{"sheet": "A", "new": "Z"}])
    assert result["ok"] is True, result
    assert {"net": "/A/OUT", "now": "/B/IN", "pins": ["R10.2", "R20.1"], "cause": "other_driver"} in result["nets_renamed"]
    assert nets(root)["/B/IN"] == ["R10.2", "R20.1"]


def test_two_names_can_be_swapped_and_a_taken_name_is_refused(root, tools):
    before = snapshot(root)
    for new in ("B", "b"):
        _refused(tools["rename_sheet"](str(root), [{"sheet": "A", "new": new}]), "sheet_name_taken", before, root)
    _refused(tools["rename_sheet"](str(root), [{"sheet": "A", "new": "C"}, {"sheet": "B", "new": "C"}]), "sheet_name_taken", before, root)
    files = {n: sheet_tree.sheet_file_property(_sheet(root, n))[0] for n in "AB"}
    result = tools["rename_sheet"](str(root), [{"sheet": "A", "new": "B"}, {"sheet": "B", "new": "A"}])
    assert result["ok"] is True and result["count"] == 2, result
    assert {n: sheet_tree.sheet_file_property(_sheet(root, n))[0] for n in "AB"} == {"A": files["B"], "B": files["A"]}
    assert "/B/LOC" in nets(root)


@pytest.mark.parametrize("new", ["", " A2", "A2 ", "a\nb", "a\u2028b", "a\u200bb", "a/b", "${TITLE}", None, 3])
def test_a_name_kicad_would_read_differently_is_refused(root, tools, new):
    before = snapshot(root)
    _refused(tools["rename_sheet"](str(root), [{"sheet": "A", "new": new}]), "invalid_spec", before, root)


def test_a_dry_run_and_the_name_it_has_write_nothing(root, tools):
    before = snapshot(root)
    preview = tools["rename_sheet"](str(root), [{"sheet": "A", "new": "Z"}], dry_run=True)
    assert preview["ok"] is True and preview["written"] is False and preview["would_rename"][0]["new"] == "Z" and preview["nets_renamed_count"] == 2, preview
    same = tools["rename_sheet"](str(root), [{"sheet": "A", "new": "A"}])
    assert same["ok"] is True and same["written"] is False and same["renamed"][0]["unchanged"] is True, same
    assert snapshot(root) == before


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


def test_an_unreadable_pattern_and_a_custom_rule_are_warnings(root, tools, monkeypatch):
    """The text of the rules file is handed in by a patched reader: a test may not write a .kicad_dru by hand."""
    _project(root, netclass_patterns=[{"netclass": "Fast", "pattern": "/A{1}/IN"}])
    real = sheet_rename._project_rules
    rules = "(version 1) (rule r (condition \"A.memberOfSheet('/A/')\") (constraint clearance (min 1mm)))"
    monkeypatch.setattr(sheet_rename, "_project_rules", lambda tree: (*real(tree)[:2], rules))
    result = tools["rename_sheet"](str(root), [{"sheet": "A", "new": "Z"}], dry_run=True)
    assert result["ok"] is True and [w["code"] for w in result["warnings"]] == ["net_rule_uncertain", "rules_file_mentions_sheet"], result


def test_an_unreadable_project_file_refuses_the_rename(root, tools, monkeypatch):
    def boom(text):
        raise ValueError("not json")
    monkeypatch.setattr(sheet_rename, "json", types.SimpleNamespace(loads=boom))
    before = snapshot(root)
    _refused(tools["rename_sheet"](str(root), [{"sheet": "A", "new": "Z"}]), "project_file_unreadable", before, root)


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


@pytest.fixture
def bus(root, tools) -> Path:
    """A bus between two sheet pins D[0..1], and a bus of its own elsewhere."""
    _unlink(root, tools)
    for name, side in (("A", "right"), ("B", "left")):
        F.ok(tools["add_sheet_pins"](str(root), [{"sheet": name, "pins": [{"name": "D[0..1]", "direction": "bidirectional", "side": side, "offset": 15.24}]}]))
    _insert(root, _node("bus", (132.08, 66.04), (177.8, 66.04)), _node("bus", (25.4, 152.4), (50.8, 152.4)))
    return root


# --------------------------------------------------------------------------- the other findings of review 1 on a move


def test_wiring_between_two_symbols_that_move_differently_is_dragged_at_both_ends(root, tools):
    """Mutant: carry the wiring whole without comparing the steps."""
    result = tools["move_sheet_symbols"](str(root), [{"sheet": "A", "offset": [-2.54, 0]}, {"sheet": "B", "offset": [2.54, 0]}])
    assert result["ok"] is True, result
    assert ((129.54, 55.88), (180.34, 55.88)) in _wires(root) and _labels(root)["LINK"] == (152.4, 55.88)


def test_a_crossing_that_was_there_before_does_not_block_a_move(root, tools):
    F.ok(tools["add_symbols"](str(root), [F.resistor("R9", 63.5, 127.0)]))
    _insert(root, _node("wire", (50.8, 123.19), (76.2, 123.19)))  # over pin 1 of R9
    assert sheet_symbols._crossings(write_layer.load(root))
    result = tools["move_sheet_symbols"](str(root), [{"sheet": "B", "offset": [2.54, 0]}])
    assert result["ok"] is True, result


def test_a_pin_that_lands_on_a_junction_on_a_wire_joins_it(root, tools):
    """KiCad does join them there, so the refusal is the change of connectivity and not a crossing."""
    _unlink(root, tools)
    _insert(root, _node("wire", (203.2, 88.9), (203.2, 139.7)))
    _insert(root, sheet_authoring._n("junction", sheet_authoring._n("at", sheet_authoring._num(203.2), sheet_authoring._num(93.98)),
                                     sheet_authoring._n("diameter", sheet_authoring._num(0)), sheet_authoring._uuid()))
    before = snapshot(root)
    result = _refused(tools["move_sheet_symbols"](str(root), [{"sheet": "B", "offset": [25.4, 38.1]}], wire_mode="leave"), "connectivity_changed", before, root)
    assert "wiring_joined" in {c["type"] for c in result["connectivity"]["changes"]["items"]}


def test_a_new_loose_end_is_refused_unless_a_connectivity_change_was_allowed(root, monkeypatch):
    """Mutant: let the loose-end types through without a connectivity change."""
    real, seen = sheet_authoring.erc_census, []

    def census(path):
        seen.append(path)
        return real(path) + Counter({("label_dangling", "error"): len(seen) - 1})
    monkeypatch.setattr(sheet_authoring, "erc_census", census)
    before = snapshot(root)
    result = sheet_symbols.move_sheet_symbols(str(root), [{"sheet": "B", "offset": [2.54, 0]}])
    assert _refused(result, "write_not_verified", before, root)["erc_new_violations"] == {"label_dangling/error": 1}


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


@pytest.mark.parametrize("new", ["a{slash}b", "a{colon}b", "a@{1+1}"])
def test_a_name_kicad_shows_differently_is_refused(root, tools, new):
    before = snapshot(root)
    assert _refused(tools["rename_sheet"](str(root), [{"sheet": "A", "new": new}]), "write_not_verified", before, root)["check"] == "sheet_listed"


# --------------------------------------------------------------------------- delta review 1


def _set_name(node, old: str, new: str) -> None:
    sheet = next(s for s in se._kids(node, "sheet") if sheet_tree.sheet_name_property(s) == old)
    write_layer.set_string(next(p for p in se._kids(sheet, "property") if p.get_string(0) == "Sheetname"), 1, new)


def test_one_of_two_sheets_with_the_same_name_can_be_renamed(root, tools):
    """The repair of a duplicate name: the other sheet keeps the path /A/."""
    uid = se._uuid(_sheet(root, "B"))
    _save(root, lambda node: _set_name(node, "B", "A"))
    result = tools["rename_sheet"](str(root), [{"uuid": uid, "new": "Q"}])
    assert result["ok"] is True and result["written"] is True and result["paths"] == [{"path": "/A/", "now": "/Q/"}], result
    assert all(r["cause"] == "path" for r in result["nets_renamed"])


def test_nets_of_two_sheets_with_one_name_are_told_apart_by_their_pins_only():
    """Mutants: take the first of the possible names; pair a net that could have two names."""
    paths, pins, empty = [("/", "/"), ("/A/", "/A/"), ("/A/", "/Q/")], frozenset({("R1", "1")}), frozenset()
    assert sheet_symbols._net_names({"/A/X": pins}, {"/Q/X": pins}, paths) == [{"net": "/A/X", "now": "/Q/X", "pins": ["R1.1"], "cause": "path"}]
    with pytest.raises(sheet_authoring.SheetAuthoringError, match="cannot be told apart"):
        sheet_symbols._net_names({"/A/X": empty}, {"/A/X": empty, "/Q/X": empty}, paths)


@pytest.mark.parametrize("content", [
    [], {"net_settings": [1]}, {"net_settings": {"netclass_assignments": 5}}, {"net_settings": {"netclass_assignments": ["/A/LOC"]}},
    {"net_settings": {"netclass_assignments": [{"netname": "/A/LOC", "netclass": "Fast"}]}}, {"net_settings": {"netclass_assignments": {"/A/LOC": [1]}}},
    {"net_settings": {"netclass_assignments": {"/A/LOC": 1}}}, {"net_settings": {"netclass_patterns": 5}}, {"net_settings": {"netclass_patterns": ["/A/*"]}},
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


# --------------------------------------------------------------------------- delta review 2


def _junction(x: float, y: float):
    num = sheet_authoring._num
    return sheet_authoring._n("junction", sheet_authoring._n("at", num(x), num(y)), sheet_authoring._n("diameter", num(0)), sheet_authoring._uuid())


def test_a_junction_joins_a_bus_entry_to_the_middle_of_a_wire_in_kicad(root, tools):
    """Measured: the entry bridges the wires of R7 and R8 only with the junction; ``_groups`` and ``_crossings`` say the same."""
    F.ok(tools["add_symbols"](str(root), [F.resistor("R7", 50.8, 120.65), F.resistor("R8", 101.6, 130.81)]))  # pins at y 124.46 and 127
    _insert(root, _node("wire", (50.8, 124.46), (76.2, 124.46)), _node("bus_entry", (63.5, 124.46), (2.54, 2.54)), _node("wire", (66.04, 127.0), (101.6, 127.0)))

    def state() -> tuple[bool, bool, bool]:
        sheet = write_layer.load(root)
        entry = next(k for k in sheet_symbols._items(sheet) if k[0] == "bus_entry")
        return (any({"R7.2", "R8.1"} <= set(v) for v in nets(root).values()), len([k for k in sheet_symbols._groups(sheet)[entry] if k[0] == "wire"]) == 2,
                any(k == entry for _line, k in sheet_symbols._crossings(sheet)))
    assert state() == (False, False, True)
    _insert(root, _junction(63.5, 124.46))
    assert state() == (True, True, False)


def test_landing_on_a_junction_with_a_bus_entry_is_a_change_that_can_be_allowed(root, tools):
    _insert(root, _junction(160.02, 81.28), _node("bus_entry", (160.02, 81.28), (2.54, 2.54)))
    moves, before = [{"sheet": n, "offset": [0, 25.4]} for n in "AB"], snapshot(root)
    _refused(tools["move_sheet_symbols"](str(root), moves), "connectivity_changed", before, root)
    result = tools["move_sheet_symbols"](str(root), moves, allow_connectivity_change=True)
    assert result["ok"] is True and result["written"] is True and result["connectivity"]["changed"] is True, result


def test_a_uuid_in_upper_case_is_the_one_kicad_lists_in_lower_case(root, tools):
    def upper(node):
        uid = next(s for s in se._kids(node, "sheet") if sheet_tree.sheet_name_property(s) == "A").find_children("uuid")[0]
        write_layer.set_string(uid, 0, uid.get_string(0).upper())
    _save(root, upper)
    result = tools["rename_sheet"](str(root), [{"sheet": "A", "new": "Z"}])
    assert result["ok"] is True and result["paths"] == [{"path": "/A/", "now": "/Z/"}], result


def test_a_sheet_that_keeps_a_name_kicad_spells_differently_does_not_block_the_call(root, tools):
    _save(root, lambda node: _set_name(node, "B", "a{colon}b"))
    result = tools["rename_sheet"](str(root), [{"sheet": "A", "new": "Z"}, {"sheet": "a{colon}b", "new": "a{colon}b"}], dry_run=True)
    assert result["ok"] is True and result["count"] == 1 and result["paths"] == [{"path": "/A/", "now": "/Z/"}], result


def test_a_sheet_listed_outside_the_sheet_above_it_is_refused(nested):
    root, _mid = nested
    tree = sheet_tree.walk(root)
    listed = sheet_symbols._listed(types.SimpleNamespace(tree=tree), root, write_layer.load(root))
    assert ("Mid", "Leaf") in sheet_symbols._own_names(tree, listed).values()
    leaf = next(path for path, name in listed.items() if name == "/Mid/Leaf/")
    with pytest.raises(sheet_authoring.SheetAuthoringError, match="below the sheet above it"):
        sheet_symbols._own_names(tree, {**listed, leaf: "/Else/Leaf/"})
