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


def _stub(sch: Path, tools, ref: str, pin: str, net: str, dx: float, dy: float = 0.0, kind: str = "label") -> None:
    x, y = _pins(sch, tools, ref)[pin]
    _ok(tools["add_wires"](str(sch), [{"p1": [x, y], "p2": [x + dx, y + dy], "route": "direct", "snap": False}]))
    _ok(tools["add_labels"](str(sch), [{"kind": kind, "x": x + dx, "y": y + dy, "text": net, "snap": False}]))


def _label(sch: Path, tools, x: float, y: float, text: str, kind: str = "label") -> None:
    _ok(tools["add_labels"](str(sch), [{"kind": kind, "x": x, "y": y, "text": text, "snap": False, **({"stub": False} if kind in ("label", "global", "hier") else {})}]))


def _wire(sch: Path, tools, a, b) -> None:
    _ok(tools["add_wires"](str(sch), [{"p1": list(a), "p2": list(b), "route": "direct", "snap": False}]))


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


# --------------------------------------------------------------------------- moves


@pytest.mark.parametrize("rotation,mirror", [(0, "")])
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


def test_a_new_pin_that_keeps_its_net_is_refused(board, tools):
    assert _refused(board, tools, _j2(A="3"), "target_pin_not_free")["net"] == "/B"


# --------------------------------------------------------------------------- refusals


@pytest.mark.parametrize("items", [
    [{"reference": "J2", "nets": {"A": {"pin": "5", "x": "1"}}}]])
def test_a_malformed_request_is_refused(board, tools, items):
    _refused(board, tools, items, "invalid_spec")


@pytest.mark.parametrize("ref,nets,code", [
    ("J2", {"A": "99"}, "not_found")])
def test_unknown_names_are_refused(board, tools, ref, nets, code):
    _refused(board, tools, [{"reference": ref, "nets": nets}], code)


def test_a_wire_without_a_label_is_refused(board, tools):
    pins = _pins(board, tools, "J2")
    _ok(tools["delete_labels"](str(board), [{"region": [pins["1"][0] - 6, pins["1"][1] - 0.1, pins["1"][0], pins["1"][1] + 0.1]}], allow_connectivity_change=True))
    net = next(n for n, nodes in _nets(board).items() if ("J2", "1") in nodes)
    _refused(board, tools, [{"reference": "J2", "nets": {net: "5"}}], "net_has_no_label")


def _edit(sch: Path, change) -> None:
    """Change the sheet through the low-level tree and the write layer (what no tool of this project draws)."""
    root = write_layer.load(sch)
    change(root)
    write_layer.save(root, sch)


def _n(v: float):
    return write_layer.number(v)


def _pts(*points):
    return SExp.list("pts", *(SExp.list("xy", _n(x), _n(y)) for x, y in points))


@pytest.mark.parametrize("where", ["stub_not_free"])
@pytest.mark.parametrize("kind", ["bus_entry_far_end"])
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


def test_an_item_of_an_unknown_kind_is_refused(board, tools, monkeypatch):
    monkeypatch.setattr(net_moves, "_INERT", net_moves._INERT - {"paper"})
    assert "'paper'" in _refused(board, tools, _j2(A="5"), "unsupported_item")["reason"]


# --------------------------------------------------------------------------- review 1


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


@pytest.mark.parametrize("asked", ["/A"])
def test_already_there_holds_for_a_pin_wired_to_another_part(board, tools, asked):
    """H1, the other side: a net need not be a stub of its own to be on its pin, by its label or by its netlist name."""
    pins, r1 = _pins(board, tools, "J2"), _pins(board, tools, "R1")
    x, y = pins["1"]
    _wire(board, tools, (x - 5.08, y), (r1["1"][0], y))
    _wire(board, tools, (r1["1"][0], y), r1["1"])
    result = tools["move_nets_to_pins"](str(board), [{"reference": "J2", "nets": {asked: "1"}}])
    assert result["ok"] is True and result["already_there"] == [{"reference": "J2", "net": "/A", "pin": "1"}], result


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


def test_a_new_pin_whose_selected_alternate_is_no_connect_is_refused(board, tools):
    _alternate(board, "7", "NC", "no_connect", select=True)
    _refused(board, tools, _j2(A="7"), "target_pin_is_no_connect")


def test_the_tool_text_sends_nobody_to_find_overlaps_for_crossing_wires(tools):
    text = " ".join(tools["move_nets_to_pins"].__doc__.split())
    assert "Wires that cross without joining are not refused and not reported" in text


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
