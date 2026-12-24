"""What equal nets cannot show about a stub (issue 523, review 1): buses, net classes, bodies, locks and sheets above the folder."""

from __future__ import annotations

import re
import tempfile
import threading
from collections import Counter
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp

from boardproof import kicad_cli, label_stubs, pin_wiring, write_layer
from tests import _label_stub_fixture as fx
from tests._fixture_copy import copy_fixture
from tests._label_stub_fixture import BOTTOM, RES, TOP
from tests._refusal_table import RefusalTable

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


def _erc_errors(root: Path) -> Counter:
    with tempfile.TemporaryDirectory() as tmp:
        copy_fixture(root.parent, Path(tmp) / "p")
        report = kicad_cli.run_erc(Path(tmp) / "p" / root.name)
    return Counter(v["type"] for s in report["sheets"] for v in s["violations"] if v["severity"] == "error" or v["type"] == "label_multiple_wires")


def _fix(tools, sch: Path) -> dict:
    plan = tools["propose_label_stubs"](str(sch))
    assert plan["revision_token"], plan
    return tools["confirm_label_stubs"](str(sch), plan["revision_token"])


# ---- B1: buses


def _bus_sheet(tmp_path, tools, name: str) -> Path:
    root = fx.new_sheet(tmp_path)
    assert tools["create_sheets"](str(root), [{"file": "child.kicad_sch"}])["status"] == "ok"
    out = tools["add_sheet_symbols"](str(root), [{"file": "child.kicad_sch", "name": "Child", "x": 152.4, "y": 50.8, "width": 25.4, "height": 25.4,
                                                  "pins": [{"name": name, "direction": "input"}]}])
    assert out["status"] == "ok", out
    return root


def _sheet_pin(root: Path) -> tuple[float, float]:
    at = write_layer.load(root).find_children("sheet")[0].find_children("pin")[0].find_children("at")[0]
    return (at.get_float(0), at.get_float(1))


@pytest.mark.parametrize("name", ["D[0..1]", "USB{DP DM}"])
def test_a_label_on_a_bus_sheet_pin_gets_no_plain_wire(tmp_path, tools, name):
    root = _bus_sheet(tmp_path, tools, name)
    at = _sheet_pin(root)
    before = root.read_bytes()
    out = tools["add_labels"](str(root), [{"kind": "label", "text": name, "x": at[0], "y": at[1]}])
    assert out["code"] == "stub_blocked" and "bus" in out["reason"] and root.read_bytes() == before, out
    fx.on_pin(tools, root, (name, at))
    errors = _erc_errors(root)
    assert "bus_to_net_conflict" not in errors
    assert tools["add_labels"](str(root), [{"kind": "label", "text": "PLAIN", "x": at[0], "y": at[1]}])["code"] == "stub_blocked"  # the pin is the bus
    plan = tools["propose_label_stubs"](str(root))
    assert plan["count"] == 0 and plan["ok"] is False and "bus" in plan["blocked"][0]["reasons"][0], plan


@pytest.mark.parametrize("text,bus", [("D[0..1]", True), ("USB{DP DM}", True), ("{A B}", True), ("~{D}[1..0]", True), ("~{CS}{A B}", True), ("${X}", True),
                                      ("D_{[1..2]}", True), ("D[0..3]P", True), ("{brace}", True), ("D[7..0", True), ("D[..3]", True), ("${space}", True), ("${bar}", True),
                                      ("@{1+1}", True), ("~{lt}{A B}", True), ("~{X_}{A B}", True), ("~{${X}}", True), ("~{A", True), ("D[3..0]X", True),
                                      ("~{A{slash}B_{1}}", False), ("~{slash}", False), ("A}", False), ("A[", False), ("D[ 0..3 ]", False), ("D[A..B]", False),
                                      ("~{RESET}", False), ("A[0]", False), ("V_{CC}", False), ("a{slash}b", False), ("X^{2}", False), ("SIG", False)])
def test_which_names_may_be_a_bus(text, bus):
    assert label_stubs.may_be_bus(text) is bus


def test_no_name_that_gets_a_stub_is_a_bus_for_kicad(tmp_path, tools):
    """One sheet with every kind of bracket and brace may_be_bus lets through: the ERC finds no bus on a wire."""
    names = ["~{RESET}", "A[0]", "V_{CC}", "a{slash}b", "X^{2}", "~{A{slash}B_{1}}", "~{slash}", "A}", "A[", "D[ 0..3 ]", "D[A..B]", "D[0.3]", "{lt}A{gt}", "_{a}~{b}"]
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, *({**RES, "ref": f"R{i + 1}", "x": round(25.4 + 12.7 * i, 2)} for i in range(len(names))))
    out = tools["add_labels"](str(sch), [{"kind": "label", "text": n, "x": round(25.4 + 12.7 * i, 2), "y": TOP[1]} for i, n in enumerate(names)])
    assert out["status"] == "ok" and len(out["stubs"]) == len(names), out
    assert "bus_to_net_conflict" not in _erc_errors(sch)


@pytest.mark.parametrize("name", ["D[7..0", "${space}", "~{lt}{A B}"])
def test_an_odd_bus_name_is_refused_by_both_tools(tmp_path, tools, name):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    assert tools["add_labels"](str(sch), [{"kind": "label", "text": name, "x": TOP[0], "y": TOP[1]}])["code"] == "stub_blocked"
    fx.on_pin(tools, sch, (name, TOP))
    out = tools["propose_label_stubs"](str(sch))
    assert out["count"] == 0 and "bus" in out["blocked"][0]["reasons"][0], out


def test_a_bus_name_on_the_pin_of_a_part_gets_no_plain_wire(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    out = tools["add_labels"](str(sch), [{"kind": "label", "text": t, "x": TOP[0], "y": TOP[1]} for t in ("SIG", "D[0..1]")])
    assert out["code"] == "stub_blocked" and "'D[0..1]' as a bus" in out["reason"], out


def test_an_overbar_name_still_gets_its_stub(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    assert tools["add_labels"](str(sch), [{"kind": "label", "text": "~{RESET}", "x": TOP[0], "y": TOP[1]}])["stubs"][0]["length"] == 2.54


def test_a_label_does_not_slide_onto_a_crossing_bus(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    fx.wire(tools, sch, TOP, (TOP[0], 38.1))
    _append(sch, _line("bus", (91.44, END[1]), (111.76, END[1])))
    fx.on_pin(tools, sch, ("SIG", TOP))
    errors = _erc_errors(sch)
    done = _fix(tools, sch)
    assert done["ok"] is True and done["moved"][0]["to"] == [TOP[0], 45.72], done
    assert _erc_errors(sch) <= errors


@pytest.mark.parametrize("line", ["wire", "bus"])
def test_the_label_of_connect_pins_avoids_a_crossing_line(tmp_path, tools, line):
    """The middle of the new wire is a crossing: a label there would join the two, a grid step beside it does not."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES, {**RES, "ref": "R2", "y": round(BOTTOM[1] + 10.16 + 3.81, 2)})
    _append(sch, _line(line, (91.44, 59.69), (111.76, 59.69)))
    out = tools["connect_pins"](str(sch), [{"from": "R1.2", "to": "R2.1", "net_label": "MID"}])
    assert out["ok"] is True, out
    assert fx.labels(sch)["MID"][1] != 59.69 and fx.found(tools, sch) == []


def test_connect_pins_refuses_when_the_only_point_with_room_is_a_crossing(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES, {**RES, "ref": "R2", "y": round(BOTTOM[1] + 2.54 + 3.81, 2)})
    fx.wire(tools, sch, (91.44, 55.88), (111.76, 55.88))
    before = sch.read_bytes()
    out = tools["connect_pins"](str(sch), [{"from": "R1.2", "to": "R2.1", "net_label": "MID"}])
    assert out["code"] == "stub_blocked" and "crosses" in out["reason"] and sch.read_bytes() == before, out


@pytest.mark.parametrize("line", ["wire", "bus"])
def test_the_label_goes_between_two_crossing_lines(tmp_path, tools, line):
    """Both grid points with room are crossings; the free stretch between them has none, but 1.905 mm to each pin in its middle."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES, {**RES, "ref": "R2", "y": round(BOTTOM[1] + 3.81 + 3.81, 2)})
    _append(sch, *(_line(line, (91.44, y), (111.76, y)) for y in (55.88, 57.15)))
    errors = _erc_errors(sch)
    out = tools["connect_pins"](str(sch), [{"from": "R1.2", "to": "R2.1", "net_label": "MID"}])
    assert out["ok"] is True, out
    assert 55.88 < fx.labels(sch)["MID"][1] < 57.15 and fx.found(tools, sch) == [] and "bus_to_net_conflict" not in _erc_errors(sch) - errors
    assert set(fx.netlist(sch)["/MID"]) == {("R1", "2"), ("R2", "1")}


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


@pytest.mark.parametrize("at,size", [((TOP[0] - 2.54, 43.18), (2.54, 2.54)), ((TOP[0], 45.72), (2.54, -2.54))])
def test_a_bus_entry_end_is_in_the_way(tmp_path, tools, at, size):
    """Both ends count: the far one (at plus size), and the one at (at ...)."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    _append(sch, SExp.list("bus_entry", _point("at", *at), _point("size", *size),
                           SExp.list("stroke", _point("width", 0), SExp.list("type", write_layer.symbol("default"))), _uuid(5)))
    fx.on_pin(tools, sch, ("SIG", TOP))
    out = tools["propose_label_stubs"](str(sch))
    assert out["count"] == 0 and "bus entry" in str(out["blocked"][0]["reasons"]), out


# ---- B2: net classes


def test_a_net_class_directive_is_in_the_way_and_the_class_stays(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    _append(sch, _directive(END))
    fx.on_pin(tools, sch, ("SIG", TOP))
    before = _classes(sch)
    assert before["/SIG"] == "Default"
    done = _fix(tools, sch)
    assert done["ok"] is True and done["moved"][0]["length"] == 1.27 and _classes(sch) == before, done


def test_add_labels_keeps_off_a_directive_too(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    _append(sch, _directive((TOP[0], 45.72)))
    out = tools["add_labels"](str(sch), [{"kind": "label", "text": "SIG", "x": TOP[0], "y": TOP[1]}])
    assert out["code"] == "stub_blocked" and "directive" in out["reason"], out


@pytest.mark.parametrize("inside", [False, True])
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


@pytest.mark.parametrize("tool", ["bulk", "add_labels"])
def test_a_changed_net_class_is_refused_even_when_the_geometry_missed_it(tmp_path, tools, monkeypatch, tool):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    _append(sch, _directive(END))
    monkeypatch.setattr(label_stubs, "directive_points", lambda _root: [])
    if tool == "bulk":
        fx.on_pin(tools, sch, ("SIG", TOP))
    before = sch.read_bytes()
    if tool == "bulk":
        out = tools["propose_label_stubs"](str(sch))
        assert out["code"] == "connectivity_changed", out
    else:
        out = tools["add_labels"](str(sch), [{"kind": "label", "text": "SIG", "x": TOP[0], "y": TOP[1]}])
        assert out["status"] != "ok", out
    assert "class" in str(out) and "HV" in str(out) and sch.read_bytes() == before, out
    assert "allow_connectivity_change" not in out["reason"]  # neither tool has that parameter


def test_an_item_kind_the_planner_does_not_know_blocks(tmp_path, tools):
    """Every top-level kind of KiCad 10's sheet parser is read or known to connect nothing; any other one refuses."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    root = write_layer.load(sch)
    root.children.append(SExp.list("new_thing", _point("at", 10, 10)))
    with pytest.raises(label_stubs.Blocked, match="new_thing"):
        label_stubs.Planner(root).plan(TOP, [TOP], 2.54)


# ---- B3: connect_pins on a coarser grid


@pytest.mark.parametrize("gap,y", [(3.0, 51.8), (3.3, 52.3), (2.54, 50.8)])
def test_the_label_finds_the_room_between_the_grid_points(tmp_path, tools, gap, y):
    sch = fx.new_sheet(tmp_path)
    parts = [{**RES, "y": y, "snap": False}, {**RES, "ref": "R2", "y": round(y + 7.62 + gap, 2), "snap": False}]
    fx.add(tools, sch, *parts)
    out = tools["connect_pins"](str(sch), [{"from": "R1.2", "to": "R2.1", "net_label": "MID"}], grid=2.54)
    assert out["ok"] is True, out
    low, at = y + 3.81, fx.labels(sch)["MID"][1]
    assert at - low >= 1.269 and low + gap - at >= 1.269 and fx.found(tools, sch) == []


# ---- B4: a sheet that uses one above its folder


def test_a_child_that_uses_a_sheet_above_its_folder(tmp_path, tools):
    root = fx.new_sheet(tmp_path)
    (root.parent / "sub").mkdir()
    child = root.parent / "sub" / "a.kicad_sch"
    assert tools["create_sheets"](str(root), [{"file": f"sub/{n}.kicad_sch"} for n in ("a", "shared", "below")])["status"] == "ok"
    for sheet, file in ((root, "sub/a.kicad_sch"), (child, "shared.kicad_sch"), (child.with_name("shared.kicad_sch"), "below.kicad_sch")):
        out = tools["add_sheet_symbols"](str(sheet), [{"file": file, "name": "S", "x": 152.4, "y": 50.8, "width": 25.4, "height": 25.4,
                                                       "pins": [{"name": "IO", "direction": "input"}]}], **({} if sheet == root else {"root_sch": str(root)}))
        assert out["status"] == "ok", out
    for name in ("shared.kicad_sch", "below.kicad_sch"):
        child.with_name(name).rename(root.parent / name)  # add_sheet_symbols takes no file above the folder
    tree = write_layer.load(child)
    named = next(p for p in tree.find_children("sheet")[0].find_children("property") if p.get_string(0) == "Sheetfile")
    write_layer.set_string(named, 1, "../shared.kicad_sch")
    write_layer.save(tree, child)
    fx.add(tools, child, RES)
    out = tools["add_labels"](str(child), [{"kind": "label", "text": "SIG", "x": TOP[0], "y": TOP[1]}])
    assert out["status"] == "ok" and len(out["stubs"]) == 1, out
    assert any(n.endswith("/SIG") for n in fx.netlist(root))


# ---- B5: the locks of the confirm


def test_the_confirm_locks_its_sheet_and_the_sheets_below_only(tmp_path, tools, monkeypatch):
    """Four cases on copies of one project (issue 618: it was built once per case)."""
    (tmp_path / "built").mkdir()
    built = fx.new_sheet(tmp_path / "built")
    sheets = {n: built.parent / f"{n}.kicad_sch" for n in ("mid", "leaf", "below")}
    assert tools["create_sheets"](str(built), [{"file": f.name} for f in sheets.values()])["status"] == "ok"
    for parent, child in ((built, "mid"), (sheets["mid"], "leaf"), (sheets["leaf"], "below")):
        out = tools["add_sheet_symbols"](str(parent), [{"file": sheets[child].name, "name": child, "x": 152.4, "y": 50.8, "width": 25.4, "height": 25.4,
                                                        "pins": [{"name": "IO", "direction": "input"}]}],
                                         **({} if parent == built else {"root_sch": str(built)}))
        assert out["status"] == "ok", out
    fx.add(tools, sheets["leaf"], RES)
    fx.on_pin(tools, sheets["leaf"], ("SIG", TOP))
    timeout = write_layer.LOCK_TIMEOUT_S
    with RefusalTable(built.parent) as table:  # every case runs, and none touches the shared project
        for held, waits in (("root", False), ("mid", False), ("leaf", True), ("below", True)):
            with table.case(held):
                copy_fixture(built.parent, tmp_path / held)
                leaf = tmp_path / held / "leaf.kicad_sch"
                monkeypatch.setattr(write_layer, "LOCK_TIMEOUT_S", timeout)
                token = tools["propose_label_stubs"](str(leaf))["revision_token"]
                before = leaf.read_bytes()
                monkeypatch.setattr(write_layer, "LOCK_TIMEOUT_S", 0.3)
                out = _confirm_while_held(leaf, token, tmp_path / held / (built.name if held == "root" else f"{held}.kicad_sch"))
                if waits:
                    assert out["code"] == "file_busy" and leaf.read_bytes() == before, (held, out)
                else:
                    assert out["ok"] is True and out["written"] is True, (held, out)


def _confirm_while_held(leaf, token, held):
    """The answer of the confirm on ``leaf`` while another thread holds the lock of the sheet ``held``."""
    assert held.is_file()
    taken, release = threading.Event(), threading.Event()

    def holder() -> None:
        with write_layer.path_lock([held]):
            taken.set()
            release.wait(60)

    thread = threading.Thread(target=holder)
    thread.start()
    assert taken.wait(5)
    try:
        return label_stubs.confirm(str(leaf), token)
    finally:
        release.set()
        thread.join(10)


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
