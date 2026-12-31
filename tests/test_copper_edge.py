"""Copper outside the Edge.Cuts outline (issue 420), checked against KiCad's ``copper_edge_clearance``.

Boards come from the issue 344 helpers: the simple_led fixture (outline 136..161 x 77.5..97.5) with items
appended through the write layer.
"""

from __future__ import annotations

import json
import math

import pytest
from kicad_tools.sexp import SExp, parse_string
from mcp.server.mcpserver import MCPServer
from shapely import Point
from shapely.geometry import box

from boardproof import copper_edge, gerber_openings, kicad_cli, owner_report, pre_order_check, write_layer
from boardproof.toolsets import verification
from tests import _copper_drawings as cd
from tests.test_silk_overlap import _board, _uid


def _with(tmp_path, name, items):
    pcb = _board(tmp_path, name, [])
    root = write_layer.load(pcb)
    for text in items:
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    return pcb


TRACK = f'(segment (start 158 85) (end 165 85) (width 0.25) (layer "F.Cu") (net 0) (uuid "{_uid("t1")}"))'
INSIDE = f'(segment (start 140 85) (end 150 85) (width 0.25) (layer "F.Cu") (net 0) (uuid "{_uid("t2")}"))'
VIA = f'(via (at 170 90) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 0) (uuid "{_uid("v1")}"))'
PAD_FP = (f'(footprint "T:P1" (layer "F.Cu") (uuid "{_uid("P1")}") (at 161 95 0)'
          f' (property "Reference" "P1" (at 0 0 0) (layer "F.Fab") (uuid "{_uid("P1/ref")}")'
          ' (effects (font (size 1 1) (thickness 0.15))))'
          f' (pad "1" smd rect (at 0 0 0) (size 1 1) (layers "F.Cu") (uuid "{_uid("p1")}")))')


def _kicad_items(pcb) -> set[str]:
    report = kicad_cli.run_drc(pcb)
    return {i["uuid"] for v in report["violations"] if v["type"] == "copper_edge_clearance" for i in v["items"]}


def test_every_item_outside_is_named_and_kicad_agrees(tmp_path):
    pcb = _with(tmp_path, "out", [TRACK, INSIDE, VIA, PAD_FP])
    result = copper_edge.find_copper_outside_edge(pcb)
    assert result["status"] == "complete"
    found = {f["item"]: f for f in result["findings"]}
    assert set(found) >= {_uid("t1"), _uid("v1"), _uid("p1")}
    assert _uid("t2") not in found
    assert found[_uid("v1")]["wholly_outside"] is True and found[_uid("t1")]["wholly_outside"] is False
    assert found[_uid("p1")]["footprint"] == "P1" and found[_uid("t1")]["kind"] == "segment"
    assert result["finding_count"] == len(result["findings"])
    kicad = _kicad_items(pcb)
    assert {_uid("t1"), _uid("p1")} <= kicad
    # KiCad 10.0.7 does not report a via wholly outside the board (here 9 mm out); the track and pad crossing it are reported
    assert _uid("v1") not in kicad


def test_zone_fill_outside_is_found(tmp_path):
    zone = (f'(zone (net 0) (net_name "") (layer "F.Cu") (uuid "{_uid("z1")}") (hatch edge 0.5)'
            ' (connect_pads (clearance 0.5)) (min_thickness 0.25) (fill yes (thermal_gap 0.5) (thermal_bridge_width 0.5))'
            ' (polygon (pts (xy 155 80) (xy 165 80) (xy 165 84) (xy 155 84)))'
            ' (filled_polygon (layer "F.Cu") (pts (xy 155 80) (xy 165 80) (xy 165 84) (xy 155 84))))')
    [f] = copper_edge.find_copper_outside_edge(_with(tmp_path, "zone", [zone]))["findings"]
    assert f["kind"] == "zone_fill" and f["item"] == _uid("z1") and f["layer"] == "F.Cu"


def test_no_outline_is_incomplete(tmp_path):
    pcb = _with(tmp_path, "noedge", [TRACK])
    root = write_layer.load(pcb)
    for node in [c for c in root.children if not c.is_atom and c.name.startswith("gr_")
                 and (c.find("layer") is not None and c.find("layer").values[0] == "Edge.Cuts")]:
        root.remove(node)
    write_layer.save(root, pcb)
    result = copper_edge.find_copper_outside_edge(pcb)
    assert result["status"] == "incomplete" and result["findings"] == []
    assert "no Edge.Cuts outline" in result["reason"]


def test_open_outline_is_incomplete(tmp_path):
    pcb = _with(tmp_path, "open", [])
    root = write_layer.load(pcb)
    edges = [c for c in root.children if not c.is_atom and c.name.startswith("gr_")
             and c.find("layer") is not None and c.find("layer").values[0] == "Edge.Cuts"]
    if len(edges) == 1:  # one rectangle: replace it by three of its sides
        root.remove(edges[0])
        for a, b in (((136, 77.5), (161, 77.5)), ((161, 77.5), (161, 97.5)), ((161, 97.5), (136, 97.5))):
            root.append(parse_string(f'(gr_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]})'
                                     ' (stroke (width 0.05) (type solid)) (layer "Edge.Cuts"))'))
    else:
        root.remove(edges[0])
    write_layer.save(root, pcb)
    result = copper_edge.find_copper_outside_edge(pcb)
    assert result["status"] == "incomplete" and "closed" in result["reason"]


def _edge_line(a, b):
    return (f'(gr_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (stroke (width 0.05) (type solid))'
            f' (layer "Edge.Cuts") (uuid "{_uid(f"edge{a}{b}")}"))')


def test_dangling_edge_line_is_incomplete(tmp_path):
    # KiCad reports invalid_outline for these; polygonize alone drops them
    pcb = _with(tmp_path, "dangle", [INSIDE, _edge_line((140, 80), (145, 80)), _edge_line((145, 80), (145, 85))])
    result = copper_edge.find_copper_outside_edge(pcb)
    assert result["status"] == "incomplete" and result["findings"] == []


def test_padstack_layer_copper_is_measured(tmp_path):
    fp = (f'(footprint "T:P2" (layer "F.Cu") (uuid "{_uid("P2")}") (at 159 90 0)'
          f' (property "Reference" "P2" (at 0 0 0) (layer "F.Fab") (uuid "{_uid("P2/ref")}")'
          ' (effects (font (size 1 1) (thickness 0.15))))'
          ' (pad "1" thru_hole rect (at 0 0 0) (size 1 1) (drill 0.5) (layers "*.Cu")'
          ' (padstack (mode custom) (layer "B.Cu" (shape rect) (size 6 6)))'
          f' (uuid "{_uid("p2")}")))')
    [f] = copper_edge.find_copper_outside_edge(_with(tmp_path, "padstack", [fp]))["findings"]
    assert f["item"] == _uid("p2") and f["layer"] == "B.Cu"


def test_via_padstack_copper_is_measured(tmp_path):
    via = (f'(via (at 159 90) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu")'
           f' (padstack (mode custom) (layer "B.Cu" (size 6))) (net 0) (uuid "{_uid("v2")}"))')
    [f] = copper_edge.find_copper_outside_edge(_with(tmp_path, "viastack", [via]))["findings"]
    assert f["item"] == _uid("v2")


def test_copper_in_a_cutout_is_found(tmp_path):
    cut = [_edge_line((152, 90), (158, 90)), _edge_line((158, 90), (158, 96)),
           _edge_line((158, 96), (152, 96)), _edge_line((152, 96), (152, 90))]
    track = f'(segment (start 153 93) (end 157 93) (width 0.25) (layer "F.Cu") (net 0) (uuid "{_uid("t3")}"))'
    [f] = copper_edge.find_copper_outside_edge(_with(tmp_path, "cutout", [*cut, track]))["findings"]
    assert f["item"] == _uid("t3") and f["wholly_outside"] is True


def _rounded_cutout(start_x):
    arc = (f'(gr_arc (start {start_x} 90) (mid 157.70710678118655 90.29289321881345) (end 158 91.000000000002)'
           f' (stroke (width 0.05) (type solid)) (layer "Edge.Cuts") (uuid "{_uid("arc")}"))')
    return [_edge_line((152, 90), (157, 90)), arc, _edge_line((158, 91), (158, 96)),
            _edge_line((158, 96), (152, 96)), _edge_line((152, 96), (152, 90))]


def test_arc_endpoint_float_drift_still_closes(tmp_path):
    # KiCad demos store arc ends a few 1e-12 mm off the next line's start; KiCad reads that as closed
    result = copper_edge.find_copper_outside_edge(_with(tmp_path, "drift", _rounded_cutout("157.000000000002")))
    assert result["status"] == "complete"


def test_gap_within_kicads_chaining_epsilon_closes(tmp_path):
    # KiCad chains outline ends within 10 um (DEFAULT_CHAINING_EPSILON_MM, pcbnew/board.h)
    result = copper_edge.find_copper_outside_edge(_with(tmp_path, "gap5", _rounded_cutout("157.005")))
    assert result["status"] == "complete"


def test_gap_beyond_kicads_chaining_epsilon_is_incomplete(tmp_path):
    result = copper_edge.find_copper_outside_edge(_with(tmp_path, "gap", _rounded_cutout("157.02")))
    assert result["status"] == "incomplete"


def test_unreadable_edge_item_is_incomplete(tmp_path):
    text = (f'(gr_text "X" (at 150 85 0) (layer "Edge.Cuts") (uuid "{_uid("et")}")'
            ' (effects (font (size 1 1) (thickness 0.15))))')
    result = copper_edge.find_copper_outside_edge(_with(tmp_path, "edgetext", [INSIDE, text]))
    assert result["status"] == "incomplete" and "gr_text" in result["reason"]


def test_copper_a_few_um_past_the_edge_is_found(tmp_path):
    # centre line ends 0.125 - 0.005 inside x=161, so the round end reaches 5 um past it
    track = f'(segment (start 150 85) (end 160.88 85) (width 0.25) (layer "F.Cu") (net 0) (uuid "{_uid("t4")}"))'
    [f] = copper_edge.find_copper_outside_edge(_with(tmp_path, "fewum", [track]))["findings"]
    assert f["item"] == _uid("t4")


@pytest.mark.asyncio
async def test_pcb_check_collisions_reports_copper_edge(tmp_path):
    pcb = _with(tmp_path, "tool", [TRACK])
    server = MCPServer("test")
    verification.build(server)
    out = json.loads((await server.call_tool("pcb_check_collisions", {"pcb_path": str(pcb)})).content[0].text)
    assert _uid("t1") in [f["item"] for f in out["copper_edge"]["findings"]]


def test_unreadable_board_is_incomplete(tmp_path):
    assert copper_edge.find_copper_outside_edge(tmp_path / "nope.kicad_pcb")["status"] == "incomplete"


def _npth(name, size, drill, extra=""):
    return (f'(footprint "T:{name}" (layer "F.Cu") (uuid "{_uid(name)}") (at 161 90 0)'
            f' (property "Reference" "{name}" (at 0 0 0) (layer "F.Fab") (uuid "{_uid(name + "/ref")}")'
            ' (effects (font (size 1 1) (thickness 0.15))))'
            f' (pad "" np_thru_hole circle (at 0 0 0) (size {size} {size}) (drill {drill}) (layers "*.Cu" "*.Mask")'
            f'{extra} (uuid "{_uid(name + "/pad")}")))')


def test_npth_with_a_padstack_is_incomplete(tmp_path):
    # its per-layer padstack copper is not resolved, so the check cannot clear it
    stack = ' (padstack (mode custom) (layer "B.Cu" (shape circle) (size 4 4)))'
    result = copper_edge.find_copper_outside_edge(_with(tmp_path, "npthstack", [_npth("H3", 3, 2, stack)]))
    assert result["status"] == "incomplete" and "np_thru_hole" in result["reason"]


def test_npth_no_larger_than_its_drill_is_not_copper(tmp_path):
    # issue 425: KiCad's PAD::FlashLayer gives this hole no copper, so nothing reaches past the edge
    result = copper_edge.find_copper_outside_edge(_with(tmp_path, "npth", [_npth("H1", 2, 2)]))
    assert result["status"] == "complete" and result["findings"] == []


def test_npth_ring_larger_than_its_drill_is_found(tmp_path):
    result = copper_edge.find_copper_outside_edge(_with(tmp_path, "npthring", [_npth("H2", 3, 2)]))
    assert result["status"] == "complete" and {f["item"] for f in result["findings"]} == {_uid("H2/pad")}


# --- issue 891: copper drawings and copper text ----------------------------------------------------


@pytest.mark.parametrize("where", ["board", "footprint"])
@pytest.mark.parametrize("kind", cd.KINDS)
def test_a_drawing_or_text_across_the_outline_is_found_and_kicad_agrees(tmp_path, kind, where):
    item = cd.drawing(kind, 161, 85) if where == "board" else cd.footprint(cd.drawing(kind, 0, 0, "fp"), 161, 85)
    pcb = _with(tmp_path, "draw", [INSIDE, item])
    wanted = cd.uid(("gr" if where == "board" else "fp") + kind)
    assert wanted in _kicad_items(pcb)
    for result in (copper_edge.find_copper_outside_edge(pcb), copper_edge.find_copper_near_edge(pcb, 0.5)):
        if kind.startswith("text"):  # only its box is measured: named, never a finding
            assert result["status"] == "incomplete" and result["findings"] == [], result
            assert [u["item"] for u in result["not_decided"]] == [wanted] and wanted in result["reason"]
        else:
            assert result["status"] == "complete", result
            assert [f["item"] for f in result["findings"]] == [wanted]


def test_a_drawing_inside_the_board_is_no_finding(tmp_path):
    items = [cd.drawing(k, 148, 85) for k in cd.KINDS]
    result = copper_edge.find_copper_outside_edge(_with(tmp_path, "inside", items))
    assert result["status"] == "complete" and result["findings"] == []


def test_drawings_off_copper_and_hidden_texts_are_not_copper(tmp_path):
    hidden = f'(property "Value" "X" (at 0 0 0) (layer "F.Cu") (hide yes) (uuid "{cd.uid("hid")}") {cd.FONT})'
    items = [cd.drawing("line", 161, 85, layer="F.SilkS"), cd.footprint(hidden, 161, 85)]
    result = copper_edge.find_copper_outside_edge(_with(tmp_path, "silk", items))
    assert result["status"] == "complete" and result["findings"] == []


def test_the_arc_of_a_polygon_outline_is_measured(tmp_path):
    poly = ('(gr_poly (pts (xy 159 84) (arc (start 160.5 84) (mid 161.5 85) (end 160.5 86)) (xy 159 86))'
            f' (stroke (width 0) (type solid)) (fill yes) (layer "F.Cu") (uuid "{cd.uid("bulge")}"))')
    result = copper_edge.find_copper_outside_edge(_with(tmp_path, "bulge", [poly]))
    assert [f["item"] for f in result["findings"]] == [cd.uid("bulge")]


def test_a_text_of_a_turned_footprint_is_placed_by_the_footprint(tmp_path):
    text = f'(fp_text user "LIVE" (at 3 0 90) (layer "F.Cu") (uuid "{cd.uid("turned")}") {cd.FONT})'
    pcb = _with(tmp_path, "turned", [cd.footprint(text, 161, 89, 90)])  # the anchor lands at (161, 86)
    assert [u["item"] for u in copper_edge.find_copper_outside_edge(pcb)["not_decided"]] == [cd.uid("turned")]
    assert cd.uid("turned") in _kicad_items(pcb)


def _text_box(words, width, height, thickness=0.15, x=148, y=85):
    node = parse_string(f'(gr_text_box "" (start {x} {y}) (end {x + width} {y + height}) (margins 0.1 0.1 0.1 0.1) (layer "F.Cu")'
                        f' (uuid "{cd.uid("tb")}") (effects (font (size 1 1) (thickness {thickness})) (justify left top)) (border no))')
    node.children[0] = write_layer.string(words)
    return node


@pytest.mark.parametrize(("words", "width", "thickness"), [
    ("WWWWWWWWWW", 2, 0.15), (" " * 30 + "W", 4, 0.15), ("a" + " " * 30 + "b", 4, 0.15),
    ("~{aaaa bbbb cccc dddd eeee}", 4, 0.15), ("00 00 00 00 00 00 00 00", 4.9, 0.6), ("00 00 00 00 00 00 00 00", 5.09, 0.6),
])
def test_a_text_box_that_may_wrap_is_unread(words, width, thickness):
    items, unread = copper_edge.read_drawings(SExp.list("kicad_pcb", _text_box(words, width, 1, thickness)))
    assert items == [] and "may wrap" in unread[0]["reason"], (items, unread)


def test_lines_that_overflow_the_height_of_a_text_box_are_measured(tmp_path):
    pcb = _board(tmp_path, "tall", [])
    root = write_layer.load(pcb)
    root.append(_text_box("W\nW\nW\nW", 3, 1, x=150, y=94))  # the outline ends at y = 97.5
    write_layer.save(root, pcb)
    plotted = kicad_cli.export_gerber_layers(pcb, tmp_path / "plot", ("F.Cu",), [])["F.Cu"]
    assert gerber_openings.parse(plotted.read_text(encoding="utf-8")).bounds[3] > 97.5  # KiCad's DRC judges the box only
    assert [u["item"] for u in copper_edge.find_copper_outside_edge(pcb)["not_decided"]] == [cd.uid("tb")]


UNREAD = {
    "variable": f'(gr_text "${{REV}}" (at 148 85 0) (layer "F.Cu") (uuid "{cd.uid("u")}") {cd.FONT})',
    "knockout": f'(gr_text "A" (at 148 85 0) (layer "F.Cu" knockout) (uuid "{cd.uid("u")}") {cd.FONT})',
    "tab": f'(gr_text "A\tB" (at 148 85 0) (layer "F.Cu") (uuid "{cd.uid("u")}") {cd.FONT})',
    "no font": f'(gr_text "A" (at 148 85 0) (layer "F.Cu") (uuid "{cd.uid("u")}"))',
    "dimension": f'(dimension (type aligned) (layer "F.Cu") (uuid "{cd.uid("u")}"))',
    "no layer": f'(gr_line (start 148 85) (end 149 85) (stroke (width 0.2) (type solid)) (uuid "{cd.uid("u")}"))',
    "no width": f'(gr_line (start 148 85) (end 149 85) (layer "F.Cu") (uuid "{cd.uid("u")}"))',
}


@pytest.mark.parametrize("case", UNREAD)
def test_what_cannot_be_read_makes_both_answers_incomplete_by_name(tmp_path, case):
    pcb = _with(tmp_path, "unread", [UNREAD[case], cd.drawing("line", 161, 90)])
    for result in (copper_edge.find_copper_outside_edge(pcb), copper_edge.find_copper_near_edge(pcb, 0.5)):
        assert result["status"] == "incomplete", result
        assert cd.uid("u") in result["reason"], result["reason"]
        assert cd.uid("grline") in [f["item"] for f in result["findings"]]  # what was read is still said


@pytest.mark.parametrize("token", ["barcode", "gr_ellipse", "image", "target", "something_new"])
def test_a_token_on_copper_that_this_check_does_not_know_is_unread(token):
    node = f'({token} (at 148 85) (layer "F.Cu") (uuid "{cd.uid("u")}"))'
    items, unread = copper_edge.read_drawings(write_layer.parse_string(f"(kicad_pcb {node})"))
    assert items == [] and [u["item"] for u in unread] == [cd.uid("u")], (items, unread)


@pytest.mark.parametrize("fill", ["no", "yes"])
def test_a_rounded_rectangle_is_read_with_its_round_corners(fill):
    node = (f'(gr_rect (start 100 100) (end 130 110) (radius 3) (stroke (width 1) (type solid)) (fill {fill})'
            f' (layer "F.Cu") (uuid "{cd.uid("round")}"))')
    [item], unread = copper_edge.read_drawings(write_layer.parse_string(f"(kicad_pcb {node})"))
    d = 3 - 3 * math.cos(math.pi / 4)  # the middle of the corner arc, off both sharp sides by 0.9 mm
    assert unread == [] and item["geom"].covers(Point(100 + d, 100 + d))
    assert item["geom"].covers(Point(100, 105))  # a straight side


def test_a_text_that_only_nears_the_limit_is_not_decided_with_the_distance_of_its_box(tmp_path):
    pcb = _with(tmp_path, "neartext", [cd.drawing("text", 157, 85), TRACK])
    assert copper_edge.find_copper_outside_edge(pcb)["status"] == "complete"  # the box stays inside the outline
    near = copper_edge.find_copper_near_edge(pcb, 3.0)
    [u] = near["not_decided"]
    assert near["status"] == "incomplete" and near["not_measured"] == 0 and 0 < u["box_distance_mm"] < 3
    assert f"its box is {u['box_distance_mm']:g} mm from the edge" in near["reason"]
    found = [f["item"] for f in near["findings"]]  # the fixture's own pads are within 3 mm too
    assert _uid("t1") in found and cd.uid("grtext") not in found


def test_the_pre_order_item_keeps_the_findings_beside_a_text_that_is_not_decided(tmp_path):
    pcb = _with(tmp_path, "both", [cd.drawing("text", 161, 85), TRACK])
    item = pre_order_check._copper_to_edge(pcb, "jlcpcb", lambda: (2, 1.0, None), {"verdict": "PASS"}, False)
    assert any("reach past the board outline" in r for r in item["reasons"]), item["reasons"]
    assert any(cd.uid("grtext") in r for r in item["reasons"]), item["reasons"]


def test_the_owner_report_keeps_the_findings_beside_a_text_that_is_not_decided(tmp_path):
    pcb = _with(tmp_path, "both", [cd.drawing("text", 161, 85), TRACK])
    said = " ".join(map(str, owner_report._edge(pcb, 0.3, write_layer.load(pcb), "the fab", None)))
    assert "ON or PAST the board outline" in said and cd.uid("grtext") in said


def test_a_misnamed_copper_row_is_unread():
    tree = write_layer.parse_string('(kicad_pcb (layers (0 "Top" signal) (2 "B.Cu" signal)))')
    assert [u["kind"] for u in copper_edge.read_drawings(tree)[1]] == ["layers"]


def test_a_footprint_without_a_readable_position_is_unread():
    tree = write_layer.parse_string(f'(kicad_pcb (footprint "T:G" (uuid "{cd.uid("noat")}") {cd.drawing("line", 0, 0, "fp")}))')
    assert [u["item"] for u in copper_edge.read_drawings(tree)[1]] == [cd.uid("noat")]


def test_a_dashed_line_is_not_read_as_exact():
    line = cd.drawing("line", 100, 100).replace("(type solid)", "(type dash)")
    [item], unread = copper_edge.read_drawings(write_layer.parse_string(f"(kicad_pcb {line})"))
    assert unread == [] and item["exact"] is False


# --- the measured stroke font (review of ticket 891) ------------------------------------------------

_ASCII = [chr(i) for i in range(32, 127)]


def _text_node(words, x, y, style="", justify="", at=0):
    node = parse_string(f'(gr_text "" (at {x} {y} {at}) (layer "F.Cu") (uuid "{_uid(f"font{x}{y}")}")'
                        f" (effects (font (size 4 4) (thickness 0.4){style}){justify}))")
    node.children[0] = write_layer.string(words)
    return node


def _plots_beyond_the_reading(tmp_path, texts) -> list:
    """The texts of which KiCad's plot reaches past the area ``read_drawings`` gives them; each stands alone in its cell."""
    pcb = _board(tmp_path, "font", [])
    root = write_layer.load(pcb)
    head = [c for c in root.children if not c.is_atom and c.name in ("version", "generator", "general", "paper", "layers", "setup")]
    places = [(60 + 90 * (i % 5), 40 + 70 * (i // 5)) for i in range(len(texts))]
    nodes = [_text_node(words, x, y, *how) for (words, *how), (x, y) in zip(texts, places, strict=True)]
    write_layer.save(SExp.list("kicad_pcb", *head, *nodes), pcb)
    items, unread = copper_edge.read_drawings(write_layer.load(pcb))
    assert unread == [] and len(items) == len(texts), unread
    plot = gerber_openings.parse(kicad_cli.export_gerber_layers(pcb, tmp_path / "plot", ("F.Cu",), [])["F.Cu"].read_text(encoding="utf-8"))
    out = []
    for text, item, (x, y) in zip(texts, items, places, strict=True):
        drawn = plot.intersection(box(x - 45, y - 35, x + 45, y + 35))
        assert not drawn.is_empty or not text[0].strip(), text
        if drawn.difference(item["geom"].buffer(0.005)).area > 1e-4:
            out.append(text)
    return out


@pytest.mark.parametrize("style", ["", " (bold yes)", " (italic yes)", " (bold yes) (italic yes)"])
def test_no_printable_ascii_character_is_plotted_past_its_box(tmp_path, style):
    runs = ["".join(_ASCII[i : i + 5]) for i in range(0, len(_ASCII), 5)]
    texts = [(c * 5, style, " (justify left)") for c in _ASCII if c not in "{}~^_ "] + [(r, style) for r in runs if "{" not in r]
    assert _plots_beyond_the_reading(tmp_path, texts) == []


@pytest.mark.parametrize("justify", ["", " (justify left top)", " (justify right bottom)", " (justify left mirror)"])
def test_markup_and_several_lines_stay_inside_the_box(tmp_path, justify):
    words = ["~{Wg|}", "^{Wg|}", "_{Wg|}", "a~{b}c^{d}_{e}", "{[(|)]}", "~^_ {x", "M|g\nM|g\nM|g", "~{|}\n_{j}"]
    texts = [(w, "", justify) for w in words] + [("M|g\nM|g", " (line_spacing 2.5)", justify), ("Wg", "", justify, 37)]
    assert _plots_beyond_the_reading(tmp_path, texts) == []


@pytest.mark.parametrize("words", ["a\u2028b", "a\u2029b", "a\u0085b", "\u22d8", "\u1eae", "5µ", "${REFERENCE}", "a ${X}", "^{a^{b}}",
                                   "~{a", "a{slash}b"])
def test_a_text_that_is_not_proven_against_the_plot_is_unread(words):
    node = _text_node(words, 100, 100)
    items, unread = copper_edge.read_drawings(SExp.list("kicad_pcb", node))
    assert items == [] and len(unread) == 1, (items, unread)


@pytest.mark.parametrize("node", [
    '(gr_arc (start 100 102) (mid 104 102) (end 100 102) (stroke (width 0.2) (type solid)) (layer "F.Cu"))',
    '(gr_poly (pts (arc (start 100 102) (mid 104 102) (end 100 102))) (stroke (width 0.2) (type solid)) (fill yes) (layer "F.Cu"))',
])
def test_an_arc_whose_ends_meet_is_unread(node):
    items, unread = copper_edge.read_drawings(write_layer.parse_string(f"(kicad_pcb {node})"))
    assert items == [] and "ends meet" in unread[0]["reason"]


@pytest.mark.parametrize("angle", [60, 90, 180, 270])
def test_a_text_box_of_a_turned_footprint_is_unread(angle):
    box_ = cd.drawing("text_box", 0, 0, "fp")
    tree = write_layer.parse_string(f"(kicad_pcb {cd.footprint(box_, 100, 100, angle)})")
    items, unread = copper_edge.read_drawings(tree)
    assert items == [] and "turned footprint" in unread[0]["reason"], (items, unread)


@pytest.mark.parametrize("box_", [False, True])
def test_several_lines_drawn_closer_than_single_spacing_are_unread(box_):
    node = _text_box("gggg\ngggg", 20, 1) if box_ else _text_node("gggg\ngggg", 100, 100)
    font = node.find("effects").find("font")
    font.children.append(write_layer.parse_string("(line_spacing 0.6)"))
    items, unread = copper_edge.read_drawings(SExp.list("kicad_pcb", node))
    assert items == [] and "line_spacing below 1" in unread[0]["reason"], (items, unread)


_STAR = " ".join(f"(xy {148 + 3 * math.cos(math.radians(144 * k)):g} {112 + 3 * math.sin(math.radians(144 * k)):g})" for k in range(5))


@pytest.mark.parametrize(("node", "why"), [
    (f'(gr_poly (pts {_STAR}) (stroke (width 0.1) (type solid)) (fill yes) (layer "F.Cu"))', "crosses or touches itself"),
    ('(gr_arc (start 95 100) (mid 95.1 99.3) (end 105 100) (stroke (width 0.2) (type solid)) (layer "F.Cu"))', "not halfway"),
    ('(gr_poly (pts (arc (start 95 100) (mid 95.1 99.3) (end 105 100))) (stroke (width 0.2) (type solid)) (fill yes)'
     ' (layer "F.Cu"))', "not halfway"),
])
def test_a_shape_that_kicad_may_draw_otherwise_is_unread(node, why):
    items, unread = copper_edge.read_drawings(write_layer.parse_string(f"(kicad_pcb {node})"))
    assert items == [] and why in unread[0]["reason"], (items, unread)


def test_a_self_crossing_outline_without_fill_is_still_read():
    node = f'(gr_poly (pts {_STAR}) (stroke (width 0.1) (type solid)) (fill no) (layer "F.Cu"))'
    items, unread = copper_edge.read_drawings(write_layer.parse_string(f"(kicad_pcb {node})"))
    assert len(items) == 1 and unread == []
