"""What equal nets cannot show about a stub (issue 523, review 1): buses, net classes, bodies, locks and sheets above the folder."""

from __future__ import annotations

import re
import tempfile
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp

from boardproof import kicad_cli, label_stubs, pin_wiring, write_layer
from tests import _label_stub_fixture as fx
from tests._fixture_copy import copy_fixture
from tests._label_stub_fixture import BOTTOM, RES, TOP

tools = fx.tools
_need_kicad_cli = fx._need_kicad_cli
END = (TOP[0], 44.45)


def _append(sch: Path, *nodes: SExp) -> None:
    root = write_layer.load(sch)
    root.children.extend(nodes)
    write_layer.save(root, sch)


def _line(tag: str, *points: tuple[float, float]) -> SExp:
    node = pin_wiring.wire_node(*points)
    node.name = tag
    return node


def _point(tag: str, *values: float) -> SExp:
    return SExp.list(tag, *(write_layer.number(v) for v in values))


def _uuid(n: int) -> SExp:
    return SExp.list("uuid", write_layer.string(f"00000000-0000-4000-8000-{n:012d}"))


def _class_property(name: str) -> SExp:
    return SExp.list("property", write_layer.string("Netclass"), write_layer.string(name), _point("at", 0, 0, 0))


def _directive(at: tuple[float, float], net_class: str = "HV", n: int = 1) -> SExp:
    return SExp.list("netclass_flag", write_layer.string(""), _point("length", 2.54), SExp.list("shape", write_layer.symbol("round")),
                     _point("at", *at, 0), _uuid(n), _class_property(net_class))


def _rule_area(x0: float, y0: float, x1: float, y1: float) -> SExp:
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
    stroke = SExp.list("stroke", _point("width", 0), SExp.list("type", write_layer.symbol("dash")))
    return SExp.list("rule_area", SExp.list("polyline", SExp.list("pts", *(_point("xy", *c) for c in corners)), stroke,
                                            SExp.list("fill", SExp.list("type", write_layer.symbol("none"))), _uuid(900)))


def _classes(root: Path) -> dict[str, str]:
    """Net name -> class, from the text kicad-cli exports for a copy (no project code reads it)."""
    with tempfile.TemporaryDirectory() as tmp:
        copy_fixture(root.parent, Path(tmp) / "p")
        text = kicad_cli.export_netlist(Path(tmp) / "p" / root.name, Path(tmp) / "o.net").read_text(encoding="utf-8")
    return dict(re.findall(r'\(name "([^"]*)"\)\s*\(class "([^"]*)"\)', text.split("(nets", 1)[1]))


def _fix(tools, sch: Path) -> dict:
    plan = tools["propose_label_stubs"](str(sch))
    assert plan["revision_token"], plan
    return tools["confirm_label_stubs"](str(sch), plan["revision_token"])


# ---- B1: buses


def _sheet_pin(root: Path) -> tuple[float, float]:
    at = write_layer.load(root).find_children("sheet")[0].find_children("pin")[0].find_children("at")[0]
    return (at.get_float(0), at.get_float(1))


@pytest.mark.parametrize("text,bus", [("D[0..1]", True), ("USB{DP DM}", True), ("{A B}", True), ("~{D}[1..0]", True), ("~{CS}{A B}", True), ("${X}", True),
                                      ("D_{[1..2]}", True), ("D[0..3]P", True), ("{brace}", True), ("D[7..0", True), ("D[..3]", True), ("${space}", True), ("${bar}", True),
                                      ("@{1+1}", True), ("~{lt}{A B}", True), ("~{X_}{A B}", True), ("~{${X}}", True), ("~{A", True), ("D[3..0]X", True),
                                      ("~{A{slash}B_{1}}", False), ("~{slash}", False), ("A}", False), ("A[", False), ("D[ 0..3 ]", False), ("D[A..B]", False),
                                      ("~{RESET}", False), ("A[0]", False), ("V_{CC}", False), ("a{slash}b", False), ("X^{2}", False), ("SIG", False)])
def test_which_names_may_be_a_bus(text, bus):
    assert label_stubs.may_be_bus(text) is bus


def test_a_bus_name_on_the_pin_of_a_part_gets_no_plain_wire(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    out = tools["add_labels"](str(sch), [{"kind": "label", "text": t, "x": TOP[0], "y": TOP[1]} for t in ("SIG", "D[0..1]")])
    assert out["code"] == "stub_blocked" and "'D[0..1]' as a bus" in out["reason"], out


def test_an_overbar_name_still_gets_its_stub(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    assert tools["add_labels"](str(sch), [{"kind": "label", "text": "~{RESET}", "x": TOP[0], "y": TOP[1]}])["stubs"][0]["length"] == 2.54


def test_connect_pins_refuses_when_the_only_point_with_room_is_a_crossing(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES, {**RES, "ref": "R2", "y": round(BOTTOM[1] + 2.54 + 3.81, 2)})
    fx.wire(tools, sch, (91.44, 55.88), (111.76, 55.88))
    before = sch.read_bytes()
    out = tools["connect_pins"](str(sch), [{"from": "R1.2", "to": "R2.1", "net_label": "MID"}])
    assert out["code"] == "stub_blocked" and "crosses" in out["reason"] and sch.read_bytes() == before, out


def test_a_label_spot_keeps_off_a_pin_that_hangs_on_a_junction():
    """A branch of 0.5 mm in the middle of the path leads to a third pin: the nearest point with room is 0.77 mm beside the junction."""
    path, branch = [(0.0, 0.0), (0.0, 10.0)], ((0.0, 5.0), (0.5, 5.0))
    spot = label_stubs.label_spot(path, ((0.0, 5.0), 90), [*path, branch[1]], [(path[0], path[1]), branch], [(0.0, 5.0)], 20.0, [])
    assert abs(abs(spot[0][1] - 5.0) - 0.77) < 1e-6, spot


def test_a_label_spot_lies_between_crossings_at_the_ends_and_the_middle_of_the_room():
    """Room from 1.27 to 2.73 mm, crossed at both ends and in the middle: what is left lies between two crossings."""
    path = [(0.0, 0.0), (0.0, 4.0)]
    others = [((-5.0, y), (5.0, y)) for y in (1.27, 2.0, 2.73)]
    spot = label_stubs.label_spot(path, ((0.0, 2.0), 90), path, [(path[0], path[1]), *others], [], 20.0, others)  # a grid with no step in the room
    assert spot is not None and round(spot[0][1], 3) in (1.635, 2.365), spot


def test_a_label_spot_lies_between_lines_that_run_along_the_wire():
    path = [(0.0, 0.0), (0.0, 10.0)]
    others = [((0.0, -1.0), (0.0, 4.0)), ((0.0, 4.6), (0.0, 12.0))]
    spot = label_stubs.label_spot(path, ((0.0, 5.0), 90), path, [(path[0], path[1])], [], 20.0, others)
    assert spot is not None and 4.0 < spot[0][1] < 4.6, spot


# ---- B6: a bus entry


# ---- B2: net classes


def test_add_labels_keeps_off_a_directive_too(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    _append(sch, _directive((TOP[0], 45.72)))
    out = tools["add_labels"](str(sch), [{"kind": "label", "text": "SIG", "x": TOP[0], "y": TOP[1]}])
    assert out["code"] == "stub_blocked" and "directive" in out["reason"], out


@pytest.mark.parametrize("inside", [False])
def test_a_rule_area_gives_its_class_to_no_new_net(tmp_path, tools, inside):
    """An area above the pin is not entered; a pin that is in the area already keeps its class and gets its stub."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    _append(sch, _rule_area(91.44, 38.1, 111.76, 48.26 if inside else 45.085), _directive((91.44, 40.64)))
    fx.on_pin(tools, sch, ("SIG", TOP))
    before = _classes(sch)
    assert ("HV" in before["/SIG"]) is inside, before
    done = _fix(tools, sch)
    assert done["ok"] is True and done["moved"][0]["length"] == (2.54 if inside else 1.27) and _classes(sch) == before, done


@pytest.mark.parametrize("a,b,area,enters", [
    ((0, 0), (0, 5), (-1, 2, 1, 3), True),     # through it, both ends outside
    ((0, 0), (0, 5), (0, 2, 1, 3), True),      # along an edge
    ((0, 0), (0, 5), (-1, 4, 1, 9), True),     # ends in it
    ((0, 0), (0, 5), (-1, -3, 1, 0), True),    # starts on its edge
    ((0, 0), (0, 5), (0, 7, 1, 9), False),     # in line with an edge, further out
    ((0, 0), (0, 5), (1, 0, 2, 5), False)])
def test_what_enters_a_rule_area(a, b, area, enters):
    x0, y0, x1, y1 = area
    assert label_stubs._enters(a, b, [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]) is enters


def test_an_item_kind_the_planner_does_not_know_blocks(tmp_path, tools):
    """Every top-level kind of KiCad 10's sheet parser is read or known to connect nothing; any other one refuses."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    root = write_layer.load(sch)
    root.children.append(SExp.list("new_thing", _point("at", 10, 10)))
    with pytest.raises(label_stubs.Blocked, match="new_thing"):
        label_stubs.Planner(root).plan(TOP, [TOP], 2.54)


# ---- B3: connect_pins on a coarser grid


# ---- B4: a sheet that uses one above its folder


# ---- B5: the locks of the confirm


# ---- B7: bodies


def test_two_parts_that_share_a_pin_point_have_no_free_side(tmp_path, tools):
    """R1.2 sits on R2.1: each way out runs through the other part."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES, {**RES, "ref": "R2", "y": round(BOTTOM[1] + 3.81, 2)})
    fx.on_pin(tools, sch, ("SIG", BOTTOM))
    out = tools["propose_label_stubs"](str(sch))
    assert out["count"] == 0 and "the body of R" in str(out["blocked"][0]["reasons"]), out


def test_a_power_symbol_of_the_same_call_is_in_the_way(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    before = sch.read_bytes()
    out = tools["add_labels"](str(sch), [{"kind": "label", "text": "SIG", "x": BOTTOM[0], "y": BOTTOM[1]},
                                         {"kind": "power", "text": "power:GND", "x": BOTTOM[0], "y": BOTTOM[1]}])
    assert out["code"] == "stub_blocked" and "the body of" in out["reason"] and sch.read_bytes() == before, out


# ---- FOLLOW-UPs


def test_the_proposal_names_no_wire_uuid(tmp_path, tools):
    """The confirm draws its own wire, so a uuid in the proposal would name nothing."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    fx.on_pin(tools, sch, ("SIG", TOP))
    plan = tools["propose_label_stubs"](str(sch))
    assert "wire" not in plan["would_move"][0] and plan["would_move"][0]["wire_drawn"] is True
    done = tools["confirm_label_stubs"](str(sch), plan["revision_token"])
    assert done["moved"][0]["wire"] in sch.read_text(encoding="utf-8")


def test_the_confirm_compares_the_classes_too_and_names_no_override(tmp_path, tools, monkeypatch):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    fx.on_pin(tools, sch, ("SIG", TOP))
    token = tools["propose_label_stubs"](str(sch))["revision_token"]
    before = sch.read_bytes()
    monkeypatch.setattr(label_stubs.se, "class_changes", lambda *_a: [{"type": "net_class_differs", "net": "/SIG"}])
    out = tools["confirm_label_stubs"](str(sch), token)
    assert out["code"] == "connectivity_changed" and "allow_connectivity_change" not in out["reason"] and sch.read_bytes() == before, out
