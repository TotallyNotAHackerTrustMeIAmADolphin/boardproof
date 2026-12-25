"""The readers of a custom pad that use ``raw_geometry.primitive_box`` (the placement hull, the silk check, the edge check
and the CPL centre) measure the copper KiCad draws, or say it is not measured (issue 570).

The pad forms and the oracle (KiCad's own ``pcbnew``) are those of the courtyard check, ``test_courtyard_pad_forms``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from shapely.geometry import Point
from shapely.ops import unary_union

from boardproof import copper_edge, fab_assembly, footprint_silk, placement_anchor, raw_geometry, write_layer
from tests import test_courtyard_pad_forms as forms
from tests._kicad_faults import write_unchecked

kicad = forms.kicad  # the fixture
_CHORD = forms._CHORD
ALL = list(forms.MEASURED)
CUSTOM = [name for name, pad in forms.MEASURED.items() if pad[3] == "custom"]
UNPROVEN = [name for name, (pad, _) in forms.UNMEASURED.items() if pad[3] == "custom"]
FAR = forms._poly((3, 0), (4, 0), (3, 1))  # a polygon away from its pad's anchor


def _straight(pad):
    return [["at", 3, 1, 0] if isinstance(c, list) and c[0] == "at" else c for c in pad]


def _board(*footprints, edge=(-20, -20, 40, 40), inner=()):
    layers = ["layers", ["0", "'F.Cu", "signal"], *inner, ["2", "'B.Cu", "signal"], ["5", "'F.SilkS", "user"], ["25", "'Edge.Cuts", "user"]]
    rect = ["gr_rect", ["start", *edge[:2]], ["end", *edge[2:]], ["stroke", ["width", 0.05], ["type", "solid"]],
            ["fill", "no"], ["layer", "'Edge.Cuts"]]  # fmt: skip
    return forms._node(["kicad_pcb", ["version", 20241229], ["generator", "'pcbnew"], layers, *footprints, rect])


def _placed(ref, *pads, at=(0, 0), attr="smd"):
    return ["footprint", "'L:F", ["layer", "'F.Cu"], ["at", *at], ["property", "'Reference", f"'{ref}", ["at", 0, 0], ["layer", "'F.SilkS"]],
            ["attr", attr], *pads]  # fmt: skip


def test_the_forms_here_are_the_ones_of_the_courtyard_check() -> None:
    assert len(CUSTOM) >= 21 and len(UNPROVEN) >= 20


@pytest.mark.parametrize("name", ALL)
def test_the_placement_hull_holds_the_copper_kicad_draws(kicad, name: str) -> None:
    """In copies turned by 30 degrees, on the front and on the back."""
    _, board, found = kicad
    seen = set()
    for part in placement_anchor.read_parts(write_layer.load(board)):
        uuid = raw_geometry.direct_uuid(part.node)
        form, back, pads = found["board"][uuid]
        if form.removesuffix("-straight") == name:
            seen.add((form, back))
            assert forms._short_by(part.box, forms._box(pads[0][1])) <= _CHORD, (form, back, part.box)
    assert len(seen) == 4


@pytest.mark.parametrize("name", ALL)
def test_the_boxes_of_the_edge_check_hold_the_copper_kicad_draws(kicad, name: str) -> None:
    library, _, found = kicad
    pad = write_layer.load(library / f"{name}.kicad_mod").find("pad")
    root = _board()
    root.append(forms._node(["footprint", "'L:F", ["layer", "'F.Cu"], ["at", 0, 0]]))
    root.children[-1].append(pad)
    (item,) = [i for i in copper_edge._copper(root) if i["kind"] == "pad"]
    grown = item["geom"].buffer(_CHORD)
    assert all(grown.covers(Point(x / 1e6, y / 1e6)) for x, y in found["library"][name][0][1])


@pytest.mark.parametrize("name", ALL)
def test_a_straight_pad_is_measured_no_larger_than_kicad_draws_it(kicad, name: str) -> None:
    library, _, found = kicad
    pad = write_layer.load(library / f"{name}-straight.kicad_mod").find("pad")
    got = raw_geometry.read_pad(pad, (0.0, 0.0), 0.0, "F", None)
    x, y = 3 + got.offset_mm[0], 1 + got.offset_mm[1]
    ours = tuple(v + o for v, o in zip(raw_geometry._hull(raw_geometry.copper_boxes(got)), (x, y, x, y), strict=True))
    real = forms._box(found["library"][f"{name}-straight"][0][1])
    assert forms._short_by(ours, real) <= _CHORD, (ours, real)
    if name in forms.EXACT:
        assert ours == pytest.approx(real, abs=_CHORD)


@pytest.mark.parametrize("name", [n + s for n in CUSTOM for s in ("", "-straight")])
def test_the_silk_check_measures_from_the_copper_kicad_draws(kicad, name: str) -> None:
    library, _, found = kicad
    pad = footprint_silk._Pad(write_layer.load(library / f"{name}.kicad_mod").find("pad"), 0.0)
    assert max(pad.distance((x / 1e6, y / 1e6)) for x, y in found["library"][name][0][1]) <= _CHORD


@pytest.mark.parametrize("kind", UNPROVEN)
def test_a_form_that_is_not_proven_is_not_measured_by_any_reader(kind: str) -> None:
    pad, word = forms.UNMEASURED[kind]
    root = _board(_placed("U1", pad), _placed("U2", forms._pad("rect"), at=(20, 0)))
    for read in (raw_geometry.read_footprints, placement_anchor.read_parts, copper_edge._copper):
        with pytest.raises(raw_geometry.RawGeometryError, match="footprint U1 pad 1 has .*not measured") as caught:
            read(root)
        assert word in str(caught.value)
    assert [p.reference for p in placement_anchor.read_parts(root, {"U2"})] == ["U2"]  # its own part only

    line = ["fp_line", ["start", -30, -30], ["end", -30, -29], ["stroke", ["width", 0.2], ["type", "solid"]], ["layer", "'F.SilkS"]]
    footprint = forms._footprint("F", pad)
    footprint.append(forms._node(line))
    found = footprint_silk.check(footprint, 0.15, 0.15, 1.0)
    assert found["findings"] == [] and len(found["unmeasured"]) == 1, found
    assert word in found["unmeasured"][0]["reason"] and "'1'" in found["unmeasured"][0]["reason"]


@pytest.mark.parametrize("path", ["file", "board"])
def test_the_tools_say_incomplete_for_a_form_that_is_not_proven(tmp_path: Path, path: str) -> None:
    pad, _ = forms.UNMEASURED["arc whose mid is not its middle"]
    if path == "file":
        write_layer.save(forms._footprint("F", pad), tmp_path / "F.kicad_mod")
        assert footprint_silk.check_path(tmp_path / "F.kicad_mod")["status"] == "incomplete"
    else:
        write_layer.save(_board(_placed("U1", pad)), tmp_path / "b.kicad_pcb")
        found = copper_edge.find_copper_outside_edge(tmp_path / "b.kicad_pcb")
        assert found["status"] == "incomplete" and "U1 pad 1" in found["reason"]


def test_silk_over_an_arc_of_a_polygon_is_found() -> None:
    pad = _straight(forms._custom("rect", (1, 1), forms._poly((0, 0), forms.ARC, (0.5, 0.5))))
    footprint = forms._footprint("F", pad)
    footprint.append(forms._node(["fp_line", ["start", -2, 4], ["end", -2, 5], ["stroke", ["width", 0.2], ["type", "solid"]], ["layer", "'F.SilkS"]]))
    found = footprint_silk.check(footprint, 0.15, 0.15, 1.0)["findings"]
    assert [(f["check"], f["pad"]) for f in found] == [("silk_to_pad", "1")] and found[0]["gap_mm"] < 0


def test_silk_beside_an_open_primitive_counts_the_default_stroke() -> None:
    """The ring of an unfilled circle without a width reaches 0.05 mm past its radius: 0.12 mm of gap, not 0.17."""
    pad = _straight(forms._custom("rect", (0.1, 0.1), ["gr_circle", ["center", 0, 0], ["end", 1, 0], ["width", 0], ["fill", "no"]]))
    footprint = forms._footprint("F", pad)
    x = 3 + 1 + 0.17 + 0.1
    footprint.append(forms._node(["fp_line", ["start", x, 0], ["end", x, 2], ["stroke", ["width", 0.2], ["type", "solid"]], ["layer", "'F.SilkS"]]))
    found = footprint_silk.check(footprint, 0.15, 0.15, 1.0)["findings"]
    assert [f["gap_mm"] for f in found] == [pytest.approx(0.12, abs=1e-6)]


def test_an_anchor_over_the_board_edge_is_found_when_its_primitives_are_not() -> None:
    """The box of the primitives alone left the anchor out."""
    board = _board(_placed("U1", _straight(forms._custom("rect", (1, 1), FAR))), edge=(3, -20, 40, 40))
    items = [i for i in copper_edge._copper(board) if i["kind"] == "pad"]
    assert items[0]["geom"].bounds == pytest.approx((2.5, 0.5, 7, 2))
    assert items[0]["geom"].area == pytest.approx(2.0)  # two boxes, not one round both


def test_a_through_hole_part_is_centred_on_the_whole_custom_pad() -> None:
    pad = _straight(forms._through("custom", (1, 1), ["options", ["clearance", "outline"], ["anchor", "rect"]], ["primitives", FAR]))
    footprint = forms._node(_placed("J1", pad, attr="through_hole"))
    assert fab_assembly._centroid_offset(footprint, (0.0, 0.0), 0.0, "J1") == pytest.approx((3 + 1.75, 1 + 0.25))  # -0.5..4, -0.5..1


def test_a_drill_offset_does_not_move_the_centre_of_a_through_hole_part() -> None:
    """The centre is taken at the holes, where the leads stand (issue 603); the copper of pad 2 lies 0.5 mm further right."""
    pads = [["pad", f"'{n}", "thru_hole", "rect", ["at", x, 0], ["size", 1, 1], ["drill", 0.4, *extra], ["layers", "'*.Cu"]]
            for n, x, extra in ((1, 0, []), (2, 5, [["offset", 0.5, 0]]))]
    footprint = forms._node(_placed("J1", *pads, attr="through_hole"))
    assert fab_assembly._centroid_offset(footprint, (0.0, 0.0), 0.0, "J1") == pytest.approx((2.5, 0.0))


def test_a_round_anchor_without_primitives_has_the_diameter_size_x() -> None:
    options = ["options", ["clearance", "outline"], ["anchor", "circle"]]
    for size, box in (((1, 0.4), (-0.5, -0.5, 0.5, 0.5)), ((1, 1), None)):  # None: the size says it all
        pad = forms._node(forms._pad("custom", size, options, ["primitives"]))
        assert raw_geometry.read_pad(pad, (0.0, 0.0), 0.0, "F", None).custom_box == box
    pad = forms._node(forms._pad("rect", (1, 0.4)))
    assert raw_geometry.read_pad(pad, (0.0, 0.0), 0.0, "F", None).custom_box is None


@pytest.mark.parametrize("shape", ["custom", "circle"])
def test_primitives_of_a_padstack_layer_are_not_measured(shape: str) -> None:
    """The back copper of this pad is the polygon, 3 mm beyond the front's (``pcbnew`` 10.0.9)."""
    options = ["options", ["clearance", "outline"], ["anchor", "rect"]]
    back = ["layer", "'B.Cu", ["shape", "custom"], ["size", 1, 1], options, ["primitives", FAR]]
    stack = ["padstack", ["mode", "front_inner_back"], ["layer", "'Inner", ["shape", "circle"], ["size", 1, 1]], back]
    own = [options, ["primitives", forms.SMALL]] if shape == "custom" else []
    pad = forms._through(shape, (1, 1), *own, stack)
    for read in (raw_geometry.read_footprints, placement_anchor.read_parts, copper_edge._copper):
        with pytest.raises(raw_geometry.RawGeometryError, match="footprint U1 pad 1 has primitives on its padstack layer 'B.Cu': .*not measured"):
            read(_board(_placed("U1", pad)))
    back[-1] = ["primitives"]
    assert raw_geometry.read_footprints(_board(_placed("U1", pad)))[0].pads[0].copper_on("B.Cu").shape == "custom"


def _layer(shape, size, *extra):
    return [["shape", shape], ["size", *size], *extra]


ROUND = ["options", ["clearance", "outline"], ["anchor", "circle"]]
# the front pad's size and drill offset, the back layer
STACKS = {
    "round anchor": ((1, 0.4), None, _layer("custom", (1, 0.4), ROUND)),
    "round anchor, no primitive": ((1, 0.4), None, _layer("custom", (1, 0.4), ROUND, ["primitives"])),
    "default anchor": ((1, 0.4), None, _layer("custom", (1, 0.4))),
    "wide circle": ((1, 0.4), None, _layer("circle", (1, 0.4))),
    "trapezoid": ((1, 1), None, _layer("trapezoid", (1, 1), ["rect_delta", 0, 0.6])),
    "trapezoid, both deltas": ((1, 1), None, _layer("trapezoid", (1, 1), ["rect_delta", 0.4, 0.4])),
    "own offset": ((1, 1), None, _layer("rect", (1, 1), ["offset", 0.5, 0.2])),
    "offset of the front only": ((1, 1), (0.5, 0.2), _layer("rect", (1, 1))),
    "two offsets": ((1, 1), (0.5, 0.2), _layer("rect", (1, 1), ["offset", -0.3, 0])),
}  # fmt: skip


def _stacked(name, mode, angle=0):
    size, offset, layer = STACKS[name]
    inner = [["layer", "'Inner", ["shape", "circle"], ["size", 1, 1]]] if mode == "front_inner_back" else []
    pad = forms._through("rect", size, ["padstack", ["mode", mode], *inner, ["layer", "'B.Cu", *layer]])
    drill = ["drill", 0.4, *([["offset", *offset]] if offset else [])]
    return [["at", 3, 1, angle] if isinstance(c, list) and c[0] == "at" else drill if isinstance(c, list) and c[0] == "drill" else c for c in pad]


@pytest.fixture(scope="module")
def stacks(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("stacks")
    library = tmp / "stacks.pretty"
    library.mkdir()
    for index, name in enumerate(STACKS):
        for mode in ("front_inner_back", "custom"):
            write_unchecked(forms._footprint("F", _stacked(name, mode, 20)), library / f"{index}-{mode}.kicad_mod")
    forms._kicad_loads(library, tmp)
    script = Path(__file__).with_name("_pcbnew_pad_copper.py")
    return forms._kicad_oracle._run_pcbnew_script(forms._kicad_python(), script, [library, tmp / "s.kicad_pcb"], tmp)["library"]


@pytest.mark.parametrize("mode", ["front_inner_back", "custom"])
@pytest.mark.parametrize("name", STACKS)
def test_the_edge_check_holds_the_copper_of_every_padstack_layer(stacks, name: str, mode: str) -> None:
    root = _board(["footprint", "'L:F", ["layer", "'F.Cu"], ["at", 0, 0], _stacked(name, mode, 20)], inner=[["4", "'In1.Cu", "signal"]])
    grown = unary_union([i["geom"] for i in copper_edge._copper(root) if i["kind"] == "pad"]).buffer(_CHORD)
    points = stacks[f"{list(STACKS).index(name)}-{mode}"][0][1]
    assert points and all(grown.covers(Point(x / 1e6, y / 1e6)) for x, y in points)


def test_a_back_layer_over_the_board_edge_is_a_finding(tmp_path: Path) -> None:
    """KiCad's DRC reports copper_edge_clearance here; the size of the layer ends 0.1 mm before the edge."""
    write_layer.save(_board(_placed("U1", _stacked("round anchor", "front_inner_back")), edge=(-20, 0.7, 40, 40)), tmp_path / "b.kicad_pcb")
    found = copper_edge.find_copper_outside_edge(tmp_path / "b.kicad_pcb")
    assert found["status"] == "complete" and [f["layer"] for f in found["findings"]] == ["B.Cu"], found


@pytest.mark.parametrize("layer", [
    _layer("star", (1, 1)), _layer("rect", (1, 1), ["grow", 1]), _layer("rect", (1, 1), ["offset", 1]),
    _layer("rect", (1, 1), ["offset", 0, 0], ["offset", 1, 0]), _layer("custom", (1, 1), ["options", ["anchor", "oval"]]),
    _layer("trapezoid", (1, 1), ["rect_delta", 1]),
    _layer("rect", (1, 1), ["size", 5, 5]), _layer("rect", (1, 1), ["shape", "circle"]),
])  # fmt: skip
def test_a_padstack_layer_that_is_not_proven_is_not_measured_by_the_edge_check(layer) -> None:
    stack = ["padstack", ["mode", "custom"], ["layer", "'B.Cu", *layer]]
    root = _board(_placed("U1", _straight(forms._through("rect", (1, 1), stack))))
    assert raw_geometry.read_footprints(root)  # a reader that needs no box still reads the board
    with pytest.raises(raw_geometry.RawGeometryError, match="pad 1 of U1 on B.Cu has .*not measured"):
        copper_edge._copper(root)


def test_a_front_shape_that_is_not_proven_has_no_box() -> None:
    for pad in (forms._pad("star"), forms._pad("trapezoid", (2, 1), ["rect_delta", 1])):
        with pytest.raises(raw_geometry.RawGeometryError, match="pad 1.*not measured"):
            placement_anchor.read_parts(_board(_placed("U1", pad)))


REPEATED = {
    "size": forms._pad("rect", (2, 1), ["size", 5, 5]),
    "drill": forms._pad("rect", (2, 1), forms._offset(1, 0), forms._offset(3, 0)),
    "offset": forms._pad("rect", (2, 1), ["drill", ["offset", 0, 0], ["offset", 1, 0]]),
    "rect_delta": forms._pad("trapezoid", (2, 1), ["rect_delta", 0, 0], ["rect_delta", 0, 0.5]),
    "at": forms._pad("rect", (2, 1), ["at", 9, 9]),
    "layers": forms._pad("rect", (2, 1), ["layers", "'B.Cu"]),
}  # fmt: skip


@pytest.mark.parametrize("token", REPEATED)
def test_a_pad_with_a_repeated_geometry_token_is_not_measured(token: str) -> None:
    """KiCad takes the last one; the first alone gave a box that was too small."""
    root = _board(_placed("U1", REPEATED[token]))
    for read in (raw_geometry.read_footprints, placement_anchor.read_parts, copper_edge._copper):
        with pytest.raises(raw_geometry.RawGeometryError, match=f"pad 1.* repeated {token}"):
            read(root)
    found = footprint_silk.check(forms._footprint("F", REPEATED[token]), 0.15, 0.15, 1.0)
    assert [f"repeated {token}" in u["reason"] for u in found["unmeasured"]] == [True]


def test_the_primitives_of_the_front_are_not_on_the_back_layer() -> None:
    stack = ["padstack", ["mode", "custom"], ["layer", "'B.Cu", *_layer("rect", (1, 1))]]
    pad = forms._through("custom", (1, 1), ["options", ["clearance", "outline"], ["anchor", "rect"]], ["primitives", FAR], stack)
    bounds = {i["layer"]: i["geom"].bounds for i in copper_edge._copper(_board(_placed("U1", _straight(pad)))) if i["kind"] == "pad"}
    assert bounds["B.Cu"] == pytest.approx((2.5, 0.5, 3.5, 1.5)) and bounds["F.Cu"] == pytest.approx((2.5, 0.5, 7, 2))


def test_a_footprint_with_a_repeated_position_is_not_read() -> None:
    """KiCad places it at the last one."""
    footprint = _placed("U1", forms._pad("rect"))
    footprint.append(["at", 7, 7])
    with pytest.raises(raw_geometry.RawGeometryError, match="footprint U1 has a repeated at"):
        raw_geometry.read_footprints(_board(footprint))
