"""find_overlaps, issue 813: a wire across the body of a symbol or sheet symbol (kind ``wire_over_body``).

The body is the convex hull of the drawn shapes of the placed unit, pins and texts left out. Where a turn or a mirror is
involved, the wires are laid out from the outline kicad-cli draws into the SVG, not from our own geometry.
"""

from __future__ import annotations

import glob
import hashlib
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_overlaps, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset

KIND = "wire_over_body"
_NS = "{http://www.w3.org/2000/svg}"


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


def _sheet(tmp_path: Path, specs: list[dict]) -> tuple[dict, Path]:
    tools = _tools()
    sch = Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])
    assert tools["add_symbols"](str(sch), specs)["status"] == "ok"
    return tools, sch


def _spec(ref: str, x: float, y: float, lib: str, **more) -> dict:
    return {"lib_id": lib, "x": x, "y": y, "ref": ref, "value": "v", **more}


def _wires(tools: dict, sch: Path, *wires: tuple) -> None:
    out = tools["add_wires"](str(sch), [{"p1": list(a), "p2": list(b), "route": "direct", "snap": False} for a, b in wires])
    assert out["status"] == "ok", out


def _found(tools: dict, sch: Path) -> list[dict]:
    out = tools["find_overlaps"](str(sch), [KIND])
    assert out["status"] == "ok", out
    return out["findings"]


def _hits(tools: dict, sch: Path) -> set[tuple[str, tuple, tuple]]:
    return {(f["items"][0].get("reference") or f["items"][0]["name"], *(tuple(p) for p in f["items"][1]["points"])) for f in _found(tools, sch)}


def test_a_wire_across_a_capacitor_and_an_ic_is_found_and_an_edge_or_a_pin_line_is_not(tmp_path):
    tools, sch = _sheet(tmp_path, [_spec("C1", 50.8, 50.8, "Device:C"), _spec("U1", 101.6, 101.6, "Timer:NE555P"),
                                   _spec("R1", 152.4, 50.8, "Device:R")])
    through_c = ((50.8, 46.99), (50.8, 54.61))  # pin end to pin end, straight through both plates
    across_c = ((49.53, 45.72), (49.53, 55.88))  # beside the pin line, through both plates
    across_u = ((88.9, 102.87), (114.3, 102.87))
    edge_r = ((153.416, 40.64), (153.416, 60.96))  # along the right edge of the rectangle
    beside_pin = ((149.86, 47.498), (154.94, 47.498))  # over the pin line above the rectangle
    _wires(tools, sch, across_c, across_u, edge_r, beside_pin)
    assert _hits(tools, sch) == {("C1", *across_c), ("U1", *across_u)}
    _wires(tools, sch, through_c)
    assert ("C1", *through_c) in _hits(tools, sch)  # it ends on C1's own pins but comes through the body
    finding = next(f for f in _found(tools, sch) if f["items"][0]["reference"] == "U1")
    assert finding["length_inside"] > 10 and not finding["estimated"] and finding["fix"]


def test_a_wire_from_its_own_pin_outward_is_none_and_through_the_body_is_one(tmp_path):
    tools, sch = _sheet(tmp_path, [_spec("R1", 50.8, 50.8, "Device:R"), _spec("R2", 101.6, 50.8, "Device:R")])
    _wires(tools, sch, ((50.8, 46.99), (50.8, 40.64)), ((50.8, 54.61), (50.8, 60.96)))
    assert _hits(tools, sch) == set()
    back = ((101.6, 60.96), (101.6, 46.99))  # from below, through R2, to its upper pin
    _wires(tools, sch, back)
    assert _hits(tools, sch) == {("R2", *back)}


def test_a_wire_from_any_side_to_a_pin_in_the_middle_of_a_circle_is_none_and_one_across_it_is_one(tmp_path):
    tools, sch = _sheet(tmp_path, [_spec(f"TP{n}", 50.8 * n, 50.8, "Connector:TestPoint_Small") for n in (1, 2, 3)])
    _wires(tools, sch, ((45.72, 50.8), (50.8, 50.8)), ((50.8, 50.8), (55.88, 50.8)), ((101.6, 45.72), (101.6, 50.8)),
           ((101.6, 50.8), (101.6, 55.88)))
    assert _hits(tools, sch) == set()
    across = ((147.32, 50.8), (157.48, 50.8))  # through TP3 and its pin, ending on neither side of it
    _wires(tools, sch, across)
    assert _hits(tools, sch) == {("TP3", *across)}


def test_only_the_units_at_this_sheets_path_are_drawn(tmp_path):
    tools, sch = _sheet(tmp_path, [_spec("U1", 101.6, 101.6, "Amplifier_Operational:LM358", unit=3)])  # the power unit: no shapes
    root = write_layer.load(sch)
    [symbol] = sheet_overlaps.se._kids(root, "symbol")
    symbol.find_children("instances")[0].append(parse_string('(project "other" (path "/11111111-1111-1111-1111-111111111111" (reference "U?") (unit 1)))'))
    write_layer.save(root, sch)
    _wires(tools, sch, ((90.0, 101.6), (115.0, 101.6)))
    assert _hits(tools, sch) == set()


def _outline(sch: Path, out: Path) -> list[list[tuple[float, float]]]:
    """The vertex lists of the closed three-corner paths kicad-cli draws (the triangle of an amplifier body)."""
    kicad_cli.export_svg(sch, out)
    found = []
    for el in ET.parse(next(out.glob("*.svg"))).iter(_NS + "path"):
        pts = [(float(x), float(y)) for x, y in re.findall(r"(-?[\d.]+)[ ,]+(-?[\d.]+)", el.get("d"))]
        if len(pts) > 1 and pts[0] == pts[-1]:
            pts = pts[:-1]
        if len(pts) == 3 and pts not in found:
            found.append(pts)
    return found


@pytest.mark.parametrize(("rotation", "mirror"), [(0, ""), (90, ""), (180, "x"), (270, "y"), (90, "x")])
def test_a_turned_and_mirrored_triangle_follows_the_outline_kicad_draws(tmp_path, rotation, mirror):
    tools, sch = _sheet(tmp_path, [_spec("U1", 101.6, 101.6, "Amplifier_Operational:LM358", rotation=rotation, mirror=mirror)])
    [tri] = _outline(sch, tmp_path / "svg")
    cx, cy = sum(p[0] for p in tri) / 3, sum(p[1] for p in tri) / 3
    xs, ys = [p[0] for p in tri], [p[1] for p in tri]
    # the apex lies alone on its side of the box: a line close to that side, across the other axis, is in the box and past the triangle
    wide = 0 if sum(1 for x in xs if abs(x - min(xs)) < 0.01) + sum(1 for x in xs if abs(x - max(xs)) < 0.01) == 3 else 1
    lo, hi = (xs, ys)[wide], (ys, xs)[wide]
    apex = next(p for p in tri if sum(1 for v in lo if abs(v - p[wide]) < 0.01) == 1)
    near = apex[wide] - 1.27 if apex[wide] == max(lo) else apex[wide] + 1.27
    edge = min(hi)

    def line(at: float, a: float, b: float) -> tuple:
        return ((at, a), (at, b)) if wide == 0 else ((a, at), (b, at))

    past = line(near, edge - 2.54, edge + 2.54)  # inside the box of the triangle, outside the triangle
    centre = (cx, cy)[wide]
    through = line(centre, min(hi) - 2.54, max(hi) + 2.54)
    _wires(tools, sch, past, through)
    got = {tuple(sorted(h[1:])) for h in _hits(tools, sch)}
    assert got == {tuple(sorted((round(x, 2), round(y, 2)) for x, y in through))}


def test_power_symbols_have_no_body(tmp_path):
    tools, sch = _sheet(tmp_path, [_spec("#PWR01", 50.8, 50.8, "power:GND")])
    _wires(tools, sch, ((45.72, 52.07), (55.88, 52.07)))
    assert _hits(tools, sch) == set()


def test_a_sheet_symbol_is_a_body_and_a_wire_from_outside_to_its_pin_is_none(tmp_path):
    tools, sch = _sheet(tmp_path, [_spec("R1", 200.66, 50.8, "Device:R")])
    assert tools["create_sheets"](str(sch), [{"file": "sub.kicad_sch"}])["status"] == "ok"
    made = tools["add_sheet_symbols"](str(sch), [{"file": "sub.kicad_sch", "x": 50.8, "y": 50.8, "name": "Sub", "width": 25.4, "height": 12.7,
                                                  "pins": [{"name": "A", "direction": "input", "side": "left", "offset": 5.08}]}])
    assert made["ok"], made
    outside = ((45.72, 55.88), (50.8, 55.88))
    across = ((45.72, 60.96), (81.28, 60.96))
    inward = ((50.8, 55.88), (63.5, 55.88))
    _wires(tools, sch, outside, across)
    assert _hits(tools, sch) == {("Sub", *across)}
    _wires(tools, sch, inward)
    assert _hits(tools, sch) == {("Sub", *across), ("Sub", *inward)}


@pytest.mark.parametrize(("name", "value"), [("_shape_points", lambda shape: None), ("_LIB_NODES", frozenset({"property"}))])
def test_a_shape_or_library_node_that_cannot_be_read_is_incomplete_for_this_kind(tmp_path, monkeypatch, name, value):
    tools, sch = _sheet(tmp_path, [_spec("R1", 50.8, 50.8, "Device:R")])
    monkeypatch.setattr(sheet_overlaps, name, value)
    out = tools["find_overlaps"](str(sch), [KIND])
    assert out["status"] == "incomplete" and not out["ok"] and KIND in out["reason"]
    assert [s["reason"] for s in out["skipped"]] == ["body_not_read"]
    assert tools["find_overlaps"](str(sch), ["symbol_symbol"])["status"] == "ok"


def test_an_unknown_sheet_item_leaves_the_kind_unjudged(tmp_path, monkeypatch):
    tools, sch = _sheet(tmp_path, [_spec("R1", 50.8, 50.8, "Device:R")])
    monkeypatch.setattr(sheet_overlaps, "_READ_OR_UNDRAWN", sheet_overlaps._READ_OR_UNDRAWN - {"symbol"})
    out = tools["find_overlaps"](str(sch), [KIND])
    assert out["status"] == "incomplete" and [s["reason"] for s in out["skipped"]] == ["item_not_read"]


def test_across_one_half_of_a_dual_potentiometer_from_its_own_pin_is_one(tmp_path):
    tools, sch = _sheet(tmp_path, [_spec("RV1", 101.6, 101.6, "Device:R_Potentiometer_Dual_MountingPin")])
    first = ((91.44, 104.14), (99.06, 104.14))  # pin 1 to pin 3, through the first resistor
    second = ((104.14, 104.14), (111.76, 104.14))  # pin 4 to pin 6, through the second
    _wires(tools, sch, first, second)
    assert _hits(tools, sch) == {("RV1", *first), ("RV1", *second)}
    outward = ((99.06, 104.14), (119.38, 104.14))  # from pin 3 the way its pin points, across the second resistor
    _wires(tools, sch, outward)
    assert ("RV1", *outward) in _hits(tools, sch)


def test_a_wire_from_one_end_of_a_coil_to_the_other_along_the_hull_is_one(tmp_path):
    tools, sch = _sheet(tmp_path, [_spec("L1", 50.8, 50.8, "Device:L")])
    short = ((50.8, 46.99), (50.8, 54.61))
    _wires(tools, sch, short)
    assert _hits(tools, sch) == {("L1", *short)}


@pytest.mark.parametrize(("half", "far", "reported"), [(1.0, 5.0, False), (1.27, 5.0, False), (2.54, 5.0, True), (1.0, 0.6, True)])
def test_a_pin_of_length_0_hides_no_more_than_the_last_1_27_mm_of_a_wire_from_outside(half, far, reported):
    square = sheet_overlaps._hull([(-half, -half), (half, -half), (half, half), (-half, half)])
    assert sheet_overlaps._reaches_own_pin((0.0, 0.0), (0.0, -far), square, [(0.0, 0.0)]) is not reported
    assert not sheet_overlaps._reaches_own_pin((0.0, 0.0), (0.0, -far), square, [])


def test_a_pin_outside_the_body_excepts_nothing():
    square = sheet_overlaps._hull([(1.0, -0.5), (2.0, -0.5), (2.0, 0.5), (1.0, 0.5)])
    assert not sheet_overlaps._reaches_own_pin((0.0, 0.0), (5.0, 0.0), square, [(0.0, 0.0)])


def test_a_corner_clipped_by_less_than_the_threshold_is_none():
    body = sheet_overlaps._Body("sheet", parse_string('(sheet (uuid "s"))'), "S", (50.8, 50.8, 60.0, 60.0), [], False)
    for cut, expected in ((101.85, 0), (102.0, 1)):
        wire = (parse_string('(wire (uuid "w"))'), (cut - 52.0, 52.0), (52.0, cut - 52.0))
        assert len(sheet_overlaps._wires_over_bodies(None, [body], [wire], ())[0]) == expected


def test_a_wire_from_one_sheet_pin_to_another_along_the_edge_is_one():
    body = sheet_overlaps._Body("sheet", parse_string('(sheet (uuid "s"))'), "S", (50.8, 50.8, 60.0, 60.0), [(50.8, 53.34), (50.8, 58.42)], False)
    wire = (parse_string('(wire (uuid "w"))'), (50.8, 53.34), (50.8, 58.42))
    assert len(sheet_overlaps._wires_over_bodies(None, [body], [wire], ())[0]) == 1


def _part(pins: str) -> tuple:
    """A sheet holding one symbol at the origin: a 2 by 2 mm square with ``pins``."""
    root = parse_string(f'(kicad_sch (lib_symbols (symbol "L:X" (symbol "X_1_1" (rectangle (start -1 -1) (end 1 1)) {pins}))))')
    return root, parse_string('(symbol (lib_id "L:X") (at 0 0 0) (uuid "p"))')


def _pin(x: float, y: float, length: float, more: str = "") -> str:
    return f'(pin passive line (at {x} {y} 0) (length {length}) {more} (name "~") (number "1"))'


def test_only_a_visible_pin_of_length_0_is_excepted():
    root, node = _part(_pin(0.5, 0, 2.54) + _pin(0, 0, 0) + _pin(-0.5, 0, 0, "(hide yes)"))
    [(_hull, pins, bare)], readable = sheet_overlaps._bodies(root, node, ())
    assert readable and len(pins) == 3 and bare == [(0.0, 0.0)]


def test_a_wire_from_a_bare_pin_to_another_pin_of_the_part_is_one_however_short():
    root, node = _part(_pin(0, 0, 0) + _pin(5, 0, 2.54))
    body = sheet_overlaps._Body("symbol", node, "X1", (-1, -1, 5, 1), [], False)
    wire = (parse_string('(wire (uuid "w"))'), (0.0, 0.0), (5.0, 0.0))  # 1 mm of it in the square
    assert len(sheet_overlaps._wires_over_bodies(root, [body], [wire], ())[0]) == 1


def test_a_pin_less_than_1_27_mm_outside_the_body_excepts_nothing():
    square = sheet_overlaps._hull([(0.3, -0.5), (0.8, -0.5), (0.8, 0.5), (0.3, 0.5)])
    assert not sheet_overlaps._reaches_own_pin((0.0, 0.0), (5.0, 0.0), square, [(0.0, 0.0)])


_A, _B = "/aaaaaaaa-0000-0000-0000-000000000001", "/bbbbbbbb-0000-0000-0000-000000000002"


@pytest.mark.parametrize(("entries", "uses", "units"), [
    ([("renamed", _A, 2)], [_A], {2}),  # the path decides, not the project's name
    ([("demo", _B, 1), ("demo", _A, 2)], [_A], {2}),  # an entry of another path (the sheet once opened alone) says nothing
    ([("demo", _A, 1), ("demo", _B, 2)], [_A, _B], {1, 2}),  # a sheet used twice
    ([("demo", _B, 2)], [_A], {2, 3}),  # no entry at the path: nothing is proven, so all count
])
def test_the_units_drawn_come_from_the_entries_at_the_sheets_paths(entries, uses, units):
    named = "".join(f'(project "{name}" (path "{path}" (reference "U1") (unit {unit})))' for name, path, unit in entries)
    node = parse_string(f"(symbol (unit 3) (instances {named}))")
    assert sheet_overlaps._units(node, tuple(sheet_overlaps.sheet_tree.path_key(u) for u in uses)) == units


def test_a_unit_whose_name_cannot_be_read_is_not_trusted():
    root = parse_string('(kicad_sch (lib_symbols (symbol "L:X" (symbol "X_odd" (rectangle (start 0 0) (end 1 1))))))')
    node = parse_string('(symbol (lib_id "L:X") (at 0 0 0))')
    assert sheet_overlaps._bodies(root, node, ())[1] is False


# Figures of the finder without this kind, taken at the base commit 70b27d0 with the demos of KiCad 10.0.9:
# the number of findings of each other kind and a digest of (kind, sheet, position, item uuids) of all of them.
_BEFORE = {
    "video": ({"text_symbol": 10, "text_hidden_behind_symbol": 10, "text_over_pin_text": 1, "pin_on_wire": 27,
               "short_stub_to_power": 23, "label_on_pin": 79}, "100e2cee699a9290"),
    "pic_programmer": ({"symbol_symbol": 1, "text_symbol": 4, "text_hidden_behind_symbol": 3, "text_over_own_graphics": 1,
                        "pin_on_wire": 5, "short_stub_to_power": 32, "label_on_pin": 1}, "2e99a129e4c370fd"),
}


@pytest.mark.parametrize("demo", sorted(_BEFORE))
def test_the_other_kinds_find_on_a_demo_what_they_found_before(demo):
    projects = glob.glob(f"/usr/share/kicad/demos/{demo}/*.kicad_pro")
    if not projects:
        pytest.skip("KiCad demos not installed")
    out = sheet_overlaps.find_overlaps(projects[0].replace(".kicad_pro", ".kicad_sch"), detail=True)
    old = [f for f in out["findings"] if f["kind"] != KIND]
    key = sorted((f["kind"], f["sheet"], str(f["at"]), tuple(i.get("uuid", "") for i in f["items"])) for f in old)
    counts = {k: n for k, n in {**out["counts"], **out["wiring_counts"]}.items() if n and k != KIND}
    assert (counts, hashlib.sha256(json.dumps(key).encode()).hexdigest()[:16]) == _BEFORE[demo]
