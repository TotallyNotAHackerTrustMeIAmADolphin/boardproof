"""replace_symbols from a symbol with stacked pins to one with fewer pins (issue 621), with real kicad-cli.

Q1 is KiCad's own 8-pin FET symbol ``Transistor_FET:IRF8721PBF-1`` (1 to 3 = S on one point, 4 = G, 5 to 8 = D on
one point); ``Transistor_FET:Q_NMOS_GSD`` (1 = G, 2 = S, 3 = D) draws its pins on the same three points. The library
offsets are (2.54, -5.08) S, (-5.08, 0) G and (2.54, 5.08) D, so with Q1 at (101.6, 101.6) the points below follow by hand.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import kicad_cli, sheet_authoring, sheet_editing, write_layer
from boardproof.toolsets import library as library_toolset
from boardproof.toolsets import project as project_toolset
from tests._fixture_copy import copy_fixture
from tests.test_replace_symbols import _bytes, _nets, _pin, _symbol, _symbol_node, _tools

_OLD, _NEW = "Transistor_FET:IRF8721PBF-1", "Transistor_FET:Q_NMOS_GSD"
_S, _G, _D = (104.14, 106.68), (96.52, 101.6), (104.14, 96.52)
_ONE_PER_STACK = {"1": "2", "4": "1", "5": "3"}
_FULL = {"1": "2", "2": "2", "3": "2", "4": "1", "5": "3", "6": "3", "7": "3", "8": "3"}


@pytest.fixture(scope="module")
def made(tmp_path_factory) -> Path:
    """Q1 with a label (on a stub wire) at each of its three points, and R1 (SRC, GATE) and R2 (DRN, GATE) on the same nets."""
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")
    folder = tmp_path_factory.mktemp("stacked") / "proj"
    sch = Path(project_toolset._project_create(str(folder), "demo")["schematic_path"])
    tools = _tools()
    assert tools["add_symbols"](str(sch), [
        {"lib_id": _OLD, "x": 101.6, "y": 101.6, "ref": "Q1", "properties": {"LCSC": "C1", "MPN": "OLDPART"}},
        {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "10k"},
        {"lib_id": "Device:R", "x": 76.2, "y": 50.8, "ref": "R2", "value": "10k"},
    ])["status"] == "ok"
    points = [(_S, "SRC"), (_G, "GATE"), (_D, "DRN"), ((50.8, 46.99), "SRC"), ((50.8, 54.61), "GATE"), ((76.2, 46.99), "DRN"), ((76.2, 54.61), "GATE")]
    assert tools["add_labels"](str(sch), [{"kind": "label", "x": x, "y": y, "text": t, "snap": False} for (x, y), t in points])["status"] == "ok"
    return sch


@pytest.fixture
def fet(made, tmp_path) -> Path:
    copy_fixture(made.parent, tmp_path / "proj")
    return tmp_path / "proj" / made.name


def _swap(sch: Path, pin_map: dict[str, str], **kwargs) -> dict:
    kwargs.setdefault("dry_run", True)
    spec = {"reference": "Q1", "lib_id": _NEW, "pin_map": pin_map, **kwargs.pop("spec", {})}
    return _tools()["replace_symbols"](str(sch), [spec], **{"detail": True, **kwargs})


def _rename(node, ref: str) -> None:
    write_layer.set_string(sheet_editing._property(node, "Reference"), 1, ref)
    write_layer.set_string(node.find_children("instances")[0].find_children("project")[0].find_children("path")[0].find_children("reference")[0], 0, ref)


def _types(result: dict) -> set[str]:
    return {c["type"] for c in result["connectivity"]["changes"]["items"]}


def _q1(sch: Path) -> dict[str, set[str]]:
    return {name: {p for r, p in nodes if r == "Q1"} for name, nodes in _nets(sch).items()}


def test_several_old_pins_of_one_net_go_to_one_new_pin(fet):
    assert _q1(fet) == {"/SRC": {"1", "2", "3"}, "/GATE": {"4"}, "/DRN": {"5", "6", "7", "8"}}
    first = _symbol_node(fet, "Q1").find_children("pin")[0]
    assert first.get_string(0) == "1"
    result = _swap(fet, _FULL, dry_run=False)
    assert result["ok"] is True and result["written"] is True and result["connectivity"]["changed"] is False, result
    assert _q1(fet) == {"/SRC": {"2"}, "/GATE": {"1"}, "/DRN": {"3"}}
    assert result["replaced"][0]["absorbed_old_pins"] == []
    now = {p.get_string(0): sheet_editing._uuid(p) for p in _symbol_node(fet, "Q1").find_children("pin")}
    assert now["2"] == sheet_editing._uuid(first)  # of several old pins the first one hands on its uuid


def test_the_other_pins_of_a_stack_are_absorbed_and_listed(fet):
    result = _swap(fet, _ONE_PER_STACK, dry_run=False)
    assert result["ok"] is True and result["connectivity"]["changed"] is False, result
    assert _q1(fet) == {"/SRC": {"2"}, "/GATE": {"1"}, "/DRN": {"3"}}
    entry = result["replaced"][0]
    assert [(a["pin"], a["with"], a["new_pin"]) for a in entry["absorbed_old_pins"]] == [
        ("2", "1", "2"), ("3", "1", "2"), ("6", "5", "3"), ("7", "5", "3"), ("8", "5", "3")]
    assert entry["unmapped_old_pins"] == [] and result["unmapped_wired_pins"] == []


@pytest.mark.parametrize("pin_map", [{"1": "3", "4": "1", "5": "2"}, {**dict.fromkeys("123", "3"), "4": "1", **dict.fromkeys("5678", "2")}])
def test_a_map_that_swaps_source_and_drain_is_refused(fet, pin_map):
    before = _bytes(fet)
    result = _swap(fet, pin_map, dry_run=False)
    assert result["ok"] is False and result["code"] == "connectivity_changed", result
    assert {"pin_moved", "split"} <= _types(result)  # by the geometry and by the netlist, each on its own
    assert _bytes(fet) == before


def test_a_map_that_sends_gate_and_source_to_one_pin_is_refused_with_the_nets(fet):
    before = _bytes(fet)
    result = _swap(fet, {**_FULL, "4": "2"}, dry_run=False, allow_connectivity_change=True)
    assert result["ok"] is False and result["code"] == "invalid_pin_map", result
    assert "1 (/SRC)" in result["reason"] and "4 (/GATE)" in result["reason"], result["reason"]
    assert _bytes(fet) == before


def test_a_wired_pin_that_is_really_lost_is_refused(fet):
    """The gate is in no map and lies on no mapped pin, so it is not absorbed; allowed, it is reported as lost."""
    result = _swap(fet, {"1": "2", "5": "3"})
    assert result["code"] == "pin_unmapped" and [u["pin"] for u in result["unmapped"]] == ["4"], result
    allowed = _swap(fet, {"1": "2", "5": "3"}, allow_connectivity_change=True)
    lost = [c for c in allowed["connectivity"]["changes"]["items"] if c["type"] == "pin_lost"]
    assert [c["net"] for c in lost] == ["/GATE"] and "Q1.4 (old symbol)" in lost[0]["pins"], allowed["connectivity"]


def test_a_dropped_pin_is_never_compared_with_the_new_pin_of_its_number(fet):
    """The source stack is in no map: its pins 1 to 3 are lost, although the new symbol has a 1, a 2 and a 3."""
    allowed = _swap(fet, {"4": "1", "5": "3", "6": "2"}, allow_connectivity_change=True)
    items = allowed["connectivity"]["changes"]["items"]
    lost = [c for c in items if c["type"] == "pin_lost"]
    assert [c["net"] for c in lost] == ["/SRC"], items
    assert {f"Q1.{n} (old symbol)" for n in "123"} <= set(lost[0]["pins"]), items


def test_pins_whose_net_cannot_be_told_are_refused(fet):
    """A part kept off the board is in no netlist, so nothing shows that its pins share a net."""
    root = write_layer.load(fet)
    node = next(s for s in root.find_children("symbol") if sheet_editing._ref(s) == "Q1")
    write_layer.set_symbol(node.find_children("on_board")[0], 0, "no")
    write_layer.save(root, fet)
    many = _swap(fet, _FULL, allow_connectivity_change=True)
    assert many["code"] == "invalid_pin_map" and "cannot be told" in many["reason"], many
    assert _swap(fet, _ONE_PER_STACK)["code"] == "pin_unmapped"


def test_a_stack_is_absorbed_in_one_of_two_parts_with_the_same_reference(fet):
    """The nets are then read from copies in which every part has a reference of its own (issue 567)."""
    assert _tools()["add_symbols"](str(fet), [{"lib_id": "Device:R", "x": 127, "y": 50.8, "ref": "R9", "value": "1k"}])["status"] == "ok"
    root = write_layer.load(fet)
    node = next(s for s in root.find_children("symbol") if sheet_editing._ref(s) == "R9")
    _rename(node, "Q1")
    write_layer.save(root, fet)
    uid = next(sheet_editing._uuid(s) for s in root.find_children("symbol") if s.find_children("lib_id")[0].get_string(0) == _OLD)

    def swap(pin_map):
        return _tools()["replace_symbols"](str(fet), [{"uuid": uid, "lib_id": _NEW, "pin_map": pin_map}], dry_run=True, detail=True)

    good = swap(_ONE_PER_STACK)
    assert good["ok"] is True and good["connectivity"]["changed"] is False, good
    bad = swap({**_FULL, "4": "2"})
    assert bad["code"] == "invalid_pin_map" and "4 (/GATE)" in bad["reason"], bad


def test_nets_that_cannot_be_told_apart_refuse_a_joining_map_whatever_is_allowed(fet):
    """An unannotated part, and a net name that may depend on a reference: the renamed copies prove nothing (issue 567)."""
    assert _tools()["add_labels"](str(fet), [{"kind": "label", "x": 76.2, "y": 60.96, "text": "${R1:VALUE}", "snap": False}])["status"] == "ok"
    root = write_layer.load(fet)
    node = next(s for s in root.find_children("symbol") if sheet_editing._ref(s) == "Q1")
    _rename(node, "Q?")
    write_layer.save(root, fet)
    spec = {"reference": "Q?"}

    def swap(pin_map, allow):
        return _tools()["replace_symbols"](str(fet), [{**spec, "lib_id": _NEW, "pin_map": pin_map}], dry_run=True, allow_connectivity_change=allow, detail=True)

    assert [swap(_FULL, allow)["code"] for allow in (False, True)] == ["connectivity_unverifiable"] * 2
    assert swap(_ONE_PER_STACK, False)["code"] == "pin_unmapped"  # nothing is absorbed on nets nobody can tell


_A, _B, _C = (0, 3.81, 270), (0, -3.81, 90), (5.08, 0, 180)
_STACKED = [*(_pin(n, "S", *_A) for n in "123"), _pin("4", "G", *_B), *(_pin(n, "D", *_C) for n in "56")]
_BRACKETED = [_pin("[1-3]", "S", *_A), _pin("4", "G", *_B), _pin("[5,6]", "D", *_C)]
_THREE = [_pin("1", "G", *_B), _pin("2", "S", *_A), _pin("3", "D", *_C)]
_ELSEWHERE = {
    "Side": [[_pin("1", "S", *_A), _pin("2", "S", 2.54, 3.81, 270), _pin("3", "S", 5.08, 3.81, 270), _pin("4", "G", *_B),
              _pin("5", "D", *_C), _pin("6", "D", 5.08, -3.81, 90)]],
    "Brackets": [[_pin("1", "S", *_A), _pin("[2,3]", "S", 2.54, 3.81, 270), *_STACKED[3:]]],
    "TwoUnits": [[_pin("1", "S", *_A), *_STACKED[3:]], [_pin("2", "S", *_A), _pin("3", "S", *_A)]],
}


@pytest.fixture(scope="module")
def used_twice(tmp_path_factory) -> Path:
    """The sheet sub.kicad_sch, used twice, with U1 (the stacks 1 to 3 on SRC and 5, 6 on DRN, 4 on GATE) from a project library,
    and U2, the same part with its stacks written [1-3] and [5,6]."""
    from tests.test_sheet_authoring import _use_a_second_time

    folder = tmp_path_factory.mktemp("elsewhere") / "proj"
    root = Path(project_toolset._project_create(str(folder), "demo")["schematic_path"])
    lib = folder / "lib" / "parts.kicad_sym"
    lib.parent.mkdir()
    symbols = " ".join(_symbol(name, units) for name, units in {"Stacked": [_STACKED], "Bracketed": [_BRACKETED], "Three": [_THREE], **_ELSEWHERE}.items())
    write_layer.save(parse_string(f'(kicad_symbol_lib (version 20251024) (generator "test") (generator_version "10.0") {symbols})'), lib)
    assert _tools(library_toolset)["register_library_asset"](str(folder), symbol_lib_path=str(lib))["symbol"]["status"] == "ok"
    assert sheet_authoring.create_sheets(str(root), [{"file": "sub.kicad_sch"}])["status"] == "ok"
    spec = {"file": "sub.kicad_sch", "name": "A", "x": 101.6, "y": 50.8, "pins": [{"name": "A", "direction": "input"}]}
    assert sheet_authoring.add_sheet_symbols(str(root), [spec])["status"] == "ok"
    _use_a_second_time(root, "A2")
    sub, tools = folder / "sub.kicad_sch", _tools()
    assert tools["add_symbols"](str(sub), [{"lib_id": "parts:Stacked", "x": 50.8, "y": 50.8, "ref": "U1"},
                                             {"lib_id": "parts:Bracketed", "x": 101.6, "y": 50.8, "ref": "U2"}])["status"] == "ok"
    points = [(50.8, 46.99, "SRC"), (50.8, 54.61, "GATE"), (55.88, 50.8, "DRN")]
    assert tools["add_labels"](str(sub), [{"kind": "label", "x": x + dx, "y": y, "text": t, "snap": False, "stub": False} for dx in (0, 50.8) for x, y, t in points])["status"] == "ok"
    return sub


@pytest.mark.parametrize(("symbol", "pin_map", "code"), [
    ("Side", {"1": "1", "4": "4", "5": "5"}, "connectivity_changed"), ("Brackets", {}, "pin_unmapped"), ("TwoUnits", {}, "pin_unmapped")])
def test_a_stacked_pin_that_the_new_symbol_draws_elsewhere_is_refused(used_twice, symbol, pin_map, code):
    """The new pins 2 and 3 are open (or in a unit nobody placed), so their pads lose the net (review of issue 621)."""
    before = _bytes(used_twice)
    result = _tools()["replace_symbols"](str(used_twice), [{"reference": "U1", "lib_id": f"parts:{symbol}", "pin_map": pin_map}], dry_run=True, detail=True)
    assert result["ok"] is False and result["code"] == code, result
    assert _bytes(used_twice) == before


@pytest.mark.parametrize(("reference", "pin_map"), [
    ("U1", {"1": "1", "2": "1", "3": "1", "4": "4", "5": "5", "6": "5"}), ("U2", {"[1-3]": "1", "4": "4", "[5,6]": "5"})])
def test_a_joining_map_reports_the_pins_that_are_not_joined(used_twice, reference, pin_map):
    before = _bytes(used_twice)
    result = _tools()["replace_symbols"](str(used_twice), [{"reference": reference, "lib_id": "parts:Side", "pin_map": pin_map}], dry_run=True, detail=True)
    assert result["ok"] is False and result["code"] == "connectivity_changed", result
    assert {c["pin"] for c in result["connectivity"]["changes"]["items"] if c["type"] == "pin_not_joined"} == {"2", "3", "6"}, result
    assert _bytes(used_twice) == before


def test_a_pin_that_is_not_joined_but_attached_is_not_called_open(used_twice, tmp_path):
    """Labels on the points of the new pins 2, 3 and 6 put them on the nets of their stacks: still refused, never called open."""
    copy_fixture(used_twice.parent, tmp_path / "proj")
    sub = tmp_path / "proj" / used_twice.name
    points = [(53.34, 46.99, "SRC"), (55.88, 46.99, "SRC"), (55.88, 54.61, "DRN")]
    assert _tools()["add_labels"](str(sub), [{"kind": "label", "x": x, "y": y, "text": t, "snap": False} for x, y, t in points])["status"] == "ok"
    pin_map = {"1": "1", "2": "1", "3": "1", "4": "4", "5": "5", "6": "5"}
    result = _tools()["replace_symbols"](str(sub), [{"reference": "U1", "lib_id": "parts:Side", "pin_map": pin_map}], dry_run=True, detail=True)
    assert result["code"] == "connectivity_changed", result
    items = result["connectivity"]["changes"]["items"]
    assert {c["pin"] for c in items if c["type"] == "pin_not_joined"} == {c["pin"] for c in items if c["type"] == "new_pin_attached"} == {"2", "3", "6"}, items
    assert "open" not in str(items), items


def test_a_bracketed_stack_goes_to_one_pin(used_twice):
    result = _tools()["replace_symbols"](str(used_twice), [{"reference": "U2", "lib_id": "parts:Three", "pin_map": {"[1-3]": "2", "4": "1", "[5,6]": "3"}}], dry_run=True, detail=True)
    assert result["ok"] is True and result["connectivity"]["changed"] is False, result


def test_a_stack_is_absorbed_on_a_sheet_used_twice(used_twice):
    def swap(pin_map):
        return _tools()["replace_symbols"](str(used_twice), [{"reference": "U1", "lib_id": _NEW, "pin_map": pin_map}], dry_run=True, allow_connectivity_change=True, detail=True)

    items = swap({"1": "2", "4": "1", "5": "3"})
    assert [a["pin"] for a in items["would_replace"][0]["absorbed_old_pins"]] == ["2", "3", "6"], items
    assert "/A/SRC" in (reason := swap({"1": "2", "2": "2", "4": "2"})["reason"]) and "/A2/GATE" in reason, reason


@pytest.mark.parametrize("take", [False, True])
def test_the_filled_fields_that_kept_the_old_parts_text_are_listed(fet, take):
    result = _swap(fet, _ONE_PER_STACK, spec={"library_fields": take})
    entry = result["would_replace"][0]
    kept = entry["fields_kept"]
    assert kept["Value"] == "IRF8721PBF-1" and kept["LCSC"] == "C1" and kept["MPN"] == "OLDPART", entry
    assert "Reference" not in kept and "" not in kept.values()
    assert ("Description" in kept) is not take and not kept.keys() & entry["library_fields_taken"].keys(), entry


# --------------------------------------------------------------------------- the rules on their own, without kicad-cli


def _p(number: str, x: float, y: float) -> dict:
    return {"number": number, "name": "", "x": x, "y": y}


_STACK = [_p("1", 0, 0), _p("2", 0, 0), _p("3", 0, 0), _p("4", 5, 0)]


@pytest.mark.parametrize(("nets", "at", "taken"), [
    ({"A": "12"}, (0, 0), True), ({"A": "1", "B": "2"}, (0, 0), False), ({"A": "12"}, (0, 1.27), False), ({"A": "1"}, (0, 0), False)])
def test_only_the_same_point_and_the_same_known_net_absorb(monkeypatch, nets, at, taken):
    told = sheet_editing.Told([{name: frozenset(("Q1", p) for p in pins) for name, pins in nets.items()}])
    monkeypatch.setattr(sheet_editing.Told, "refs", lambda self, node, side=0: ["Q1"])
    sheet = type("S", (), {"told_before": staticmethod(lambda: told)})()
    absorbed, left = sheet_editing._absorb(sheet, None, [(_p("1", 0, 0), _p("9", 0, 0))], [_p("2", *at)], [_p("9", 0, 0)], set())
    assert (len(absorbed), len(left)) == ((1, 0) if taken else (0, 1))


@pytest.mark.parametrize(("new", "other_units", "taken"), [
    ([_p("1", 0, 0)], set(), True), ([_p("1", 0, 0), _p("2", 0, 9)], set(), False), ([_p("1", 0, 0), _p("[2,3]", 0, 9)], set(), False),
    ([_p("1", 0, 0), _p("2", 0, 0)], set(), True), ([_p("1", 0, 0)], {"2"}, False)])
def test_a_pin_whose_number_the_new_symbol_draws_elsewhere_is_not_absorbed(monkeypatch, new, other_units, taken):
    told = sheet_editing.Told([{"A": frozenset({("Q1", "1"), ("Q1", "2")})}])
    monkeypatch.setattr(sheet_editing.Told, "refs", lambda self, node, side=0: ["Q1"])
    sheet = type("S", (), {"told_before": staticmethod(lambda: told)})()
    absorbed, _left = sheet_editing._absorb(sheet, None, [(_p("1", 0, 0), new[0])], [_p("2", 0, 0)], new, other_units)
    assert bool(absorbed) is taken


def test_the_pins_a_joining_map_does_not_join():
    def left(pairs, new, other_units=frozenset()):
        return [number for number, _pin in sheet_editing._not_joined(pairs, [], new, set(other_units))]

    one, two, three = _p("1", 0, 0), _p("2", 0, 9), _p("3", 0, 0)
    assert left([(_STACK[0], one), (_STACK[1], one)], [one, two, three]) == ["2"]
    assert left([(_STACK[0], one), (_STACK[1], one), (_STACK[3], two)], [one, two]) == []  # an old pin goes to the new pin 2
    assert left([(_STACK[0], one), (_STACK[1], one)], [one], {"2"}) == ["2"]
    assert left([(_STACK[0], two)], [one, two]) == []  # a plain renumbering joins nothing


def test_a_number_drawn_twice_that_keeps_its_number_is_left_to_the_netlists():
    """No net is read (the sheet is None) and nothing is renamed: the comparison itself sees both pins on both sides."""
    twice, new = [_p("7", 0, 0), _p("7", 0, 9)], _p("7", 0, 0)
    sheet_editing._check_joined_pins(None, None, [(o, new) for o in twice], "T")
    assert sheet_editing._new_numbers([(twice[0], new)], [], [twice[1]], [new]) == {}


def test_every_use_of_the_sheet_must_have_the_pins_on_one_net():
    assert sheet_editing._one_net([[{"A"}, {"B"}], [{"A"}, {"B"}]]) is True
    assert sheet_editing._one_net([[{"A"}, {"B"}], [{"A"}, {"C"}]]) is False


def test_the_numbers_of_the_comparison():
    """A dropped pin is None even when the new symbol has its number; the other notation of the same stack is no drop."""
    new = [_p("2", 0, 0), _p("4", 9, 9)]
    assert sheet_editing._new_numbers([(_STACK[0], new[0])], [(_STACK[1], _STACK[0], new[0])], [_STACK[3]], new) == {"1": "2", "2": "2", "4": None}
    assert sheet_editing._new_numbers([], [], [_p("[1-3]", 0, 0)], _STACK) == {}
    assert sheet_editing._new_numbers([], [], _STACK, [_p("[1-3]", 0, 0)]) == {"4": None}
    assert sheet_editing._new_numbers([(_p("[1-3]", 0, 0), new[0])], [], [], new) == {"1": "2", "2": "2", "3": "2"}
