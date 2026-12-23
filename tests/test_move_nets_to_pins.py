"""move_nets_to_pins (GitHub issue 546), with real kicad-cli.

Every success is checked against kicad-cli's own netlist and ERC of the written sheet, never against what the
tool returned; every refusal compares the file bytes before and after. Each self-check has a test that breaks
the write and sees it fire.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp

from boardproof import kicad_cli, net_moves, no_connects, sheet_authoring, sheet_editing as se, write_layer
from boardproof.toolsets import project as project_toolset
from tests._fixture_copy import copy_fixture
from tests.test_sheet_editing import _bytes, _nets, _nodes, _tools

# J2 is a 2x4 header: odd pins leave to the left, even pins to the right


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture
def tools() -> dict:
    return _tools()


@pytest.fixture
def no_erc(monkeypatch) -> None:
    """For tests about geometry and nets: leave out the tool's ERC step (seconds per run). The tests of the ERC step, of the
    markers and of the plain move, and the one on a child sheet, run it for real."""
    monkeypatch.setattr(net_moves, "_erc", lambda *a: ({}, True))


def _ok(result: dict) -> dict:
    assert result.get("status") == "ok", result
    return result


def _pins(sch: Path, tools, ref: str) -> dict[str, tuple[float, float]]:
    return {p["number"]: (p["x"], p["y"]) for p in tools["get_symbol_pins"](str(sch), [ref])["symbols"][0]["pins"]}


def _erc(sch: Path, tmp_path: Path) -> Counter:
    copy = tmp_path / f"erc{len(list(tmp_path.glob('erc*')))}"
    copy_fixture(sch.parent, copy)
    out: Counter = Counter()
    for (kind, _severity), n in sheet_authoring.erc_census(copy / sch.name).items():
        out[kind] += n
    return out


def _stub(sch: Path, tools, ref: str, pin: str, net: str, dx: float, dy: float = 0.0, kind: str = "label") -> None:
    x, y = _pins(sch, tools, ref)[pin]
    _ok(tools["add_wires"](str(sch), [{"p1": [x, y], "p2": [x + dx, y + dy], "route": "direct", "snap": False}]))
    _ok(tools["add_labels"](str(sch), [{"kind": kind, "x": x + dx, "y": y + dy, "text": net, "snap": False}]))


def _label(sch: Path, tools, x: float, y: float, text: str, kind: str = "label") -> None:
    _ok(tools["add_labels"](str(sch), [{"kind": kind, "x": x, "y": y, "text": text, "snap": False, **({"stub": False} if kind in ("label", "global", "hier") else {})}]))


def _wire(sch: Path, tools, a, b) -> None:
    _ok(tools["add_wires"](str(sch), [{"p1": list(a), "p2": list(b), "route": "direct", "snap": False}]))


def _markers(sch: Path) -> list[tuple[float, float]]:
    return sorted(se._at(n)[:2] for n in _nodes(sch, "no_connect"))


def _refused(sch: Path, tools, items, code: str, **kwargs) -> dict:
    before = _bytes(sch)
    result = tools["move_nets_to_pins"](str(sch), items, **kwargs)
    assert result["ok"] is False and result["code"] == code, result
    assert _bytes(sch) == before
    return result


def _j2(**nets) -> list[dict]:
    return [{"reference": "J2", "nets": nets}]


@pytest.fixture(scope="module")
def _board_template(tmp_path_factory) -> Path:
    """J2 (2x4) with A on pin 1 and B on pin 3 (stubs to the left), C as a bare label on pin 2; R1 carries A and B on, so
    those nets have a second pin. The other pins of J2 have no-connect markers."""
    tools = _tools()
    sch = Path(project_toolset._project_create(str(tmp_path_factory.mktemp("mv") / "proj"), "mv")["schematic_path"])
    _ok(tools["add_symbols"](str(sch), [
        {"lib_id": "Connector_Generic:Conn_02x04_Odd_Even", "x": 101.6, "y": 63.5, "ref": "J2", "value": "Conn"},
        {"lib_id": "Device:R", "x": 50.8, "y": 63.5, "ref": "R1", "value": "10k"},
    ]))
    _stub(sch, tools, "J2", "1", "A", -5.08)
    _stub(sch, tools, "J2", "3", "B", -7.62)
    _label(sch, tools, *_pins(sch, tools, "J2")["2"], "C")
    r1 = _pins(sch, tools, "R1")
    _label(sch, tools, *r1["1"], "A")
    _label(sch, tools, *r1["2"], "B")
    _ok(tools["add_no_connects"](str(sch), [{"references": ["J2"]}]))
    return sch


@pytest.fixture
def board(_board_template, tmp_path) -> Path:
    """A copy of the board (built once per worker: each build runs kicad-cli many times)."""
    copy_fixture(_board_template.parent, tmp_path / "proj")
    return tmp_path / "proj" / _board_template.name


def test_the_fixture_is_what_the_tests_assume(board, tmp_path):
    nets = _nets(board)
    assert nets["/A"] == {("J2", "1"), ("R1", "1")} and nets["/B"] == {("J2", "3"), ("R1", "2")} and nets["/C"] == {("J2", "2")}
    assert len(_markers(board)) == 5 and _erc(board, tmp_path)["pin_not_connected"] == 0


# --------------------------------------------------------------------------- moves


def test_nets_move_with_stub_label_and_marker(board, tools, tmp_path):
    pins, erc = _pins(board, tools, "J2"), _erc(board, tmp_path)
    uuids = {t: sorted(se._uuid(n) for n in _nodes(board, t)) for t in ("wire", "label", "no_connect")}
    result = tools["move_nets_to_pins"](str(board), _j2(A="5", B="7"))
    assert result["ok"] is True and result["written"] is True and result["count"] == 2, result
    nets = _nets(board)
    assert nets["/A"] == {("J2", "5"), ("R1", "1")} and nets["/B"] == {("J2", "7"), ("R1", "2")} and nets["/C"] == {("J2", "2")}
    assert _markers(board) == sorted(pins[n] for n in ("1", "3", "4", "6", "8"))
    assert {t: sorted(se._uuid(n) for n in _nodes(board, t)) for t in uuids} == uuids  # moved, not redrawn
    assert _erc(board, tmp_path) == erc
    assert [e["marker"] for e in result["freed_pins"]] == ["moved", "moved"]
    assert result["connectivity"]["changes"]["items"] == [
        {"type": "moved", "net": "/A", "from": "J2.1", "to": "J2.5"}, {"type": "moved", "net": "/B", "from": "J2.3", "to": "J2.7"}]
    ends = [se._wire_ends(w) for w in _nodes(board, "wire")]
    x, y = pins["5"]
    assert [(x, y), (x - 5.08, y)] in ends


def test_a_swap_and_a_ring_need_no_spare_pin(board, tools, tmp_path, no_erc):
    markers = _markers(board)
    result = tools["move_nets_to_pins"](str(board), _j2(A="3", B="2", C="1"))
    assert result["ok"] is True and result["freed_pins"] == [], result
    nets = _nets(board)
    assert nets["/A"] == {("J2", "3"), ("R1", "1")} and nets["/B"] == {("J2", "2"), ("R1", "2")} and nets["/C"] == {("J2", "1")}
    assert _markers(board) == markers
    swap = tools["move_nets_to_pins"](str(board), _j2(A="2", B="3"))
    assert swap["ok"] is True, swap
    assert _nets(board)["/A"] == {("J2", "2"), ("R1", "1")} and _nets(board)["/B"] == {("J2", "3"), ("R1", "2")}


def test_a_stub_turns_when_the_new_pin_faces_the_other_way(board, tools, no_erc):
    pins = _pins(board, tools, "J2")
    result = tools["move_nets_to_pins"](str(board), _j2(A="4"))
    assert result["ok"] is True and result["moved"][0]["turned"] == 180, result
    x, y = pins["4"]
    assert [(x, y), (x + 5.08, y)] in [se._wire_ends(w) for w in _nodes(board, "wire")]
    assert _nets(board)["/A"] == {("J2", "4"), ("R1", "1")}


@pytest.mark.parametrize("rotation,mirror", [(0, ""), (90, ""), (180, ""), (270, ""), (90, "x"), (0, "y")])
def test_turned_labels_are_stored_as_kicad_stores_them(tmp_path, tools, no_erc, rotation, mirror):
    """The 4-sided part: one global label goes round all sides, on a part in every orientation. The label must read away from
    the pin, with the justification KiCad pairs with its angle (0 and 90 left, 180 and 270 right: measured on the demos)."""
    sch = Path(project_toolset._project_create(str(tmp_path / "proj"), "q")["schematic_path"])
    _ok(tools["add_symbols"](str(sch), [{"lib_id": "MCU_ST_STM32G4:STM32G431C6Ux", "x": 152.4, "y": 101.6, "ref": "U1", "value": "MCU",
                                         "rotation": rotation, "mirror": mirror}]))
    root = write_layer.load(sch)
    node = next(s for s in se._kids(root, "symbol") if se._ref(s) == "U1")
    pins = [p for p in se.pin_positions(root, node, with_type=True, with_exit=True, with_hidden=True) if not p["hidden"]]
    count = Counter((p["x"], p["y"]) for p in pins)
    side: dict[tuple, dict] = {}
    for p in pins:
        if p["type"] == "bidirectional" and count[(p["x"], p["y"])] == 1:
            side.setdefault(tuple(p["exit"]), p)
    assert len(side) >= 2, side
    angle = {(1, 0): 0, (0, -1): 90, (-1, 0): 180, (0, 1): 270}
    start, *rest = side.values()
    _stub(sch, tools, "U1", start["number"], "SIG", start["exit"][0] * 5.08, start["exit"][1] * 5.08, kind="global")
    a = angle[tuple(start["exit"])]
    _ok(tools["move_labels"](str(sch), [{"texts": ["SIG"], "angle": a, "justify": "left" if a < 180 else "right"}]))
    for pin in [*rest, start]:
        result = tools["move_nets_to_pins"](str(sch), [{"reference": "U1", "nets": {"SIG": pin["number"]}}])
        assert result["ok"] is True, result
        (label,) = _nodes(sch, "global_label")
        ex, ey = pin["exit"]
        assert se._at(label) == (pytest.approx(pin["x"] + 5.08 * ex), pytest.approx(pin["y"] + 5.08 * ey), angle[(ex, ey)])
        assert se._raw_justify(label) == ["left" if angle[(ex, ey)] < 180 else "right"]
        for prop in se._kids(label, "property"):
            px, py, pa = se._at(prop)
            assert pa in (0, 90) and (px - pin["x"]) * ex + (py - pin["y"]) * ey >= 5.08 - 1e-6
        assert _nets(sch)["SIG"] == {("U1", pin["number"])}


def test_the_field_text_of_a_label_turns_with_it(board, tools, no_erc):
    """KiCad keeps a field text at 0 or 90, so on a turn by 180 it changes sides by its justification (as in the demos)."""
    x, y = _pins(board, tools, "J2")["1"]
    field = SExp.list("property", write_layer.string("Netclass"), write_layer.string("Fast"), SExp.list("at", _n(x - 7.62), _n(y), _n(0)),
                      sheet_authoring._effects("right"))
    _edit(board, lambda root: next(n for n in se._kids(root, "label") if n.get_string(0) == "A" and se._at(n)[0] == x - 5.08).children.append(field))
    result = tools["move_nets_to_pins"](str(board), _j2(A="4"))
    assert result["ok"] is True, result
    nx, ny = _pins(board, tools, "J2")["4"]
    (now,) = [f for n in _nodes(board, "label") for f in se._kids(n, "property")]
    assert se._at(now) == (pytest.approx(nx + 7.62), pytest.approx(ny), 0) and se._raw_justify(now) == ["left"]


def test_a_freed_pin_without_a_marker_gets_one(board, tools, tmp_path):
    pins = _pins(board, tools, "J2")
    _ok(tools["delete_no_connects"](str(board), [{"references": ["J2"], "pins": ["5"]}]))
    assert _erc(board, tmp_path)["pin_not_connected"] == 1
    result = tools["move_nets_to_pins"](str(board), _j2(A="5"))
    assert result["ok"] is True and result["freed_pins"][0]["marker"] == "added", result
    assert _markers(board) == sorted(pins[n] for n in ("1", "4", "6", "7", "8"))
    assert _erc(board, tmp_path)["pin_not_connected"] == 0


def test_a_chain_moves_the_marker_of_its_end_to_its_start(board, tools):
    """A goes to B's pin and B to a marked pin: the marker lands on A's old pin, which is not B's."""
    pins = _pins(board, tools, "J2")
    result = tools["move_nets_to_pins"](str(board), _j2(A="3", B="5"))
    assert result["ok"] is True and [(e["pin"], e["marker"]) for e in result["freed_pins"]] == [("1", "moved")], result
    assert _markers(board) == sorted(pins[n] for n in ("1", "4", "6", "7", "8"))


def test_the_netlist_name_and_from_pin_pick_the_net(board, tools, no_erc):
    result = tools["move_nets_to_pins"](str(board), [{"reference": "J2", "nets": {"/A": {"pin": "5", "from_pin": "1"}, "/B": "7"}}])
    assert result["ok"] is True, result
    assert _nets(board)["/A"] == {("J2", "5"), ("R1", "1")} and _nets(board)["/B"] == {("J2", "7"), ("R1", "2")}


def test_from_pin_moves_one_of_two_pins_of_a_net(tmp_path, board, tools, no_erc):
    _ok(tools["delete_no_connects"](str(board), [{"references": ["J2"], "pins": ["8"]}]))
    _label(board, tools, *_pins(board, tools, "J2")["8"], "A")
    assert _refused(board, tools, _j2(A="5"), "net_on_several_pins")["pins"] == ["1", "8"]
    _refused(board, tools, _j2(A={"pin": "5", "from_pin": "3"}), "net_not_on_pin")
    result = tools["move_nets_to_pins"](str(board), [{"reference": "J2", "nets": {"/A": {"pin": "5", "from_pin": "8"}}}])
    assert result["ok"] is True, result
    assert _nets(board)["/A"] == {("J2", "1"), ("J2", "5"), ("R1", "1")}


def test_already_there_writes_nothing(board, tools):
    before = _bytes(board)
    result = tools["move_nets_to_pins"](str(board), _j2(A="1"))
    assert result["ok"] is True and result["written"] is False and result["already_there"] == [{"reference": "J2", "net": "/A", "pin": "1"}], result
    assert _bytes(board) == before


def test_dry_run_checks_and_writes_nothing(board, tools):
    before = _bytes(board)
    result = tools["move_nets_to_pins"](str(board), _j2(A="5"), dry_run=True)
    assert result["ok"] is True and result["written"] is False and len(result["would_move"]) == 1 and "moved" not in result, result
    assert _bytes(board) == before


def test_alternate_functions_of_the_new_pin_are_listed(tmp_path, tools, no_erc):
    sch = Path(project_toolset._project_create(str(tmp_path / "proj"), "alt")["schematic_path"])
    _ok(tools["add_symbols"](str(sch), [{"lib_id": "MCU_ST_STM32G4:STM32G431C6Ux", "x": 152.4, "y": 101.6, "ref": "U1", "value": "MCU"}]))
    by_name = {p["name"]: p for p in tools["get_symbol_pins"](str(sch), ["U1"])["symbols"][0]["pins"]}
    _label(sch, tools, by_name["PA5"]["x"], by_name["PA5"]["y"], "SCK")
    result = tools["move_nets_to_pins"](str(sch), [{"reference": "U1", "nets": {"SCK": by_name["PB3"]["number"]}}])
    assert result["ok"] is True, result
    to = result["moved"][0]["to_pin"]
    assert to["name"] == "PB3" and to["selected_alternate"] is None
    assert {"SPI1_SCK"} <= {a["name"] for a in to["alternate_functions"]} and all(a["type"] for a in to["alternate_functions"])


def test_an_erc_type_that_grows_is_reported(tmp_path, tools):
    """An output driven onto a power output pin is a pin type conflict: the move stands, erc_grown says so."""
    sch = Path(project_toolset._project_create(str(tmp_path / "proj"), "erc")["schematic_path"])
    _ok(tools["add_symbols"](str(sch), [
        {"lib_id": "Regulator_Linear:AMS1117-3.3", "x": 101.6, "y": 63.5, "ref": "U1", "value": "REG"},
        {"lib_id": "Regulator_Linear:AMS1117-3.3", "x": 101.6, "y": 101.6, "ref": "U2", "value": "REG"}]))
    for ref, pin in (("U1", "3"), ("U2", "2")):
        _label(sch, tools, *_pins(sch, tools, ref)[pin], "N")
    before = _erc(sch, tmp_path)
    result = tools["move_nets_to_pins"](str(sch), [{"reference": "U1", "nets": {"N": "2"}}])
    assert result["ok"] is True, result
    grown = {k: n - before[k] for k, n in _erc(sch, tmp_path).items() if n > before[k]}
    assert grown and result["erc_grown"] == grown


# --------------------------------------------------------------------------- refusals


def test_a_new_pin_that_keeps_its_net_is_refused(board, tools):
    assert _refused(board, tools, _j2(A="3"), "target_pin_not_free")["net"] == "/B"


@pytest.mark.parametrize("items", [
    None, [], [{}], ["A"], [{"reference": "J2"}], [{"reference": "", "nets": {"A": "5"}}], [{"reference": "J2", "nets": {}}], [{"reference": "J2", "nets": {"A": 5}}],
    [{"reference": "J2", "nets": {"A": ""}}], [{"reference": "J2", "nets": {"A": {"from_pin": "1"}}}], [{"reference": "J2", "nets": {"A": {"pin": "5", "x": "1"}}}],
    [{"reference": "J2", "nets": {"": "5"}}], [{"reference": "J2", "nets": {"A": "5", "B": "5"}}], [{"reference": "J2", "nets": {"A": "5", "/A": "7"}}],
    [{"reference": "J2", "nets": {"A": "5"}, "extra": 1}]])
def test_a_malformed_request_is_refused(board, tools, items):
    _refused(board, tools, items, "invalid_spec")


@pytest.mark.parametrize("ref,nets,code", [
    ("J9", {"A": "5"}, "not_found"), ("J*", {"A": "5"}, "not_found"), ("J2", {"A": "99"}, "not_found"), ("J2", {"NOPE": "5"}, "net_not_on_part"),
    ("#PWR01", {"A": "5"}, "power_symbol_pin")])
def test_unknown_names_are_refused(board, tools, ref, nets, code):
    _refused(board, tools, [{"reference": ref, "nets": nets}], code)


def test_a_wire_to_another_part_is_no_stub(board, tools):
    pins, r1 = _pins(board, tools, "J2"), _pins(board, tools, "R1")
    x, y = pins["1"]
    _wire(board, tools, (x - 5.08, y), (r1["1"][0], y))
    _wire(board, tools, (r1["1"][0], y), r1["1"])
    result = _refused(board, tools, _j2(A="5"), "stub_not_free")
    assert any("R1.1" in t for t in result["touches"]), result


def test_a_junction_on_the_stub_is_refused(board, tools):
    x, y = _pins(board, tools, "J2")["1"]
    _ok(tools["add_junctions"](str(board), [[x - 2.54, y]]))
    assert "junction" in _refused(board, tools, _j2(A="5"), "stub_not_free")["touches"][0]


def test_a_foreign_wire_end_on_the_stub_is_refused(board, tools):
    x, y = _pins(board, tools, "J2")["1"]
    _wire(board, tools, (x - 2.54, y), (x - 2.54, y - 5.08))
    assert "wire" in _refused(board, tools, _j2(A="5"), "stub_not_free")["touches"][0]


def test_a_power_symbol_on_the_stub_is_refused(board, tools):
    x, y = _pins(board, tools, "J2")["1"]
    _ok(tools["add_symbols"](str(board), [{"lib_id": "power:GND", "x": x - 5.08, "y": y, "ref": "#PWR01", "value": "GND"}]))
    assert "#PWR01" in _refused(board, tools, [{"reference": "J2", "nets": {"A": {"pin": "5", "from_pin": "1"}}}], "stub_not_free")["touches"][0]


def test_a_wire_without_a_label_is_refused(board, tools):
    pins = _pins(board, tools, "J2")
    _ok(tools["delete_labels"](str(board), [{"region": [pins["1"][0] - 6, pins["1"][1] - 0.1, pins["1"][0], pins["1"][1] + 0.1]}], allow_connectivity_change=True))
    net = next(n for n, nodes in _nets(board).items() if ("J2", "1") in nodes)
    _refused(board, tools, [{"reference": "J2", "nets": {net: "5"}}], "net_has_no_label")


@pytest.mark.parametrize("thing", ["wire_end", "wire_body", "label", "pin", "junction", "marker"])
def test_an_occupied_place_at_the_new_pin_is_refused(board, tools, thing):
    x, y = _pins(board, tools, "J2")["5"]
    if thing == "wire_end":
        _wire(board, tools, (x - 5.08, y), (x - 5.08, y + 20.32))
    elif thing == "wire_body":
        _wire(board, tools, (x - 5.08, y - 1.27), (x - 5.08, y + 20.32))
    elif thing == "label":
        _label(board, tools, x - 2.54, y, "OTHER")
    elif thing == "junction":
        _ok(tools["add_junctions"](str(board), [[x - 2.54, y]]))
    elif thing == "marker":
        _label(board, tools, x - 2.54, y, "", kind="no_connect")
    else:
        _ok(tools["add_symbols"](str(board), [{"lib_id": "Device:R", "x": x - 2.54, "y": y + 3.81, "ref": "R7", "value": "1k"}]))
    assert _refused(board, tools, _j2(A="5"), "target_place_not_free")["touches"]


def test_two_moved_stubs_that_meet_are_refused(board, tools):
    """B's wire turns down and back; one pin lower it would end on the end of A's stub at pin 7."""
    x, y = _pins(board, tools, "J2")["3"]
    _wire(board, tools, (x - 7.62, y), (x - 7.62, y + 2.54))
    _wire(board, tools, (x - 7.62, y + 2.54), (x - 5.08, y + 2.54))
    _refused(board, tools, _j2(A="7", B="5"), "target_place_not_free")


def test_a_shared_reference_is_refused(board, tools):
    """Two units of one part, and a duplicate reference: the netlist cannot tell the symbols apart (issue 514)."""
    _ok(tools["add_symbols"](str(board), [{"lib_id": "Amplifier_Operational:LM324", "x": 152.4, "y": 63.5 + 25.4 * k, "ref": "U1", "value": "LM324", "unit": k + 1}
                                          for k in range(2)]))
    _label(board, tools, *_unit_pin(board, "U1", 1, "3"), "INP")
    _refused(board, tools, [{"reference": "U1", "nets": {"INP": "2"}}], "reference_shared")


def _unit_pin(sch: Path, ref: str, unit: int, number: str) -> tuple[float, float]:
    root = write_layer.load(sch)
    node = next(s for s in se._kids(root, "symbol") if se._ref(s) == ref and se._unit(s) == unit)
    return next((p["x"], p["y"]) for p in se.pin_positions(root, node) if p["number"] == number)


def _part_sheet(tmp_path, tools, lib_id: str) -> tuple[Path, list[dict]]:
    sch = Path(project_toolset._project_create(str(tmp_path / "proj2"), "part")["schematic_path"])
    _ok(tools["add_symbols"](str(sch), [{"lib_id": lib_id, "x": 152.4, "y": 101.6, "ref": "U1", "value": "U"}]))
    root = write_layer.load(sch)
    return sch, se.pin_positions(root, se._kids(root, "symbol")[0], with_type=True, with_hidden=True)


@pytest.mark.parametrize("lib_id,wanted,code", [
    ("74xx:74ALVC164245", lambda p: p["hidden"], "pin_hidden"),
    ("Interface:SLB9660xT", lambda p: p["type"] == "no_connect" and not p["hidden"], "target_pin_is_no_connect")])
def test_a_new_pin_that_takes_no_net_is_refused(tmp_path, tools, lib_id, wanted, code):
    sch, pins = _part_sheet(tmp_path, tools, lib_id)
    points = Counter((p["x"], p["y"]) for p in pins)
    source = next(p for p in pins if not p["hidden"] and p["type"] in ("input", "bidirectional") and points[(p["x"], p["y"])] == 1)
    _label(sch, tools, source["x"], source["y"], "NET")
    _refused(sch, tools, [{"reference": "U1", "nets": {"NET": next(p for p in pins if wanted(p))["number"]}}], code)


def _edit(sch: Path, change) -> None:
    """Change the sheet through the low-level tree and the write layer (what no tool of this project draws)."""
    root = write_layer.load(sch)
    change(root)
    write_layer.save(root, sch)


def _n(v: float):
    return write_layer.number(v)


def _pts(*points):
    return SExp.list("pts", *(SExp.list("xy", _n(x), _n(y)) for x, y in points))


@pytest.mark.parametrize("where", ["stub_not_free", "target_place_not_free"])
@pytest.mark.parametrize("kind", ["bus", "bus_entry", "bus_entry_far_end", "netclass_flag"])
def test_items_that_no_tool_draws_block_a_stub_too(board, tools, kind, where):
    x, y = _pins(board, tools, "J2")["1" if where == "stub_not_free" else "5"]
    x -= 2.54
    uid = sheet_authoring._uuid()
    node = {
        "bus": lambda: SExp.list("bus", _pts((x, y), (x, y - 1.27)), uid),
        "bus_entry": lambda: SExp.list("bus_entry", SExp.list("at", _n(x), _n(y)), SExp.list("size", _n(1.27), _n(-1.27)), uid),
        "bus_entry_far_end": lambda: SExp.list("bus_entry", SExp.list("at", _n(x - 1.27), _n(y - 1.27)), SExp.list("size", _n(1.27), _n(1.27)), uid),
        "netclass_flag": lambda: SExp.list("netclass_flag", write_layer.string(""), SExp.list("length", _n(2.54)), SExp.list("shape", write_layer.symbol("round")),
                                           SExp.list("at", _n(x), _n(y), _n(0)), uid),
    }[kind]()
    _edit(board, lambda root: root.children.append(node))
    assert kind.removesuffix("_far_end") in _refused(board, tools, _j2(A="5"), where)["touches"][0]


def test_a_rule_area_is_refused(board, tools):
    area = SExp.list("rule_area", SExp.list("polyline", _pts((10, 10), (20, 10), (20, 20), (10, 10)), sheet_authoring._uuid()))
    _edit(board, lambda root: root.children.append(area))
    assert "rule area" in _refused(board, tools, _j2(A="5"), "unsupported_item")["reason"]


def test_an_item_of_an_unknown_kind_is_refused(board, tools, monkeypatch):
    monkeypatch.setattr(net_moves, "_INERT", net_moves._INERT - {"paper"})
    assert "'paper'" in _refused(board, tools, _j2(A="5"), "unsupported_item")["reason"]


def test_a_symbol_without_its_library_symbol_is_refused(board, tools):
    def drop(root):
        table = se._kids(root, "lib_symbols")[0]
        se._remove(table, [e for e in se._kids(table, "symbol") if e.get_string(0) == "Device:R"])

    _edit(board, drop)
    assert "R1" in _refused(board, tools, _j2(A="5"), "no_library_symbol")["reason"]


def test_two_pins_with_one_number_are_refused(board, tools):
    def renumber(root):
        lib = se._lib_symbol(root, next(s for s in se._kids(root, "symbol") if se._ref(s) == "J2"))
        for sub in se._kids(lib, "symbol"):
            for pin in se._kids(sub, "pin"):
                if pin.find_children("number")[0].get_string(0) == "7":
                    write_layer.set_string(pin.find_children("number")[0], 0, "5")

    _edit(board, renumber)
    _refused(board, tools, _j2(A="5"), "pin_ambiguous")


def test_two_markers_on_the_new_pin_are_refused(board, tools):
    x, y = _pins(board, tools, "J2")["5"]
    _edit(board, lambda root: root.children.append(no_connects.marker_node(x, y)))
    assert "2 no-connect markers" in _refused(board, tools, _j2(A="5"), "target_pin_not_free")["reason"]


def test_a_marker_on_the_moved_pin_is_refused(board, tools):
    x, y = _pins(board, tools, "J2")["1"]
    _edit(board, lambda root: root.children.append(no_connects.marker_node(x, y)))
    assert "no_connect" in _refused(board, tools, _j2(A="5"), "stub_not_free")["touches"][0]


def test_a_reference_the_instance_data_does_not_give_is_refused(board, tools):
    """The Reference text says J2, the instance data (which the netlist follows) says J7."""
    def rename(root):
        node = next(s for s in se._kids(root, "symbol") if se._ref(s) == "J2")
        for project in se._kids(node.find_children("instances")[0], "project"):
            for path in se._kids(project, "path"):
                write_layer.set_string(path.find_children("reference")[0], 0, "J7")

    _edit(board, rename)
    _refused(board, tools, _j2(A="5"), "reference_unproven")


def test_a_part_that_is_not_on_the_board_is_refused(board, tools):
    """kicad-cli's netlist leaves out a part marked on_board no, so nothing about it can be proven."""
    def off(root):
        node = next(s for s in se._kids(root, "symbol") if se._ref(s) == "J2")
        node.find_children("on_board")[0].children[0] = write_layer.symbol("no")

    _edit(board, off)
    _refused(board, tools, _j2(A="5"), "pin_not_in_netlist")


def test_crossing_a_wire_is_no_contact(board, tools, no_erc):
    """Two wires that cross without an end on each other join nothing in KiCad: the move stands, the nets stay apart."""
    x, y = _pins(board, tools, "J2")["5"]
    _wire(board, tools, (x - 2.54, y - 1.27), (x - 2.54, y + 1.27))
    result = tools["move_nets_to_pins"](str(board), _j2(A="5"))
    assert result["ok"] is True, result
    assert _nets(board)["/A"] == {("J2", "5"), ("R1", "1")}


# --------------------------------------------------------------------------- review 1


@pytest.mark.parametrize("what", ["wire", "label_on_pin", "label_on_wire"])
def test_a_stub_that_kicad_does_not_join_to_the_pin_is_refused(board, tools, what):
    """B1: KiCad connects by exact coordinates; under a micrometre off is off, and the net is not on the pin."""
    def nudge(root):
        x, y = pins["1"]
        if what == "wire":
            wire = next(w for w in se._kids(root, "wire") if (x, y) in se._wire_ends(w))
            write_layer.set_number(wire.find_children("pts")[0].find_children("xy")[se._wire_ends(wire).index((x, y))], 1, y + 0.0008)
        elif what == "label_on_pin":
            label = next(n for n in se._kids(root, "label") if n.get_string(0) == "C")
            write_layer.set_number(label.find_children("at")[0], 1, se._at(label)[1] + 0.0008)
        else:
            root.children.append(_label_at("A2", x - 2.54, y + 0.0008))

    pins = _pins(board, tools, "J2")
    _edit(board, nudge)
    net = {"wire": "A", "label_on_pin": "C", "label_on_wire": "A"}[what]
    _refused(board, tools, _j2(**{net: "5"}), "stub_not_joined")


def test_the_netlist_alone_refuses_a_stub_that_is_not_joined(board, tools, monkeypatch):
    """The second check of B1: with the exact comparison blinded, the pin's net in the netlist still refuses the call."""
    monkeypatch.setattr(net_moves, "EXACT", se.TOL)
    x, y = _pins(board, tools, "J2")["2"]
    _edit(board, lambda root: write_layer.set_number(next(n for n in se._kids(root, "label") if n.get_string(0) == "C").find_children("at")[0], 1, y + 0.0008))
    assert _refused(board, tools, _j2(C="5"), "stub_not_joined")["net"].startswith("unconnected-(")


@pytest.mark.parametrize("what", ["wire_end", "label_on_pin", "label_on_wire", "label_on_slanted_wire", "label_on_vertical_wire", "label_past_the_wire_end"])
@pytest.mark.parametrize("units", [0, 1, 2, 3])
def test_a_stub_moves_only_when_it_is_clearly_joined(board, tools, no_erc, what, units):
    """D3 and E1, joints 0 to 3 of KiCad's units (0.0001 mm) off: what is accepted is joined in kicad-cli's netlist. A wire end or a
    label on a pin must be on it; a label may be one unit off a wire. What KiCad may still join beyond that is refused."""
    x, y = _pins(board, tools, "J2")["8"]
    _ok(tools["delete_no_connects"](str(board), [{"references": ["J2"], "pins": ["8"]}]))
    off = units * 1e-4
    start, end, at = (x, y), (x + 5.08, y), (x + 2.54, y)
    if what == "wire_end":
        start = (x, y + off)
    elif what == "label_on_pin":
        at = (x, y + off)
    elif what == "label_on_wire":
        at = (x + 2.54, y + off)
    elif what == "label_on_vertical_wire":
        end, at = (x, y + 1.27), (x + off, y + 0.635)
    elif what == "label_past_the_wire_end":
        at = (x + 5.08 + off, y)
    else:
        end, at = (x + 5.08, y + 2.54), (x + 2.54, y + 1.27 + off)

    def draw(root):
        if what != "label_on_pin":
            root.children.append(SExp.list("wire", _pts(start, end), sheet_authoring._uuid()))
        root.children.append(_label_at("DH", *at))

    _edit(board, draw)
    joined = ("J2", "8") in _nets(board).get("/DH", ())
    clear = units == 0 or (units == 1 and what not in ("wire_end", "label_on_pin"))
    assert joined or not clear
    exact = net_moves.Stub(se.Sheet(write_layer.load(board)), (x, y), net_moves.EXACT)
    assert [n.get_string(0) for n in exact.labels] == (["DH"] if clear else [])  # the rule itself, without the netlist check behind it
    before = _bytes(board)
    result = tools["move_nets_to_pins"](str(board), _j2(DH="6"))
    if clear:
        assert result["ok"] is True, result
        assert _nets(board)["/DH"] == {("J2", "6")}
    else:
        assert result["ok"] is False and result["code"] == "stub_not_joined" and _bytes(board) == before, result


def test_every_label_the_rule_accepts_is_joined_in_kicad(tmp_path, tools):
    """E1: 160 random wires (steep, shallow, very short) with a label 0 to 3 units beside them, in one netlist of kicad-cli."""
    import math
    import random

    rng = random.Random(546)
    sch = Path(project_toolset._project_create(str(tmp_path / "proj"), "rnd")["schematic_path"])
    _ok(tools["add_symbols"](str(sch), [{"lib_id": "Connector_Generic:Conn_01x40", "x": 50.8 + 50.8 * k, "y": 76.2, "ref": f"J{k + 1}", "value": "C"} for k in range(4)]))
    pins = [(f"J{k + 1}", number, at) for k in range(4) for number, at in _pins(sch, tools, f"J{k + 1}").items()]
    unit = net_moves.UNIT

    def draw(root):
        for i, (_ref, _number, (x, y)) in enumerate(pins):
            length = rng.choice([rng.uniform(5, 60) * unit, rng.uniform(1, 9)])
            angle = math.radians(180 + rng.choice([rng.uniform(-2, 2), rng.uniform(-80, 80)]))
            dx, dy = length * math.cos(angle), length * math.sin(angle)
            t, off = rng.uniform(0, 1), rng.uniform(0, 3) * unit * rng.choice([-1, 1])
            root.children.append(SExp.list("wire", _pts((x, y), (round(x + dx, 4), round(y + dy, 4))), sheet_authoring._uuid()))
            root.children.append(_label_at(f"L{i}", round(x + t * dx - off * math.sin(angle), 4), round(y + t * dy + off * math.cos(angle), 4)))

    _edit(sch, draw)
    nets, index = _nets(sch), se.Sheet(write_layer.load(sch))
    accepted = {i for i, (_r, _n, at) in enumerate(pins) if net_moves.Stub(index, at, net_moves.EXACT).labels}
    joined = {i for i, (ref, number, _at) in enumerate(pins) if (ref, number) in nets.get(f"/L{i}", ())}
    assert accepted <= joined, sorted(accepted - joined)
    assert len(accepted) > 40 and len(joined) < len(pins)  # both sides of the rule are in the table


def test_a_dangling_label_beside_a_joined_one_is_refused(board, tools):
    """E1: DG is joined at the wire's end and names the net; DH, just under two units from the wire, is on no pin in KiCad."""
    _ok(tools["delete_no_connects"](str(board), [{"references": ["J2"], "pins": ["7"]}]))
    x, y = _pins(board, tools, "J2")["7"]
    end = (round(x - 6.1308, 4), round(y - 0.0173, 4))

    def draw(root):
        root.children += [SExp.list("wire", _pts((x, y), end), sheet_authoring._uuid()), _label_at("DG", *end), _label_at("DH", x, round(y - 0.0002, 4))]

    _edit(board, draw)
    nets = _nets(board)
    assert nets["/DG"] == {("J2", "7")} and "/DH" not in nets
    _refused(board, tools, _j2(DH="8"), "stub_not_joined")


@pytest.mark.parametrize("what", ["wire_ends", "wire", "label", "symbol", "library_pin"])
def test_coordinates_finer_than_kicads_unit_are_refused(board, tools, what):
    """G1: KiCad rounds every stored coordinate to its unit (0.0001 mm) by itself, so two ends 0.00004 mm apart can land on two
    units. In wire_ends DG is joined and DH is on no pin in KiCad; nothing with such a coordinate is claimed to be joined."""
    _ok(tools["delete_no_connects"](str(board), [{"references": ["J2"], "pins": ["7"]}]))
    x, y = _pins(board, tools, "J2")["7"]
    fine = 0.00003
    middle, second = (x - 2.54, y), (x - 2.54, y)
    if what == "wire_ends":
        middle, second = (x - 2.54, y + fine), (x - 2.54, y + 0.00007)
    elif what == "wire":
        middle = (x - 2.54, y + fine)

    def draw(root):
        root.children += [
            SExp.list("wire", _pts((x, y), middle), sheet_authoring._uuid()), SExp.list("wire", _pts(second, (x - 5.08, second[1])), sheet_authoring._uuid()),
            _label_at("DG", x - 1.27, y), _label_at("DH", x - 5.08, second[1] + (fine if what == "label" else 0))]
        node = next(s for s in se._kids(root, "symbol") if se._ref(s) == "J2")
        if what == "symbol":
            write_layer.set_number(node.find_children("at")[0], 1, se._at(node)[1] + fine)
        elif what == "library_pin":
            pin = next(p for sub in se._kids(se._lib_symbol(root, node), "symbol") for p in se._kids(sub, "pin")
                       if p.find_children("number")[0].get_string(0) == "7")
            write_layer.set_number(pin.find_children("at")[0], 1, se._at(pin)[1] + fine)

    _edit(board, draw)
    if what == "wire_ends":
        assert ("J2", "7") in _nets(board)["/DG"] and "/DH" not in _nets(board)
    assert "finer than KiCad's unit" in _refused(board, tools, _j2(DH="8"), "stub_not_joined")["reason"]


@pytest.mark.parametrize("what", ["label_off_the_pin", "dangling_beside_a_joined_one", "finer_than_a_unit"])
def test_already_there_is_only_said_of_a_net_that_is_joined(board, tools, what):
    """H1: a label drawn at a pin that KiCad does not join to it is not on the pin, also when nothing would move."""
    x, y = _pins(board, tools, "J2")["2"]
    net, pin = "C", "2"

    def draw(root):
        label = next(n for n in se._kids(root, "label") if n.get_string(0) == "C")
        if what == "label_off_the_pin":
            write_layer.set_number(label.find_children("at")[0], 1, y + 0.0008)
        elif what == "finer_than_a_unit":
            write_layer.set_number(label.find_children("at")[0], 1, y + 0.00003)
        else:
            end = (round(x + 6.1308, 4), round(y - 0.0173, 4))
            root.children += [SExp.list("wire", _pts((x, y), end), sheet_authoring._uuid()), _label_at("DH", x, round(y - 0.0002, 4))]

    if what == "dangling_beside_a_joined_one":
        net = "DH"
    _edit(board, draw)
    if what != "finer_than_a_unit":
        assert ("J2", "2") not in _nets(board).get(f"/{net}", ())
    _refused(board, tools, _j2(**{net: pin}), "stub_not_joined")
    _refused(board, tools, _j2(**{net: pin, "A": "5"}), "stub_not_joined")


@pytest.mark.parametrize("asked", ["A", "/A"])
def test_already_there_holds_for_a_pin_wired_to_another_part(board, tools, asked):
    """H1, the other side: a net need not be a stub of its own to be on its pin, by its label or by its netlist name."""
    pins, r1 = _pins(board, tools, "J2"), _pins(board, tools, "R1")
    x, y = pins["1"]
    _wire(board, tools, (x - 5.08, y), (r1["1"][0], y))
    _wire(board, tools, (r1["1"][0], y), r1["1"])
    result = tools["move_nets_to_pins"](str(board), [{"reference": "J2", "nets": {asked: "1"}}])
    assert result["ok"] is True and result["already_there"] == [{"reference": "J2", "net": "/A", "pin": "1"}], result


def test_already_there_by_netlist_name_needs_no_label(board, tools):
    """The netlist itself has the pin on the net: J2.8 is wired to R1.1. A stray label beside the pin, not joined, changes nothing."""
    _ok(tools["delete_no_connects"](str(board), [{"references": ["J2"], "pins": ["8"]}]))
    x, y = _pins(board, tools, "J2")["8"]
    rx, ry = _pins(board, tools, "R1")["1"]
    for a, b in (((x, y), (x, y + 20.32)), ((x, y + 20.32), (rx - 5.08, y + 20.32)), ((rx - 5.08, y + 20.32), (rx - 5.08, ry)), ((rx - 5.08, ry), (rx, ry))):
        _wire(board, tools, a, b)
    _edit(board, lambda root: root.children.append(_label_at("STRAY", x, y - 0.0008)))
    assert ("J2", "8") in _nets(board)["/A"] and "/STRAY" not in _nets(board)
    result = tools["move_nets_to_pins"](str(board), [{"reference": "J2", "nets": {"/A": {"pin": "8", "from_pin": "8"}}}])
    assert result["ok"] is True and result["already_there"] == [{"reference": "J2", "net": "/A", "pin": "8"}], result


def _text_of_c(text: str):
    """An edit that gives the label C on J2.2 the ``text``."""
    return lambda root: write_layer.set_string(next(n for n in se._kids(root, "label") if n.get_string(0) == "C"), 0, text)


BUSES = ["{A B}", "D[0..3]", "G{A B}", "X_{slash}{A B}", "X~{slash}{A B}", "X^{slash}{A B}"]


@pytest.mark.parametrize("text", BUSES)
def test_a_bus_label_beside_another_label_is_refused(board, tools, text):
    """J1: KiCad reads the text as a bus and does not tie the pin to it when a second label is there; which texts it reads so
    is taken from its netlist, never from the text."""
    pins = _pins(board, tools, "J2")
    _ok(tools["delete_no_connects"](str(board), [{"references": ["J2"], "pins": ["4"]}]))
    _edit(board, lambda root: root.children.extend([_label_at(text, *pins["2"]), _label_at(text, *pins["4"])]))
    assert not any({("J2", "2"), ("J2", "4")} <= nodes for nodes in _nets(board).values())
    for pin in ("2", "6"):
        assert _refused(board, tools, _j2(**{text: {"pin": pin, "from_pin": "2"}}), "stub_not_joined")["labels"] == [text]
    assert _refused(board, tools, _j2(C="6"), "stub_not_joined")["labels"] == [text]


def test_the_reason_names_the_bus_label_beside_the_asked_one(board, tools):
    """The label that is not tied is the plain one here; the bus is its neighbour."""
    _edit(board, lambda root: (_text_of_c("D[0..3]")(root), root.children.append(_label_at("zz", *_pins(board, tools, "J2")["2"]))))
    result = _refused(board, tools, _j2(zz="6"), "stub_not_joined")
    assert result["labels"] == ["zz"] and "or that of another label at the pin, as a bus" in result["reason"]


@pytest.mark.parametrize("twin,name", [(False, "/C"), (True, "/X")])
def test_how_kicad_names_a_net_with_a_bus_label_on_it(board, tools, twin, name):
    """J4: the net has the name of the other label, and that of a bus member only when the bus label stands at another place too."""
    x, y = _pins(board, tools, "J2")["2"]
    _edit(board, lambda root: root.children.extend([_label_at("{X Y}", x, y)] + ([_label_at("{X Y}", x + 25.4, y)] if twin else [])))
    assert _nets(board)[name] == {("J2", "2")}


@pytest.mark.parametrize("text,name", [("X{comma}Y", "/X,Y"), ("X{brace}Y", "/X{Y"), ("X{dollar}Y", "/X$Y"), ("unconnected-(foo)", "/unconnected-(foo)"),
                                       ("unconnected-(a/b)", "/unconnected-(a{slash}b)"), ("D[0..3]", "/D[0..3]"), ("X{A}", "/X{A}"), ("~{RST}", "/~{RST}")])
def test_a_label_alone_on_its_pin_moves_whatever_its_text(board, tools, no_erc, text, name):
    """J2, J3: escaped characters, a text like an automatic name, and a bus label that KiCad does tie to the pin."""
    _edit(board, _text_of_c(text))
    assert _nets(board)[name] == {("J2", "2")}
    result = tools["move_nets_to_pins"](str(board), _j2(**{text: "2"}))
    assert result["ok"] is True and result["already_there"] == [{"reference": "J2", "net": name, "pin": "2"}], result
    result = tools["move_nets_to_pins"](str(board), _j2(**{text: "6"}))
    assert result["ok"] is True and result["written"] is True, result
    assert _nets(board)[name] == {("J2", "6")}


@pytest.mark.parametrize("asked", ["C", "0", "/0"])
def test_a_stub_with_two_labels_moves_by_either(board, tools, no_erc, asked):
    """E2 on one stub: KiCad names the net by one of the two labels, and both are joined."""
    _edit(board, lambda root: root.children.append(_label_at("0", *_pins(board, tools, "J2")["2"])))
    assert _nets(board)["/0"] == {("J2", "2")}
    result = tools["move_nets_to_pins"](str(board), _j2(**{asked: "6"}))
    assert result["ok"] is True, result
    assert _nets(board)["/0"] == {("J2", "6")}


def test_the_test_part_takes_a_reference_that_is_free(board, tools, no_erc, monkeypatch):
    """A part of the project with the same reference would share its pins in the netlist."""
    used = []
    real = net_moves._test_part
    monkeypatch.setattr(net_moves, "_test_part", lambda like, ref, *rest: used.append(ref) or real(like, ref, *rest))
    assert tools["move_nets_to_pins"](str(board), _j2(A="5"), dry_run=True)["ok"] is True
    _ok(tools["add_symbols"](str(board), [{"lib_id": "Device:R", "x": 152.4, "y": 63.5, "ref": "PROBE1", "value": "1k"}]))
    assert tools["move_nets_to_pins"](str(board), _j2(A="5"), dry_run=True)["ok"] is True
    assert used == ["PROBE1", "PROBE2"]


def test_the_test_part_stands_right_of_everything(board, tools):
    """Its pins must touch nothing: a coordinate of a wire, a symbol or a label anywhere on the sheet lies far to the left."""
    root = write_layer.load(board)
    assert net_moves._far_right(root) >= 101.6 + 1000 - 1
    root.children.append(SExp.list("wire", _pts((5000.0, 10.0), (0.0, 10.0)), sheet_authoring._uuid()))
    assert net_moves._far_right(root) == 6000.0
    root.children.append(_label_at("FAR", 7000.0, 10.0))
    assert net_moves._far_right(root) == 8000.0


@pytest.mark.parametrize("pin", ["2", "6"])
def test_pins_that_the_scratch_netlist_does_not_have_prove_nothing(board, tools, monkeypatch, pin):
    real = se.read_nets
    monkeypatch.setattr(se, "read_nets", lambda tree, path, new, *a: real(tree, path, new, *a) if new is None else {})
    _refused(board, tools, _j2(C=pin), "stub_not_joined")


def test_a_second_label_of_the_same_net_that_is_off_the_wire_is_refused(board, tools):
    """The netlist cannot tell the two labels A apart, their places can."""
    x, y = _pins(board, tools, "J2")["1"]
    _edit(board, lambda root: root.children.append(_label_at("A", x - 2.54, y + 0.0008)))
    for pin in ("1", "5"):
        assert "not all clearly joined" in _refused(board, tools, _j2(A=pin), "stub_not_joined")["reason"]


@pytest.mark.parametrize("how", ["slash", "named_elsewhere"])
def test_a_joined_stub_moves_whatever_its_net_is_called(board, tools, no_erc, how):
    """E2: the netlist writes a slash in a label as {slash}; and another label may name the net."""
    if how == "slash":
        _ok(tools["delete_no_connects"](str(board), [{"references": ["J2"], "pins": ["8"]}]))
        _label(board, tools, *_pins(board, tools, "J2")["8"], "Net-(Q1-A/B)")
        asked, name = "Net-(Q1-A/B)", "/Net-(Q1-A{slash}B)"
    else:
        _label(board, tools, *_pins(board, tools, "R1")["1"], "Net-(Q1-G)", kind="global")
        asked, name = "A", "Net-(Q1-G)"
    rest = _nets(board)[name] - {("J2", "8"), ("J2", "1")}
    result = tools["move_nets_to_pins"](str(board), _j2(**{asked: "6"}))
    assert result["ok"] is True, result
    assert _nets(board)[name] == rest | {("J2", "6")}


def test_a_label_that_looks_like_an_automatic_name_moves(board, tools, no_erc):
    """D2: the name is the label's, so the label is joined."""
    _ok(tools["delete_no_connects"](str(board), [{"references": ["J2"], "pins": ["8"]}]))
    _label(board, tools, *_pins(board, tools, "J2")["8"], "Net-(Q1-G)")
    result = tools["move_nets_to_pins"](str(board), [{"reference": "J2", "nets": {"Net-(Q1-G)": "6"}}])
    assert result["ok"] is True, result
    assert _nets(board)["/Net-(Q1-G)"] == {("J2", "6")}


def _ignore_open_pins(board: Path) -> None:
    import json

    pro = board.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    data.setdefault("erc", {}).setdefault("rule_severities", {})["pin_not_connected"] = "ignore"
    write_layer.save_project(data, pro)


def test_the_flag_never_says_checked_when_erc_did_not_check(board, tools):
    """D1: a marked new pin in a project that ignores the check, and a call that moves nothing and runs no ERC."""
    assert tools["move_nets_to_pins"](str(board), _j2(A="5"), dry_run=True)["erc_open_pins_checked"] is True
    _ignore_open_pins(board)
    result = tools["move_nets_to_pins"](str(board), _j2(A="5"), dry_run=True)
    assert result["ok"] is True and result["erc_open_pins_checked"] is False, result
    assert "erc_open_pins_checked" not in tools["move_nets_to_pins"](str(board), _j2(A="1"))


def test_a_project_file_that_does_not_read_is_not_taken_for_a_checked_one(tmp_path):
    root = tmp_path / "x.kicad_sch"
    assert net_moves._open_pins_ignored(root) is False  # no project file: KiCad's defaults, which check
    write_layer.save_project([], root.with_suffix(".kicad_pro"))
    assert net_moves._open_pins_ignored(root) is None


def _label_at(text: str, x: float, y: float):
    from boardproof import pin_wiring

    node = pin_wiring.label_node(text, x, y, 0)
    write_layer.set_number(node.find_children("at")[0], 0, x)
    write_layer.set_number(node.find_children("at")[0], 1, y)
    return node


@pytest.mark.parametrize("items", [
    [{"reference": "J2", "nets": {"A": "1", "/A": "5"}}], [{"reference": "J2", "nets": {"A": "1"}}, {"reference": "J2", "nets": {"A": "5"}}],
    [{"reference": "J2", "nets": {"A": "1", "B": "1"}}]])
def test_a_request_that_contradicts_itself_is_refused(board, tools, items):
    """B2: a net cannot stay on its pin and leave it in one call."""
    _refused(board, tools, items, "invalid_spec")


def _alternate(board, number: str, name: str, kind: str, *, select: bool) -> None:
    """Give pin ``number`` of J2's embedded symbol an alternate function, and select it on the placed symbol."""
    def change(root):
        node = next(s for s in se._kids(root, "symbol") if se._ref(s) == "J2")
        for sub in se._kids(se._lib_symbol(root, node), "symbol"):
            for pin in se._kids(sub, "pin"):
                if pin.find_children("number")[0].get_string(0) == number:
                    pin.children.append(SExp.list("alternate", write_layer.string(name), write_layer.symbol(kind), write_layer.symbol("line")))
        if select:
            placed = next(p for p in se._kids(node, "pin") if p.get_string(0) == number)
            placed.children.append(SExp.list("alternate", write_layer.string(name)))

    _edit(board, change)


def _pintype(sch: Path, tmp_path: Path, ref: str, number: str) -> str:
    copy = tmp_path / f"net{len(list(tmp_path.glob('net*')))}"
    copy_fixture(sch.parent, copy)
    parsed = write_layer.load(kicad_cli.export_netlist(copy / sch.name, copy / "check.net"))
    return next(str(n.find("pintype").children[0].value) for net in parsed.find("nets").find_children("net") for n in net.find_children("node")
                if (str(n.find("ref").children[0].value), str(n.find("pin").children[0].value)) == (ref, number))


def test_a_selected_alternate_gives_the_pin_its_type(board, tools, tmp_path, no_erc):
    """B3: name, type and the silenced list follow the selected function, as kicad-cli's netlist does."""
    _alternate(board, "1", "AIN", "input", select=True)
    assert _pintype(board, tmp_path, "J2", "1") == "input"
    result = tools["move_nets_to_pins"](str(board), _j2(A="7"), dry_run=True)
    assert result["ok"] is True, result
    assert result["would_move"][0]["from_pin"] == {"number": "1", "name": "AIN", "type": "input"}
    assert result["silenced_other_erc"]["pins"] == ["J2.1 (input)"] and result["silenced_other_erc"]["count"] == 1


def test_the_selected_alternate_of_the_new_pin_is_named(board, tools, no_erc):
    _alternate(board, "7", "AOUT", "output", select=True)
    to = tools["move_nets_to_pins"](str(board), _j2(A="7"), dry_run=True)["would_move"][0]["to_pin"]
    assert (to["selected_alternate"], to["name"], to["type"]) == ("AOUT", "AOUT", "output")
    assert to["alternate_functions"] == [{"name": "AOUT", "type": "output"}]


def test_a_new_pin_whose_selected_alternate_is_no_connect_is_refused(board, tools):
    _alternate(board, "7", "NC", "no_connect", select=True)
    _refused(board, tools, _j2(A="7"), "target_pin_is_no_connect")


@pytest.mark.parametrize("suffix", ["_1_2", "_2_1"])
def test_alternates_of_another_body_style_or_unit_are_not_listed(board, tools, suffix):
    _alternate(board, "7", "OTHER", "output", select=False)
    root = write_layer.load(board)
    node = next(s for s in se._kids(root, "symbol") if se._ref(s) == "J2")
    assert [a["name"] for a in net_moves.alternates(root, node, "7")[0]] == ["OTHER"]
    for sub in se._kids(se._lib_symbol(root, node), "symbol"):
        if sub.get_string(0).endswith("_1_1"):
            write_layer.set_string(sub, 0, sub.get_string(0)[:-4] + suffix)
    assert net_moves.alternates(root, node, "7")[0] == []


def test_one_placed_unit_moves_and_a_pin_of_another_unit_is_named(board, tools):
    """B4: the part has pin 5, on unit 2, which is not placed; the reason must say so."""
    _ok(tools["add_symbols"](str(board), [{"lib_id": "Amplifier_Operational:LM324", "x": 152.4, "y": 63.5, "ref": "U1", "value": "LM324", "unit": 1}]))
    _label(board, tools, *_unit_pin(board, "U1", 1, "3"), "INP")
    reason = _refused(board, tools, [{"reference": "U1", "nets": {"INP": "5"}}], "not_found")["reason"]
    assert "unit 1" in reason and "unit 2" in reason and "has no pin" not in reason
    result = tools["move_nets_to_pins"](str(board), [{"reference": "U1", "nets": {"INP": "2"}}])
    assert result["ok"] is True, result
    assert _nets(board)["/INP"] == {("U1", "2")}


def test_a_part_placed_only_as_its_second_unit_moves(board, tools, no_erc):
    """The test part of the scratch copy has one unit, whatever the unit of the part it takes its instances from."""
    _ok(tools["add_symbols"](str(board), [{"lib_id": "Amplifier_Operational:LM324", "x": 152.4, "y": 63.5, "ref": "U1", "value": "LM324", "unit": 2}]))
    _label(board, tools, *_unit_pin(board, "U1", 2, "5"), "IN")
    result = tools["move_nets_to_pins"](str(board), [{"reference": "U1", "nets": {"IN": "6"}}])
    assert result["ok"] is True, result
    assert _nets(board)["/IN"] == {("U1", "6")}


@pytest.mark.parametrize("how", ["two_entries", "unproven_path", "stale_path"])
def test_instance_data_that_proves_no_reference_is_refused(board, tools, how):
    """B6: each condition of the guard alone. The entry KiCad reads is then not certain to be the one read here."""
    def change(root):
        node = next(s for s in se._kids(root, "symbol") if se._ref(s) == "J2")
        instances = node.find_children("instances")[0]
        project = se._kids(instances, "project")[0]
        if how == "two_entries":
            other = se._kids(next(s for s in se._kids(write_layer.load(board), "symbol") if se._ref(s) == "J2").find_children("instances")[0], "project")[0]
            write_layer.set_string(other, 0, "elsewhere")
            instances.children.append(other)
        elif how == "unproven_path":
            other = se._kids(se._kids(next(s for s in se._kids(write_layer.load(board), "symbol") if se._ref(s) == "J2"), "instances")[0], "project")[0]
            path = se._kids(other, "path")[0]
            write_layer.set_string(path, 0, "/not-a-uuid")
            project.children.append(path)
        else:
            write_layer.set_string(se._kids(project, "path")[0], 0, "/00000000-0000-4000-8000-000000000001")

    _edit(board, change)
    _refused(board, tools, _j2(A="5"), "reference_unproven")


@pytest.mark.parametrize("cause", ["free_pin", "ignored"])
def test_an_open_pin_that_erc_does_not_report_can_be_taken(board, tools, tmp_path, cause):
    """F2: ERC never reports a pin of the type free, and no open pin at all when the project ignores the check."""
    _ok(tools["delete_no_connects"](str(board), [{"references": ["J2"], "pins": ["5"]}]))
    if cause == "free_pin":
        _alternate(board, "5", "FREE", "free", select=True)
    else:
        _ignore_open_pins(board)
    assert _erc(board, tmp_path)["pin_not_connected"] == 0
    result = tools["move_nets_to_pins"](str(board), _j2(A="5"))
    assert result["ok"] is True and result["erc_open_pins_checked"] is (cause == "free_pin"), result
    assert _nets(board)["/A"] == {("J2", "5"), ("R1", "1")}


def test_the_tool_text_sends_nobody_to_find_overlaps_for_crossing_wires(tools):
    text = " ".join(tools["move_nets_to_pins"].__doc__.split())
    assert "Wires that cross without joining are not refused and not reported" in text


# --------------------------------------------------------------------------- hierarchy


@pytest.fixture(scope="module")
def _child_template(tmp_path_factory) -> Path:
    """A root sheet that uses child.kicad_sch once; the child holds J2 with the hierarchical label SIG on pin 1."""
    tools = _tools()
    root = Path(project_toolset._project_create(str(tmp_path_factory.mktemp("top") / "proj"), "top")["schematic_path"])
    _ok(tools["create_sheets"](str(root), [{"file": "child.kicad_sch"}]))
    sheet = root.parent / "child.kicad_sch"
    _ok(tools["add_sheet_symbols"](str(root), [{"file": "child.kicad_sch", "name": "Child", "x": 101.6, "y": 50.8, "width": 25.4, "height": 25.4, "pins": [{"name": "SIG", "direction": "bidirectional"}]}]))
    _ok(tools["add_symbols"](str(sheet), [{"lib_id": "Connector_Generic:Conn_02x04_Odd_Even", "x": 101.6, "y": 63.5, "ref": "J2", "value": "Conn"}]))
    _stub(sheet, tools, "J2", "1", "SIG", -5.08, kind="hier")
    return root


@pytest.fixture
def child(_child_template, tmp_path) -> tuple[Path, Path]:
    copy_fixture(_child_template.parent, tmp_path / "proj")
    return tmp_path / "proj" / _child_template.name, tmp_path / "proj" / "child.kicad_sch"


def test_a_hierarchical_label_on_a_child_sheet_moves(child, tools):
    root, sheet = child
    net = next(n for n, nodes in _nets(root).items() if ("J2", "1") in nodes)
    result = tools["move_nets_to_pins"](str(sheet), [{"reference": "J2", "nets": {"SIG": "4"}}])
    assert result["ok"] is True and result["moved"][0]["net"] == net, result
    assert _nets(root)[net] == {("J2", "4")}


def test_a_sheet_used_twice_is_refused(child, tools):
    """The tools refuse to draw a second use, so the sheet symbol is copied through the write layer."""
    root, sheet = child
    again = _nodes(root, "sheet")[0]
    se._remove(again, se._kids(again, "uuid"))
    again.children.append(sheet_authoring._uuid())
    write_layer.set_string(se._property(again, "Sheetname"), 1, "Again")
    x, y, _a = se._at(again)
    se._set_at(again, x + 50.8, y)
    for pin in se._kids(again, "pin"):
        px, py, _a = se._at(pin)
        se._set_at(pin, px + 50.8, py)
    _edit(root, lambda tree: tree.children.append(again))
    _refused(sheet, tools, [{"reference": "J2", "nets": {"SIG": "4"}}], "sheet_used_more_than_once")


def test_a_duplicate_on_another_sheet_is_refused(child, tools):
    root, sheet = child
    _ok(tools["add_symbols"](str(root), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R5", "value": "1k"}]))

    def rename(tree):
        node = se._kids(tree, "symbol")[0]
        write_layer.set_string(se._property(node, "Reference"), 1, "J2")
        for project in se._kids(node.find_children("instances")[0], "project"):
            for path in se._kids(project, "path"):
                write_layer.set_string(path.find_children("reference")[0], 0, "J2")

    _edit(root, rename)
    _refused(sheet, tools, [{"reference": "J2", "nets": {"SIG": "4"}}], "reference_shared")


def test_a_stub_on_a_sheet_pin_is_refused(child, tools):
    root, _sheet = child
    x, y, _a = se._at(se._kids(_nodes(root, "sheet")[0], "pin")[0])
    _ok(tools["add_symbols"](str(root), [{"lib_id": "Connector_Generic:Conn_02x04_Odd_Even", "x": 50.8, "y": 101.6, "ref": "J3", "value": "Conn"}]))
    pin = _pins(root, tools, "J3")["2"]
    _wire(root, tools, pin, (pin[0], y))
    _wire(root, tools, (pin[0], y), (x, y))
    _label(root, tools, pin[0], y, "TOP")
    result = _refused(root, tools, [{"reference": "J3", "nets": {"TOP": "4"}}], "stub_not_free")
    assert any("sheet pin 'SIG'" in t for t in result["touches"]), result


def test_a_sheet_no_project_reaches_is_refused(child, tools):
    root, sheet = child
    lone = sheet.with_name("lone.kicad_sch")
    write_layer.save(write_layer.load(sheet), lone)
    _refused(lone, tools, [{"reference": "J2", "nets": {"SIG": "4"}}], "root_not_found")


# --------------------------------------------------------------------------- the self-checks fire


def test_the_netlist_check_fires_on_a_stub_that_misses_its_pin(board, tools, monkeypatch):
    real = net_moves._transform
    monkeypatch.setattr(net_moves, "_transform", lambda stub, target, turn: real(stub, (target[0] - 1.27, target[1]), turn))
    assert _refused(board, tools, _j2(A="5"), "write_not_verified")["check"] == "netlist"


def test_the_marker_check_fires_on_a_marker_that_stays(board, tools, monkeypatch):
    real = se._set_at
    monkeypatch.setattr(se, "_set_at", lambda node, x, y: None if node.name == "no_connect" else real(node, x, y))
    result = _refused(board, tools, _j2(A="5"), "write_not_verified")
    assert result["check"] == "no_connect_markers"


def test_the_erc_check_fires_on_a_marker_beside_its_pin(board, tools, monkeypatch):
    _ok(tools["delete_no_connects"](str(board), [{"references": ["J2"], "pins": ["5"]}]))
    real = no_connects.marker_node
    monkeypatch.setattr(no_connects, "marker_node", lambda x, y: real(x + 0.5, y))
    monkeypatch.setattr(net_moves, "_check_markers", lambda *a: None)
    assert _refused(board, tools, _j2(A="5"), "write_not_verified")["check"] == "erc"


@pytest.mark.parametrize("kind", net_moves._ERC_FORBIDDEN)
def test_the_erc_check_fires_on_each_type_that_must_not_grow(board, tools, monkeypatch, kind):
    calls = []

    def census(_root):  # a made-up ERC: clean before, one violation of the kind after
        calls.append(1)
        return Counter({(kind, "error"): 1}) if len(calls) == 2 else Counter()

    monkeypatch.setattr(sheet_authoring, "erc_census", census)
    result = _refused(board, tools, _j2(A="5"), "write_not_verified")
    assert result["check"] == "erc" and result["erc_grown"] == {kind: 1}


def test_the_erc_check_fires_when_the_count_of_open_pins_is_wrong(board, tools, monkeypatch):
    """Pin 5 was open and is taken, so ERC must show one open pin fewer; here it shows as many as before and nothing else."""
    _ok(tools["delete_no_connects"](str(board), [{"references": ["J2"], "pins": ["5"]}]))
    monkeypatch.setattr(sheet_authoring, "erc_census", lambda _root: Counter({("pin_not_connected", "error"): 1}))
    result = _refused(board, tools, _j2(A="5"), "write_not_verified")
    assert result["check"] == "erc" and (result["expected_drop"], result["erc_drop"], result["erc_grown"]) == (1, 0, {})


def test_a_corrupted_write_is_refused(board, tools, monkeypatch):
    real = write_layer.load
    before = _bytes(board)

    def corrupt(path):
        root = real(path)
        if ".tmp" in Path(path).name:
            root.children.pop()
        return root

    monkeypatch.setattr(write_layer, "load", corrupt)
    result = tools["move_nets_to_pins"](str(board), _j2(A="5"))
    monkeypatch.undo()
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert _bytes(board) == before


def test_other_items_are_untouched(board, tools, no_erc):
    def rest():
        return sorted(write_layer.serialise(n, compact=True) for t in ("symbol", "lib_symbols", "sheet_instances") for n in _nodes(board, t))

    before = rest()
    assert tools["move_nets_to_pins"](str(board), _j2(A="5"))["ok"] is True
    assert rest() == before
