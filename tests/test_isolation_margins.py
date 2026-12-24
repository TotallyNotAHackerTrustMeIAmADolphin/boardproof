"""Review round 1 of issue 132: margins, sampling error, id-less items and surviving mutants.

Same fixtures and helpers as tests/test_isolation.py (golden board with C1 (133.5, 93), D1 (163.5, 103),
J1 (128.5, 105), J2 (163.5, 117), R1 (163.5, 95), U1 (148.5, 105)).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from boardproof import _self_check, isolation, raw_geometry, write_layer
from tests._self_check_helpers import corrupt_writes, in_revision_tmp, sexp_edit
from tests.test_edge_loops import board_with, classify, line
from tests.test_isolation import CLEAN, MAINS, SLOT, _planned_slot_nodes, build, propose, rect_lines


@pytest.mark.parametrize(("number", "shape"), [("2", "roundrect")])
def test_a_pad_is_the_turned_rectangle_that_holds_its_copper(tmp_path, number, shape):
    """Turned by 30 degrees; the pad's own (size) unturned does not hold it. Pad 1 is a custom pad: its (size) is a 0.14 mm
    anchor, its copper the 0.8 x 0.2 mm of its polygon with the 0.1 mm line (issue 603)."""
    root = write_layer.load(build(tmp_path))
    pad_node = next(p for fp in root.children if not fp.is_atom and fp.name == "footprint" for p in fp.children
                    if not p.is_atom and p.name == "pad" and str(p.values[0]) == number and fp.find("at").values[:2] == [148.5, 105.0])
    assert str(pad_node.values[2]) == shape
    w, h = (0.8, 0.2) if shape == "custom" else (float(v) for v in pad_node.find("size").values[:2])
    at = pad_node.find("at")
    if len(at.values) > 2:
        write_layer.set_number(at, 2, 30)
    else:
        at.append(write_layer.number(30))
    ring = next(p["ring"] for p in isolation._Copper(root).pads if p["reference"] == "U1" and p["number"] == number)
    x, y = (148.5 + float(at.values[0]), 105.0 + float(at.values[1]))
    assert ring == [pytest.approx(raw_geometry.place((x, y), 30, (sx * w / 2, sy * h / 2)), abs=1e-6) for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1))]


def _with_pad(tmp_path, pad, name):
    """The golden board with a footprint X1 at (150, 112) that has this pad."""
    from kicad_tools.sexp import parse_string

    fp = (f'(footprint "X:X" (layer "F.Cu") (uuid "{uuid.uuid4()}") (at 150 112) (property "Reference" "X1" (at 0 0 0) (layer "F.Fab") '
          f'(uuid "{uuid.uuid4()}") (effects (font (size 1 1) (thickness 0.15)))) {pad})')
    return build(tmp_path, [parse_string(fp)], name=name)


@pytest.mark.parametrize(("pad", "x"), [
    ('thru_hole rect (at 0 0 90) (size 1 1) (drill oval 0.5 3 (offset 0 0))', 152.2),  # inside it
])  # fmt: skip
def test_a_slot_keeps_clear_of_a_hole_that_leaves_the_pads_copper(tmp_path, pad, x):
    """Issue 603, review round 2: the margin is 0.5 mm, the slot 1 mm wide."""
    pcb = _with_pad(tmp_path, f'(pad "1" {pad} (layers "*.Cu" "*.Mask") (uuid "{uuid.uuid4()}"))', "h")
    out = propose(pcb, tmp_path / "a", slots=[{"x1": x, "y1": 110, "x2": x, "y2": 114, "width_mm": 1.0, "ends": "round"}])
    assert out["status"] == "refused" and "X1.1" in str(out), out
    far = propose(pcb, tmp_path / "b", slots=[{"x1": 153.2, "y1": 110, "x2": 153.2, "y2": 114, "width_mm": 1.0, "ends": "round"}])
    assert far["status"] == "proposed", far


def test_a_pad_without_a_size_and_with_a_zero_drill_is_read():
    from kicad_tools.sexp import parse_string

    root = parse_string('(kicad_pcb (layers (0 "F.Cu" signal) (2 "B.Cu" signal)) (footprint "X:X" (layer "F.Cu") (at 3 4) '
                        '(property "Reference" "X1") (pad "1" np_thru_hole circle (at 0 0) (size 0 0) (drill 0) (layers "*.Cu"))))')
    assert [p["ring"] for p in isolation._Copper(root).pads] == [[(3.0, 4.0)] * 4]


def test_a_hole_whose_size_cannot_be_read_makes_the_proposal_incomplete():
    from kicad_tools.sexp import parse_string

    root = parse_string('(kicad_pcb (layers (0 "F.Cu" signal) (2 "B.Cu" signal)) (footprint "X:X" (layer "F.Cu") (at 0 0) '
                        '(property "Reference" "X1") (pad "1" thru_hole rect (at 0 0) (size 1 1) (layers "*.Cu"))))')
    with pytest.raises(raw_geometry.RawGeometryError, match="footprint X1 pad 1: .*drill"):
        isolation._Copper(root)


def test_a_pad_that_is_not_measured_makes_the_proposal_incomplete(tmp_path):
    pad = ('(pad "1" thru_hole rect (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu") (padstack (mode custom) '
           f'(layer "B.Cu" (shape rect) (size 1 1) (size 5 5))) (uuid "{uuid.uuid4()}"))')
    result = propose(_with_pad(tmp_path, pad, "m"), tmp_path, slots=[{"x1": 140, "y1": 112, "x2": 142, "y2": 112, "width_mm": 1.0, "ends": "round"}])
    assert result["status"] == "incomplete" and "not measured" in result["reason"] and result["revision_token"] is None, result


def test_a_via_on_layers_the_keepout_does_not_cover_is_no_conflict():
    copper = SimpleNamespace(tracks=[], pads=[], courtyards=[], pours=[],
                             vias=[{"center": (5.0, 5.0), "radius": 0.3, "layers": {"B.Cu"}, "uuid": "v1"}])
    rect = {"x": 0, "y": 0, "width": 10, "height": 10}
    on_f = isolation._norm_keepout({"name": "K", "rect": rect, "layers": ["F.Cu"]}, ["F.Cu", "B.Cu"])[0]
    on_b = isolation._norm_keepout({"name": "K", "rect": rect, "layers": ["B.Cu"]}, ["F.Cu", "B.Cu"])[0]
    assert isolation._keepout_conflicts(on_f, copper) == []
    assert [c["kind"] for c in isolation._keepout_conflicts(on_b, copper)] == ["via"]


def test_a_keepout_name_that_exists_on_the_board_is_refused(tmp_path):
    existing = isolation._keepout_node(isolation._norm_keepout(MAINS, ["F.Cu", "B.Cu"])[0])
    out = propose(build(tmp_path, [existing]), tmp_path, keepouts=[{**MAINS, "rect": {"x": 140, "y": 101, "width": 5, "height": 2}}])
    assert out["status"] == "refused" and "exists or is declared twice" in out["reason"]


def _change_an_outer_uuid(root):
    planned = {id(n) for n in _planned_slot_nodes(root)}
    node = next(n for n in root.children if not n.is_atom and n.name == "gr_line" and id(n) not in planned
                and n.find("layer").values[0] == "Edge.Cuts")
    node.find("uuid").set_value(0, "00000000-0000-0000-0000-0000000000aa")


def test_the_outer_outline_id_check_fires_alone(tmp_path, monkeypatch):
    pcb = build(tmp_path)
    proposal = propose(pcb, tmp_path, slots=[SLOT])
    handle = corrupt_writes(monkeypatch, write_layer, "save", sexp_edit(_change_an_outer_uuid), when=in_revision_tmp(tmp_path / "out"))
    monkeypatch.setattr(_self_check, "reload_differences", lambda **_k: {"missing": [], "unexpected": [], "tolerated": []})
    failed = isolation.confirm_keepouts_and_slots(pcb, proposal["revision_token"], drc=lambda p, **_k: CLEAN)
    assert len(handle.hits) == 1 and failed["code"] == "write_not_verified" and "outer outline" in failed["reason"], failed


def _without_uuid(node):
    node.remove(node.find("uuid"))
    return node


def test_an_item_without_a_uuid_is_never_removed_by_matching_other_uuid_less_nodes(tmp_path):
    """KiCad 7 files carry tstamp, not uuid: a slot or keepout with a missing uuid is refused for removal,
    so an empty id can never select the outer outline's own uuid-less lines."""
    nodes = rect_lines(138, 108, 158, 110)
    _without_uuid(nodes[2])
    pcb = build(tmp_path, nodes)
    (slot,) = isolation.propose_keepouts_and_slots(pcb)["existing_slots"]["items"]
    out = propose(pcb, tmp_path, remove_slots=[slot["id"]])
    assert out["status"] == "refused" and "without a uuid" in out["reason"]
    bare = _without_uuid(isolation._keepout_node(isolation._norm_keepout(MAINS, ["F.Cu", "B.Cu"])[0]))
    out = propose(build(tmp_path, [bare], name="k"), tmp_path / "k", remove_keepouts=["MAINS"])
    assert out["status"] == "refused" and "without a uuid" in out["reason"]


def test_an_existing_slot_that_crosses_itself_is_an_outline_problem(tmp_path):
    a, b, c, d = (138, 108), (158, 110), (158, 108), (138, 112)  # a bow tie (unequal lobes: its signed area is not 0)
    out = classify(board_with(tmp_path, [line(a, b, "b0"), line(b, c, "b1"), line(c, d, "b2"), line(d, a, "b3")]))
    assert out.slots == () and any("crosses itself" in p for p in out.problems)
