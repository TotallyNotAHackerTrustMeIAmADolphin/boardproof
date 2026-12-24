"""Copper outside the Edge.Cuts outline (issue 420), checked against KiCad's ``copper_edge_clearance``.

Boards come from the issue 344 helpers: the simple_led fixture (outline 136..161 x 77.5..97.5) with items
appended through the write layer.
"""

from __future__ import annotations

import pytest

from kicad_tools.sexp import parse_string

from boardproof import copper_edge, kicad_cli, write_layer
from tests.test_silk_overlap import _board, _uid

pytestmark = pytest.mark.usefixtures("empty_kicad_config")  # issue 623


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


def test_via_padstack_copper_is_measured(tmp_path):
    via = (f'(via (at 159 90) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu")'
           f' (padstack (mode custom) (layer "B.Cu" (size 6))) (net 0) (uuid "{_uid("v2")}"))')
    [f] = copper_edge.find_copper_outside_edge(_with(tmp_path, "viastack", [via]))["findings"]
    assert f["item"] == _uid("v2")


def _rounded_cutout(start_x):
    arc = (f'(gr_arc (start {start_x} 90) (mid 157.70710678118655 90.29289321881345) (end 158 91.000000000002)'
           f' (stroke (width 0.05) (type solid)) (layer "Edge.Cuts") (uuid "{_uid("arc")}"))')
    return [_edge_line((152, 90), (157, 90)), arc, _edge_line((158, 91), (158, 96)),
            _edge_line((158, 96), (152, 96)), _edge_line((152, 96), (152, 90))]


def test_gap_beyond_kicads_chaining_epsilon_is_incomplete(tmp_path):
    result = copper_edge.find_copper_outside_edge(_with(tmp_path, "gap", _rounded_cutout("157.02")))
    assert result["status"] == "incomplete"


def test_unreadable_edge_item_is_incomplete(tmp_path):
    text = (f'(gr_text "X" (at 150 85 0) (layer "Edge.Cuts") (uuid "{_uid("et")}")'
            ' (effects (font (size 1 1) (thickness 0.15))))')
    result = copper_edge.find_copper_outside_edge(_with(tmp_path, "edgetext", [INSIDE, text]))
    assert result["status"] == "incomplete" and "gr_text" in result["reason"]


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
