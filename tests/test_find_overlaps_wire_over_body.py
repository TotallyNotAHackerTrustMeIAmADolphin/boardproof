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


@pytest.mark.parametrize(("top", "from_outside"), [(0.93, True), (1.2, False)])
def test_a_pin_a_little_off_the_middle_still_takes_a_wire_from_the_longer_side(top, from_outside):
    body = [(-1.0, -top), (1.0, -top), (1.0, 0.76), (-1.0, 0.76)]
    pins = [{"x": 0.0, "y": 0.0, "exit": [1, 0]}]
    assert sheet_overlaps._reaches_own_pin((0.0, 0.0), (0.0, -5.0), sheet_overlaps._hull(body), pins) is from_outside


def test_only_the_units_of_this_project_are_drawn(tmp_path):
    tools, sch = _sheet(tmp_path, [_spec("U1", 101.6, 101.6, "Amplifier_Operational:LM358", unit=3)])  # the power unit: no shapes
    root = write_layer.load(sch)
    [symbol] = sheet_overlaps.se._kids(root, "symbol")
    symbol.find_children("instances")[0].append(parse_string('(project "other" (path "/x" (reference "U?") (unit 1)))'))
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
