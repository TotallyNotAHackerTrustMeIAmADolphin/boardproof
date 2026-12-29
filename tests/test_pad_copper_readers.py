"""Every reader that asks how far a pad's copper reaches uses the measure of ``raw_geometry`` (issue 603).

The oracle is KiCad's own ``pcbnew``: the outline points of each pad form of ``test_courtyard_pad_forms`` and of each
padstack layer of ``test_custom_pad_box``. A reader may say that it does not know; it never says such a point is clear.
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from shapely.geometry import Point, Polygon

from boardproof import (
    board_window, connector_pin_labels, copper_shorts, footprint_silk, isolation, raw_geometry, reference_text_placement, rung_backends, schematic_import,
    track_jogs, write_layer,
)  # fmt: skip
from tests import test_courtyard_pad_forms as forms
from tests import test_custom_pad_box as box
from tests import test_neck_pad_limits_ticket29 as neck
from tests.test_neck_pad_entry_protocol6 import _add, _by_width, _classify

kicad, stacks = forms.kicad, box.stacks  # the fixtures
neck_board = neck.board
FOUR = tuple((name, "") for name in ("F.Cu", "In1.Cu", "In2.Cu", "B.Cu"))
LAYERS = [name for name, _ in FOUR]
EPS = 2e-6  # KiCad's outline points are whole nanometres
NAMES = [n + s for n in forms.MEASURED for s in ("", "-straight")]
STACKED = [(name, mode) for name in box.STACKS for mode in ("front_inner_back", "custom")]


def _pad(node, copper=FOUR):
    return raw_geometry.read_pad(node, (0.0, 0.0), 0.0, "F", copper)


def _never_clear(pad, points):
    """Each point moved towards the pad by the tolerance: a nanometre's rounding, or the chords KiCad draws a polygon's arc with."""
    assert points
    off, (cx, cy) = forms._CHORD if pad.shape == "custom" else EPS, raw_geometry.front_centre(pad)
    for x, y in ((x / 1e6, y / 1e6) for x, y in points):
        near = 1 - min(off / (math.dist((x, y), (cx, cy)) or off), 1.0)
        x, y = cx + (x - cx) * near, cy + (y - cy) * near
        assert any(raw_geometry.pad_covers(pad, layer, (x, y)) is not False for layer in LAYERS), (x, y)
        gaps = [track_jogs._pad_distance(pad, layer, (x, y), (x, y)) for layer in LAYERS]
        assert min(g[0] if isinstance(g, tuple) else math.inf if g is None else g for g in gaps) <= EPS, (x, y, gaps)
        gaps = [schematic_import._segment_gap(pad, layer, (x, y), (x + 1e-7, y)) for layer in LAYERS]
        assert any(g is None or g <= EPS for g in gaps), (x, y, gaps)
    ring = Polygon(raw_geometry.pad_ring(pad)).buffer(off)
    assert all(ring.covers(Point(x / 1e6, y / 1e6)) for x, y in points)


@pytest.mark.parametrize("name", NAMES)
def test_no_reader_calls_a_point_of_the_copper_clear(kicad, name: str) -> None:
    library, _, found = kicad
    _never_clear(_pad(write_layer.load(library / f"{name}.kicad_mod").find("pad")), found["library"][name][0][1])


@pytest.mark.parametrize(("name", "mode"), STACKED)
def test_no_reader_calls_a_point_of_a_padstack_layer_clear(stacks, name: str, mode: str) -> None:
    pad = _pad(forms._node(box._stacked(name, mode, 20)))
    _never_clear(pad, stacks[f"{list(box.STACKS).index(name)}-{mode}"][0][1])


LATE = {f"{shape[1]}, {k}, {'late' if late else 'early'} shape": [*([] if late else [shape]), ["size", *size], *extra, *tokens, *([shape] if late else [])]
        for k, tokens in forms._CHAMFERS.items() for late in (False, True)
        for shape, size, extra in ((["shape", "trapezoid"], (1, 1), [["rect_delta", 0, 0.9]]), (["shape", "circle"], (1, 2), []))}  # fmt: skip


def test_no_reader_calls_a_chamfered_padstack_layer_clear_whatever_the_order(tmp_path: Path) -> None:
    """KiCad takes the tokens in the order they stand: a (shape) after the chamfer wins."""
    library = tmp_path / "l.pretty"
    library.mkdir()
    pads = {}
    for index, layer in enumerate(LATE.values()):
        pad = forms._through("rect", (1, 1), ["padstack", ["mode", "custom"], ["layer", "'B.Cu", *layer]])
        write_layer.save(forms._footprint("F", pad), library / f"{index}.kicad_mod")
        pads[str(index)] = pad
    script = Path(__file__).with_name("_pcbnew_pad_copper.py")
    found = forms._kicad_oracle._run_pcbnew_script(forms._kicad_python(), script, [library, tmp_path / "b.kicad_pcb"], tmp_path)["library"]
    assert len(found) == len(LATE)
    for index, pad in pads.items():
        _never_clear(_pad(forms._node(pad)), found[index][0][1])


@pytest.mark.parametrize("name", forms.CHAMFERED)
def test_the_silk_check_measures_from_the_copper_of_a_chamfered_pad(kicad, name: str) -> None:
    library, _, found = kicad
    pad = footprint_silk._Pad(write_layer.load(library / f"{name}.kicad_mod").find("pad"), 0.0)
    assert max(pad.distance((x / 1e6, y / 1e6)) for x, y in found["library"][name][0][1]) <= forms._CHORD


@pytest.mark.parametrize("shape", ["rect", "circle", "oval", "roundrect"])
def test_the_width_reader_draws_no_chamfered_pad(shape: str) -> None:
    from boardproof.copper_width import _pad_shape

    pad = _pad(parse_string(f'(pad "1" smd {shape} (at 0 0) (size 1 1) (chamfer_ratio 0.4) (layers "F.Cu"))'))
    with pytest.raises(raw_geometry.RawGeometryError, match="chamfered"):
        _pad_shape(pad, "F.Cu")


TRAPEZOID = '(pad "1" smd trapezoid (at 0 0) (size 1 1) (rect_delta 0 0.9) (layers "F.Cu"))'  # 1.9 mm wide at one end


def test_a_point_in_the_wide_end_of_a_trapezoid_is_not_known_and_a_far_one_is_clear() -> None:
    pad = _pad(parse_string(TRAPEZOID))
    assert [raw_geometry.pad_covers(pad, "F.Cu", (x, 0.45)) for x in (0.9, -0.9, 1.2)] == [None, None, False]
    assert schematic_import._segment_gap(pad, "F.Cu", (0.9, 0.45), (0.9, 0.46)) is None
    assert schematic_import._segment_gap(pad, "F.Cu", (1.2, 0.45), (1.2, 0.46)) == math.inf


def test_each_padstack_layer_is_measured_at_its_own_offset() -> None:
    pad = _pad(forms._node(box._stacked("two offsets", "custom")))  # at (3, 1), 1 x 1: front +0.5 +0.2, back -0.3 0
    inside, only_front = (2.25, 1.0), (3.9, 1.0)
    assert [raw_geometry.pad_covers(pad, layer, inside) for layer in ("F.Cu", "B.Cu")] == [False, True]
    assert [raw_geometry.pad_covers(pad, layer, only_front) for layer in ("F.Cu", "B.Cu")] == [True, False]
    assert track_jogs._pad_distance(pad, "B.Cu", inside, inside) == pytest.approx(0.0, abs=1e-9)
    assert track_jogs._pad_distance(pad, "B.Cu", only_front, only_front) == pytest.approx(0.7)
    assert schematic_import._pad_gap(pad, "B.Cu", only_front) == pytest.approx(0.7)
    from boardproof.copper_width import _pad_shape

    assert _pad_shape(pad, "B.Cu").bounds == pytest.approx((2.2, 0.5, 3.2, 1.5))


@pytest.mark.parametrize("text", [
    '(pad "1" smd star (at 0 0) (size 1 1) (layers "F.Cu"))',
    '(pad "1" smd trapezoid (at 0 0) (size 1 1) (rect_delta 1) (layers "F.Cu"))',
])  # fmt: skip
def test_copper_that_is_not_measured_is_never_clear_at_any_distance(text: str) -> None:
    pad = _pad(parse_string(text))
    assert raw_geometry.pad_reach(pad) == math.inf
    assert raw_geometry.pad_covers(pad, "F.Cu", (50.0, 0.0)) is None
    assert raw_geometry.pad_covers(pad, "B.Cu", (0.0, 0.0)) is False  # its layers say so
    assert schematic_import._segment_gap(pad, "F.Cu", (50.0, 0.0), (51.0, 0.0)) is None
    assert track_jogs._pad_distance(pad, "F.Cu", (50.0, 0.0), (51.0, 0.0)) == (-math.inf,)


CHAMFERS = ["(chamfer_ratio 0.4)", "(chamfer top_left)", "(chamfer_ratio 0.4) (chamfer top_left)"]


@pytest.mark.parametrize("chamfer", CHAMFERS)
@pytest.mark.parametrize("shape", ["rect", "circle", "oval", "roundrect"])
def test_a_chamfer_token_leaves_the_outline_unknown_on_the_front_and_on_a_padstack_layer(shape: str, chamfer: str) -> None:
    front = _pad(parse_string(f'(pad "1" smd {shape} (at 0 0) (size 1 2) {chamfer} (layers "F.Cu"))'))
    assert raw_geometry.pad_covers(front, "F.Cu", (0.45, 0.95)) is None
    stack = _pad(parse_string(f'(pad "1" thru_hole rect (at 0 0) (size 1 2) (drill 0.3) (layers "*.Cu") (padstack (mode custom) '
                              f'(layer "B.Cu" (shape {shape}) (size 1 2) {chamfer})))'))
    assert raw_geometry.pad_covers(stack, "B.Cu", (0.45, 0.95)) is None
    assert raw_geometry.pad_covers(stack, "F.Cu", (0.45, 0.95)) is True


# --- the tools that call them ---------------------------------------------------------------------------------------

ODD = '(footprint "X:Y" (layer "F.Cu") (uuid "00000000-0000-4000-8000-00000000abcd") (at 160 90 0) {pad})'


def _odd(shape: str) -> str:
    return ODD.format(pad=f'(pad "1" smd {shape} (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "VCC") (uuid "00000000-0000-4000-8000-00000000abce"))')


def test_a_track_in_the_wide_end_of_a_foreign_trapezoid_is_not_called_clear(tmp_path: Path) -> None:
    from tests.test_track_jogs import board as led
    from tests.test_track_jogs import seg

    pad = _odd("trapezoid").replace("(size 1 1)", "(size 1 1) (rect_delta 0 0.9)")
    report = copper_shorts.find_copper_shorts(led(tmp_path / "a", pad, seg(161.15, 90.4, 165, 90.4, net=3)))  # 0.2 mm from the copper
    assert report["unproven"] and report["status"] != "none_found", report
    window = {"layers": ["F.Cu"], "x_min": 160.8, "y_min": 90.3, "x_max": 160.9, "y_max": 90.45}
    report = board_window.query_board_window(led(tmp_path / "b", pad), [window])
    assert [i["kind"] for i in report["windows"][0]["items"]] == ["pad"], report


# KiCad loads it and takes the second size; the readers here do not measure such a layer
TWICE = '(padstack (mode custom) (layer "B.Cu" (shape rect) (size 1 1) (size 5 5)))'


def test_a_pad_that_is_not_measured_makes_the_tools_say_so(tmp_path: Path) -> None:
    from tests.test_track_jogs import board as led
    from tests.test_track_jogs import seg

    odd = ODD.format(pad=f'(pad "1" thru_hole rect (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu") {TWICE} (net 3 "GND") '
                         '(uuid "00000000-0000-4000-8000-00000000abce"))')
    jog = [seg(140, 80, 145, 80, "B.Cu"), seg(145, 80, 145.5, 80.5, "B.Cu"), seg(145.5, 80.5, 150, 80.5, "B.Cu")]
    pcb = led(tmp_path, odd, *jog)  # 10 mm away from the pad
    report = copper_shorts.find_copper_shorts(pcb)
    assert report["status"] == "incomplete" and any("near pad ?.1 on B.Cu" in u for u in report["unproven"]), report
    report = track_jogs.find_track_jogs(pcb)  # its copper may lie on the joint, so the joint is not judged
    assert report["status"] == "incomplete" and report["findings"] == [], report
    window = {"layers": ["F.Cu"], "x_min": 0, "y_min": 0, "x_max": 1, "y_max": 1}
    report = board_window.query_board_window(pcb, [window])
    assert report["status"] == "error" and "footprint ? pad 1 on B.Cu" in report["reason"] and "not measured" in report["reason"], report


def test_the_isolation_reader_holds_the_copper(kicad) -> None:
    library, _, found = kicad
    for name in NAMES:
        root = box._board(["footprint", "'L:F", ["layer", "'F.Cu"], ["at", 0, 0]])
        next(c for c in root.children if not c.is_atom and c.name == "footprint").append(write_layer.load(library / f"{name}.kicad_mod").find("pad"))
        (pad,) = isolation._Copper(root).pads
        grown = Polygon(pad["ring"]).buffer(forms._CHORD)
        assert all(grown.covers(Point(x / 1e6, y / 1e6)) for x, y in found["library"][name][0][1]), name
    with pytest.raises(raw_geometry.RawGeometryError, match="U1 pad 1.*not measured"):
        isolation._Copper(box._board(box._placed("U1", forms._pad("star"))))


@pytest.mark.parametrize("name", ["trapezoid_other_axis", "wide_circle", "tall_circle", "tall_circle_chamfer_ratio", "round_anchor"])
def test_the_two_label_tools_hold_the_copper(kicad, name: str) -> None:
    library, _, found = kicad
    root = box._board(["footprint", "'L:F", ["layer", "'F.Cu"], ["at", 0, 0]])
    fp = next(c for c in root.children if not c.is_atom and c.name == "footprint")
    fp.append(write_layer.load(library / f"{name}.kicad_mod").find("pad"))
    copper = raw_geometry.board_copper_layers(root)
    (text,) = reference_text_placement._pad_geoms(fp, (0.0, 0.0, 0.0), copper, "F.SilkS", None)
    ((_, label),) = connector_pin_labels._side_view(root, "front", set())["pads"]
    for x, y in found["library"][name][0][1]:
        assert text.buffer(EPS).covers(Point(x / 1e6, y / 1e6)) and label.buffer(EPS).covers(Point(x / 1e6, y / 1e6))


def test_a_pad_that_is_not_measured_leaves_every_hole_of_its_side_open(tmp_path: Path) -> None:
    from tests import test_pad_vias as pv

    odd = pv.ep("1 1", extra="(rect_delta 0 0.2) " + TWICE, shape="trapezoid")
    report = pv.check(pv.board(tmp_path, pv.part("U1", odd), pv.part("U2", pv.ep(), at="120 80"), pv.via(140, 60)))
    assert report["status"] == "incomplete" and report["unmeasured"][0]["item"] == "U1.9 (front)", report


# --- the neck judgement of the rung runner ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["polygon", "polygon_open_zero_width"])
def test_the_neck_box_is_the_copper_kicad_draws(kicad, name: str) -> None:
    library, _, found = kicad
    node = write_layer.load(library / f"{name}-straight.kicad_mod").find("pad")
    real = forms._box(found["library"][f"{name}-straight"][0][1], at=(3, 1))
    assert rung_backends._pad_local_box(node) == pytest.approx(real, abs=forms._CHORD)


@pytest.mark.parametrize(("tokens", "half"), [
    ("", 0.0), ("(width 0)", 0.0), ("(width 0) (fill yes)", 0.0), ("(fill no)", 0.05), ("(width 0) (fill no)", 0.05), ("(width 0) (fill none)", 0.05),
    ("(width 0.2) (fill no)", 0.1), ("(stroke (width 0.3) (type solid)) (fill yes)", 0.15), ("(stroke (width 0) (type solid)) (fill no)", 0.05),
])  # fmt: skip
def test_the_neck_box_counts_the_line_width_in_every_way_it_is_written(tokens: str, half: float) -> None:
    pad = parse_string('(pad "1" smd custom (at 0 0) (size 0.2 0.2) (layers "F.Cu") (options (clearance outline) (anchor rect)) '
                       f'(primitives (gr_poly (pts (xy -1 -0.5) (xy 1 -0.5) (xy 1 0.5) (xy -1 0.5)) {tokens})))')
    assert rung_backends._pad_local_box(pad) == pytest.approx((-1 - half, -0.5 - half, 1 + half, 0.5 + half))
    assert rung_backends._pad_radius(pad) == pytest.approx(math.hypot(1 + half, 0.5 + half))


def test_the_reach_of_an_unread_primitive_counts_the_default_line_width() -> None:
    assert rung_backends._primitive_reach(parse_string("(gr_line (start 0 0) (end 1 0))")) == pytest.approx(1.05)
    assert rung_backends._primitive_reach(parse_string("(gr_line (start 0 0) (end 1 0) (width 0.1) (width 9))")) == math.inf


def _open_contact(board_path: Path, size: str, points: str, neighbour: str, track=neck.TRACK, wall: str | None = None) -> None:
    """``wall``: y of a second neighbour on the other side; both are then long enough that no 0.4 mm copper reaches the
    pad, so a neck can be proven forced (issue 768)."""
    wide = "0.8" if wall is None else "2.4"
    other = "" if wall is None else f' (pad "3" smd rect (at 0 {wall}) (size {wide} 0.3) (layers "F.Cu") (net 8 "GND"))'
    root = write_layer.load(board_path)
    xy = " ".join(f"(xy {p})" for p in points.split(","))
    root.children.append(parse_string(
        '(footprint "TEST:TP" (layer "F.Cu") (at 120 120) (property "Reference" "TP1") '
        f'(pad "1" smd custom (at 0 0) (size {size}) (layers "F.Cu") (net 1 "+3V3") (options (clearance outline) (anchor rect)) '
        f'(primitives (gr_poly (pts {xy}) (fill no)))) '
        f'(pad "2" smd rect (at 0 {neighbour}) (size {wide} 0.3) (layers "F.Cu") (net 8 "GND")){other})'))
    write_layer.save(root, board_path)
    _add(board_path, track)


def test_a_neck_is_not_forced_when_the_default_line_width_makes_the_pad_wide_enough(neck_board) -> None:
    """Copper y -0.25..0.15 (0.40 mm), gap 0.21: limit 0.42 >= 0.4. Without the line width 0.37: PASS (necked) for a FAIL."""
    _open_contact(neck_board, "0.8 0.3", "-0.3 -0.2,0.3 -0.2,0.3 0,-0.3 0", "0.51")
    assert _by_width(_classify(neck_board)) == [(0.15, "fail", "not_forced_by_pad_geometry")]


def test_a_neck_is_forced_when_the_default_line_width_takes_the_gap(neck_board) -> None:
    """Copper y -0.15..0.25, gap 0.19: limit 0.38 < 0.4. Without the line width 0.43: a FAIL for a PASS (necked)."""
    _open_contact(neck_board, "0.8 0.3", "-0.3 0,0.3 0,0.3 0.2,-0.3 0.2", "0.59", wall="-0.49")
    items = _classify(neck_board)
    assert _by_width(items) == [(0.15, "necked", "forced_neck")]
    assert items[0]["neck_pad_limit_mm"] == pytest.approx(0.38)


def test_the_length_of_a_neck_starts_at_the_edge_kicad_draws(neck_board) -> None:
    """The copper ends at x = -0.65, so the neck is 1.98 mm long and not 2.03 (bound 2.0)."""
    _open_contact(neck_board, "0.8 0.2", "-0.6 -0.04,0 -0.04,0 0.04,-0.6 0.04", "0.4", [((120.0, 120.0), (120.0 - 2.63, 120.0), 0.15)],
                  wall="-0.4")
    items = _classify(neck_board)
    assert _by_width(items) == [(0.15, "necked", "forced_neck")]
    assert items[0]["neck_distance_mm"] == pytest.approx(1.98)
