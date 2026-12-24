"""Library silkscreen measurement (issue 275): silk to own pad, unprintable silk features.

Footprints are built as S-expression trees and saved through the write layer (never hand-written
files). Pad 1 is 1 x 1 mm at the origin unless a test says otherwise, so its right edge is x = 0.5.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.schema import PCB
from kicad_tools.sexp import SExp, parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import footprint_silk as fs
from tests import _kicad_faults as faults
from boardproof import write_layer
from boardproof.toolsets import library as library_toolset

_n, _s, _sym = write_layer.number, write_layer.string, write_layer.symbol
LIMITS = {"silk_to_pad_mm": 0.15, "min_line_width_mm": 0.15, "min_text_height_mm": 1.0}


def pad(number="1", shape="rect", at=(0, 0), size=(1, 1), angle=None, layers=("F.Cu", "F.Mask"), kind="smd", extra=()):
    xy = [_n(at[0]), _n(at[1])] + ([_n(angle)] if angle is not None else [])
    return SExp.list(
        "pad", _s(number), _sym(kind), _sym(shape), SExp.list("at", *xy), SExp.list("size", _n(size[0]), _n(size[1])),
        SExp.list("layers", *[_s(x) for x in layers]), *extra,
    )  # fmt: skip


def stroke(w):
    return SExp.list("stroke", SExp.list("width", _n(w)), SExp.list("type", _sym("solid")))


def line(a, b, w=0.15, layer="F.SilkS"):
    return SExp.list("fp_line", SExp.list("start", _n(a[0]), _n(a[1])), SExp.list("end", _n(b[0]), _n(b[1])), stroke(w), SExp.list("layer", _s(layer)))


def vline(x, w=0.15, layer="F.SilkS"):
    return line((x, -3), (x, 3), w, layer)


def circle(c, r, w, filled=False, layer="F.SilkS"):
    return SExp.list(
        "fp_circle", SExp.list("center", _n(c[0]), _n(c[1])), SExp.list("end", _n(c[0] + r), _n(c[1])), stroke(w),
        SExp.list("fill", _sym("solid" if filled else "none")), SExp.list("layer", _s(layer)),
    )  # fmt: skip


def text(kind, content, h, thickness, layer="F.SilkS"):
    font = [SExp.list("size", _n(h), _n(h))] + ([SExp.list("thickness", _n(thickness))] if thickness is not None else [])
    return SExp.list(
        "property", _s(kind), _s(content), SExp.list("at", _n(0), _n(-3), _n(0)), SExp.list("layer", _s(layer)),
        SExp.list("effects", SExp.list("font", *font)),
    )  # fmt: skip


def footprint(*items, name="FP") -> SExp:
    return SExp.list("footprint", _s(name), SExp.list("version", _n(20241229)), SExp.list("layer", _s("F.Cu")), *items)


def measure(*items, **limits) -> dict:
    return fs.check(footprint(*items), limits.get("s", 0.15), limits.get("w", 0.15), limits.get("h", 1.0))


def gaps(result: dict) -> list[float]:
    return [f["gap_mm"] for f in result["findings"] if f["check"] == "silk_to_pad"]


# a vertical line of width 0.15 whose near edge is d from the pad edge (x = 0.5) is centred at 0.5 + d + 0.075
def at_gap(d: float) -> SExp:
    return vline(0.5 + d + 0.075)


def test_peers_silk_inside_the_rule_is_listed_with_its_gap() -> None:
    result = measure(pad(), at_gap(0.10))
    assert gaps(result) == [pytest.approx(0.10, abs=1e-4)]
    f = result["findings"][0]
    assert f["pad"] == "1" and f["required_mm"] == 0.15 and f["approximate"] is False


@pytest.mark.parametrize("d, flagged", [(0.145, True), (0.15, False), (0.16, False), (0.0, True)])
def test_the_gap_threshold_is_strict(d: float, flagged: bool) -> None:
    assert bool(gaps(measure(pad(), at_gap(d)))) is flagged


def test_a_line_crossing_a_pad_is_an_overlap_with_a_negative_gap() -> None:
    result = measure(pad(), line((-2, 0), (2, 0), 0.15))  # both ends outside the pad
    assert gaps(result) == [pytest.approx(-0.075, abs=1e-4)]


def test_a_roundrect_corner_is_measured_exactly_not_as_a_box() -> None:
    dot = line((0.6, 0.6), (0.6, 0.6), 0.15)
    rr = pad(shape="roundrect", extra=(SExp.list("roundrect_rratio", _n(0.25)),))
    assert gaps(measure(rr, dot)) == []  # corner centre (0.25, 0.25), r 0.25: gap 0.170
    assert len(gaps(measure(pad(), dot))) == 1  # a square corner: gap 0.066


def test_circle_and_oval_pads_are_measured_exactly() -> None:
    dot = line((0.6, 0.6), (0.6, 0.6), 0.15)
    assert gaps(measure(pad(shape="circle"), dot)) == []  # hypot(.6,.6) - .5 - .075 = 0.274
    near = line((0.0, 0.65), (0.0, 0.65), 0.15)  # 0.15 above the circle edge, minus half width: 0.075
    assert gaps(measure(pad(shape="circle"), near)) == [pytest.approx(0.075, abs=1e-4)]
    oval = pad(shape="oval", size=(2, 1))  # stadium: ends are semicircles about (+-0.5, 0)
    tip = line((1.18, 0.0), (1.18, 0.0), 0.15)  # 0.18 beyond the tip minus 0.075 = 0.105
    assert gaps(measure(oval, tip)) == [pytest.approx(0.105, abs=1e-4)]
    assert gaps(measure(oval, line((1.0, 0.5), (1.0, 0.5), 0.15))) == [pytest.approx(0.1321, abs=1e-4)]  # hypot(.5,.5) - .5 - .075; a box corner would overlap


def test_a_turned_pad_is_measured_turned() -> None:
    long_pad = pad(size=(2, 0.5), angle=90)  # reach 0.25 in x, 1 in y
    assert len(gaps(measure(long_pad, vline(0.25 + 0.10 + 0.075)))) == 1
    assert gaps(measure(pad(size=(2, 0.5), angle=90), vline(1.0 + 0.10 + 0.075))) == []  # turned: x reach is 0.25, not 1
    assert len(gaps(measure(pad(size=(2, 0.5)), vline(1.0 + 0.10 + 0.075)))) == 1  # unturned: x reach is 1


def test_a_board_footprints_pad_angle_has_the_footprints_own_turn_taken_away() -> None:
    fp = footprint(pad(size=(2, 0.5), angle=90), vline(0.25 + 0.10 + 0.075))
    fp.append(SExp.list("at", _n(10), _n(10), _n(90)))  # pad angle 90 includes the footprint's 90: local angle 0
    assert gaps(fs.check(fp, 0.15, 0.15, 1.0)) == [pytest.approx(-0.075, abs=1e-4)]  # unturned: reach 1, the line is on the pad


def test_silk_on_the_other_side_is_not_measured_against_a_front_pad() -> None:
    assert gaps(measure(pad(), vline(0.55, layer="B.SilkS"))) == []
    assert len(gaps(measure(pad(layers=("*.Cu", "*.Mask"), kind="thru_hole"), vline(0.55, layer="B.SilkS")))) == 1


def npth(size, drill, shape="circle", drill_extra=()):
    return pad(kind="np_thru_hole", shape=shape, size=size, layers=("*.Cu", "*.Mask"), extra=(SExp.list("drill", *drill_extra, *map(_n, drill)),))


def test_a_mounting_hole_no_larger_than_its_drill_carries_no_copper() -> None:
    assert gaps(measure(npth((1, 1), (1,)), vline(0.55))) == []
    assert gaps(measure(npth((1, 2), (1, 2), shape="oval", drill_extra=(_sym("oval"),)), vline(0.55))) == []


def test_an_npth_pad_larger_than_its_drill_has_a_copper_ring() -> None:
    # issue 422: kicad-cli 10.0 fp export svg draws an np_thru_hole circle pad of size 3, drill 2, layers *.Cu
    # as an F.Cu disc of radius 1.5 (as for thru_hole); with size 2 it draws only the hole
    assert gaps(measure(npth((1, 1), (0.6,)), at_gap(0.10))) == [pytest.approx(0.10, abs=1e-3)]
    assert gaps(measure(npth((1, 2), (0.6, 1.2), shape="oval", drill_extra=(_sym("oval"),)), at_gap(0.10)))
    # only y reaches past the drill: the 2*b > dy half on its own
    assert gaps(measure(npth((1, 2), (1, 1.2), shape="oval", drill_extra=(_sym("oval"),)), at_gap(0.10)))


def test_an_npth_pad_whose_shape_differs_from_its_drill_shape_has_copper() -> None:
    # review of 422: PAD::FlashLayer removes copper only for circle pad + round drill or oval pad + oblong drill
    assert gaps(measure(npth((1, 1), (1, 1), drill_extra=(_sym("oval"),)), at_gap(0.10)))  # circle pad, oval drill
    assert gaps(measure(npth((1, 2), (2,), shape="oval"), at_gap(0.10)))  # oval pad, round drill


def test_arc_and_polygon_silk_are_measured() -> None:
    arc = SExp.list(
        "fp_arc", SExp.list("start", _n(0.6), _n(-1)), SExp.list("mid", _n(0.6), _n(0)), SExp.list("end", _n(0.6), _n(1)),
        stroke(0.15), SExp.list("layer", _s("F.SilkS")),
    )  # fmt: skip  (collinear: a straight line at x 0.6, gap 0.025)
    assert gaps(measure(pad(), arc)) == [pytest.approx(0.025, abs=1e-3)]
    poly = SExp.list(
        "fp_poly", SExp.list("pts", *[SExp.list("xy", _n(x), _n(y)) for x, y in ((0.62, -1), (0.9, -1), (0.9, 1))]),
        stroke(0.15), SExp.list("fill", _sym("none")), SExp.list("layer", _s("F.SilkS")),
    )  # fmt: skip
    assert len(gaps(measure(pad(), poly))) == 1


def test_a_true_arc_curves_away_from_the_pad() -> None:
    # semicircle about (0.9, 0), radius 0.5, bulging towards +x: its nearest point to the pad is the ends at x 0.9
    arc = SExp.list(
        "fp_arc", SExp.list("start", _n(0.9), _n(-0.5)), SExp.list("mid", _n(1.4), _n(0)), SExp.list("end", _n(0.9), _n(0.5)),
        stroke(0.15), SExp.list("layer", _s("F.SilkS")),
    )  # fmt: skip
    assert gaps(measure(pad(), arc)) == []  # nearest point x 0.9, gap 0.4 - 0.075
    left = SExp.list(
        "fp_arc", SExp.list("start", _n(0.9), _n(-0.5)), SExp.list("mid", _n(0.4 + 0.2), _n(0)), SExp.list("end", _n(0.9), _n(0.5)),
        stroke(0.15), SExp.list("layer", _s("F.SilkS")),
    )  # fmt: skip
    assert len(gaps(measure(pad(), left))) == 1  # bulges back towards the pad (x down to 0.6 - ...)


def test_a_legacy_arc_by_angle_turns_counterclockwise_on_the_screen() -> None:
    pts = fs._legacy_arc((0.0, 0.0), (1.0, 0.0), 90)  # y points down: counterclockwise ends at (0, -1)
    assert pts[-1] == pytest.approx((0.0, -1.0), abs=1e-9)


def test_a_custom_pad_is_measured_by_its_box_and_says_so() -> None:
    trap = pad(shape="custom")
    result = measure(trap, at_gap(0.10))
    assert result["findings"][0]["approximate"] is True and "custom" in result["findings"][0]["approximate_reason"]


def test_the_peers_pin1_dot_is_a_small_feature_and_a_thin_stroke() -> None:
    result = measure(pad(), circle((5, 5), 0.03, 0.06, filled=True))  # 0.12 mm outer, 0.06 stroke
    kinds = sorted(f["check"] for f in result["findings"])
    assert kinds == ["line_width", "small_feature"]
    small = next(f for f in result["findings"] if f["check"] == "small_feature")
    assert small["value_mm"] == pytest.approx(0.12)


def test_a_dot_at_the_minimum_and_a_wide_enough_line_are_not_findings() -> None:
    assert measure(pad(), circle((5, 5), 0.0, 0.15, filled=True))["findings"] == []  # outer 0.15 = the limit
    assert [f["check"] for f in measure(pad(), circle((5, 5), 0.05, 0.14, filled=True))["findings"]] == ["line_width"]  # outer 0.24
    assert [f["check"] for f in measure(pad(), vline(3, w=0.149))["findings"]] == ["line_width"]
    assert measure(pad(), vline(3, w=0.15))["findings"] == []


def test_text_height_and_stroke_are_measured_and_hidden_text_is_skipped() -> None:
    f = measure(pad(), text("Reference", "REF**", 0.8, 0.15))["findings"]
    assert [x["check"] for x in f] == ["text_height"] and f[0]["value_mm"] == 0.8
    f = measure(pad(), text("Reference", "REF**", 1.0, 0.1))["findings"]
    assert [x["check"] for x in f] == ["text_stroke"]
    ok = measure(pad(), text("Reference", "REF**", 1.0, 0.15), text("Value", "v", 1.0, 0.15, layer="F.Fab"))
    assert ok["findings"] == [] and ok["unmeasured"] == []
    hidden = text("Value", "v", 0.5, 0.05)
    hidden.find("effects").append(SExp.list("hide", _sym("yes")))
    assert measure(pad(), hidden)["findings"] == []
    # a stroke the size clamps: 0.5 high text with 0.15 thickness is graded at 0.125
    assert "text_stroke" in [x["check"] for x in measure(pad(), text("Value", "v", 1.0, 0.15), text("Reference", "r", 0.5, 0.15), h=0.4)["findings"]]


def test_missing_text_stroke_is_unmeasured_not_clean() -> None:
    result = measure(pad(), text("Reference", "REF**", 1.0, None))
    assert result["unmeasured"] and "stroke missing" in result["unmeasured"][0]["reason"]


def test_a_limit_the_profile_lacks_is_not_checked_and_listed() -> None:
    result = fs.check(footprint(pad(), at_gap(0.01)), None, 0.15, 1.0)
    assert result["not_checked"] == ["silk_to_pad"] and gaps(result) == []


def test_an_unknown_silk_node_is_listed_as_unmeasured() -> None:
    box = SExp.list("fp_text_box", _s("x"), SExp.list("layer", _s("F.SilkS")))
    assert measure(pad(), box)["unmeasured"]
    bad = SExp.list("fp_line", SExp.list("start", _n(0), _n(0)), SExp.list("layer", _s("F.SilkS")))
    assert "end" in measure(pad(), bad)["unmeasured"][0]["reason"]


# --------------------------------------------------------------------------- files and the tool


def save(path: Path, *items, name="FP") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_layer.save(footprint(*items, name=name), path)
    return path


def tool():
    mcp = MCPServer("test")
    library_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}["check_footprint_silk"]  # type: ignore[attr-defined]


def test_a_pretty_folder_lists_every_footprint_and_never_says_clean_when_incomplete(tmp_path: Path) -> None:
    pretty = tmp_path / "lib.pretty"
    save(pretty / "bad.kicad_mod", pad(), at_gap(0.10), text("Reference", "REF**", 1.0, 0.15), name="bad")
    save(pretty / "good.kicad_mod", pad(), at_gap(0.30), text("Reference", "REF**", 1.0, 0.15), name="good")
    result = tool()(str(pretty))
    assert result["status"] == "findings" and result["measurement_only"] is True
    assert result["checked"] == 2 and result["finding_count"] == 1
    by = {f["footprint"]: f for f in result["footprints"]}
    assert by["bad"]["finding_count"] == 1 and by["good"]["finding_count"] == 0
    assert result["limits"]["silk_to_pad"] == {"value": 0.15, "source": "profile min_silkscreen_to_pad_mm"}


def test_none_found_is_reported_as_such_and_an_unreadable_file_makes_it_incomplete(tmp_path: Path) -> None:
    pretty = tmp_path / "lib.pretty"
    save(pretty / "good.kicad_mod", pad(), at_gap(0.30), text("Reference", "REF**", 1.0, 0.15), name="good")
    assert tool()(str(pretty))["status"] == "none_found"
    broken = save(pretty / "broken.kicad_mod", pad())
    faults.rewrite_bytes(broken, lambda data: data[:30])
    result = tool()(str(pretty))
    assert result["status"] == "incomplete" and result["unreadable"][0]["footprint"] == "broken"


def test_unknown_manufacturer_is_incomplete_and_overrides_make_it_measurable(tmp_path: Path) -> None:
    fp = save(tmp_path / "a.kicad_mod", pad(), at_gap(0.10), text("Reference", "REF**", 1.0, 0.15))
    unknown = tool()(str(fp), manufacturer="nowhere")
    assert unknown["status"] == "incomplete" and "profile unknown" in unknown["profile_note"] and unknown["footprints"][0]["not_checked"]
    given = tool()(str(fp), manufacturer="nowhere", **LIMITS)
    assert given["status"] == "findings" and given["limits"]["silk_to_pad"]["source"] == "override"
    assert tool()(str(fp), silk_to_pad_mm=0.05)["status"] == "none_found"  # an override replaces the profile's 0.15
    assert tool()(str(fp), silk_to_pad_mm=0)["status"] == "error"


def test_missing_path_and_wrong_suffix_are_incomplete(tmp_path: Path) -> None:
    assert tool()(str(tmp_path / "nope.kicad_mod"))["status"] == "incomplete"
    (tmp_path / "x.txt").write_text("x")
    assert tool()(str(tmp_path / "x.txt"))["status"] == "incomplete"
    (tmp_path / "empty.pretty").mkdir()
    assert tool()(str(tmp_path / "empty.pretty"))["status"] == "incomplete"


def test_a_board_is_read_per_distinct_footprint_with_its_instance_count(tmp_path: Path) -> None:
    board = tmp_path / "b.kicad_pcb"
    write_layer.save_pcb(PCB.create(width=40.0, height=30.0, title="b"), board)
    root = write_layer.load(board)
    fp = footprint(pad(), at_gap(0.10), text("Reference", "REF**", 1.0, 0.15), name="lib:FP")
    for i in range(3):
        copy = footprint(pad(), at_gap(0.10), text("Reference", "REF**", 1.0, 0.15), name="lib:FP")
        copy.append(SExp.list("at", _n(10 * i), _n(5)))
        root.append(copy)
    del fp
    back = footprint(pad(layers=("B.Cu", "B.Mask")), name="lib:BACK")
    back.children[2] = SExp.list("layer", _s("B.Cu"))
    root.append(back)
    write_layer.save(root, board)
    result = tool()(str(board))
    by = {f["footprint"]: f for f in result["footprints"]}
    assert by["lib:FP"]["instances"] == 3 and by["lib:FP"]["finding_count"] == 1
    assert by["lib:BACK"]["unmeasured"] and result["status"] == "incomplete"


# --------------------------------------------------------------------------- review of 01f2a08


def hline(y, w=0.15):
    return line((-3, y), (3, y), w)


def _trap():
    return pad(shape="trapezoid", extra=(SExp.list("rect_delta", _n(0), _n(0.6)),))


def test_a_trapezoid_is_measured_by_its_real_corners_not_a_box() -> None:
    # size 1 x 1, rect_delta 0 0.6: the left edge runs from (-0.8, 0.5) to (-0.2, -0.5); the reviewer's repro
    found = [f for f in measure(_trap(), line((-0.9, -3), (-0.9, 3), 0.12))["findings"] if f["check"] == "silk_to_pad"]
    assert [f["gap_mm"] for f in found] == [pytest.approx(0.04, abs=1e-3)] and found[0]["approximate"] is False
    # a dot beside the pushed-in top corner (-0.2, -0.5): the slanted edge is 0.343 away, so the gap is 0.293 (a box would say 0)
    near_inner = line((-0.6, -0.5), (-0.6, -0.5), 0.1)
    assert gaps(measure(_trap(), near_inner, s=0.5)) == [pytest.approx(0.2933, abs=1e-3)]


def test_the_x_part_of_rect_delta_makes_the_left_edge_taller_and_the_right_shorter() -> None:
    # size 1 x 1, rect_delta 0.6 0: corners (-0.5, 0.8), (-0.5, -0.8), (0.5, -0.2), (0.5, 0.2)
    def trap():
        return pad(shape="trapezoid", extra=(SExp.list("rect_delta", _n(0.6), _n(0)),))

    left = line((-0.6, 0.9), (-0.6, 0.9), 0.1)  # above the tall edge's top corner (-0.5, 0.8): hypot(.1, .1) - .05
    assert gaps(measure(trap(), left, s=0.5)) == [pytest.approx(0.0914, abs=1e-3)]
    right = line((0.6, 0.6), (0.6, 0.6), 0.1)  # the slanted top edge (0.5, 0.2) to (-0.5, 0.8): 0.394 - .05
    assert gaps(measure(trap(), right, s=0.5)) == [pytest.approx(0.3444, abs=1e-3)]


def test_a_trapezoid_without_a_usable_delta_is_unmeasured() -> None:
    assert measure(pad(shape="trapezoid"), at_gap(0.1))["unmeasured"]
    cross = pad(shape="trapezoid", extra=(SExp.list("rect_delta", _n(0), _n(3)),))  # corners cross: not a convex pad
    assert measure(cross, at_gap(0.1))["unmeasured"]


def _th(angle=None):
    drill = SExp.list("drill", _n(0.5), SExp.list("offset", _n(0.5), _n(0)))
    return pad(shape="circle", kind="thru_hole", layers=("*.Cu", "*.Mask"), angle=angle, extra=(drill,))


def test_the_copper_is_shifted_by_the_drill_offset_and_turned_with_the_pad() -> None:
    # copper centre at x 0.5, radius 0.5: right edge x 1.0
    assert gaps(measure(_th(), vline(1.0 + 0.1 + 0.075))) == [pytest.approx(0.1, abs=1e-3)]
    plain = pad(shape="circle", kind="thru_hole", layers=("*.Cu", "*.Mask"))
    assert gaps(measure(plain, vline(1.0 + 0.1 + 0.075))) == []
    # turned by 90 degrees (counterclockwise on screen, y down) the offset points to -y: copper centre (0, -0.5)
    assert gaps(measure(_th(90), hline(-(1.0 + 0.1 + 0.075)))) == [pytest.approx(0.1, abs=1e-3)]
    assert gaps(measure(_th(90), hline(1.0 + 0.1 + 0.075))) == []
    assert gaps(measure(_th(90), vline(1.0 + 0.1 + 0.075))) == []


def test_a_pad_at_30_degrees_points_up_right_as_kicad_draws_it() -> None:
    # kicad-cli 10.0 fp export svg of pad 2 x 0.5 at (0 0 30): corners (0.25,1.433) (0,1.0) (1.732,0) in the svg
    # (y down), so the long axis runs toward +x, -y. Its end at 0.9 along that axis is (0.779, -0.45); the
    # mirrored point (0.779, 0.45) is clear of the copper.
    turned = pad(size=(2, 0.5), angle=30)

    def short(y):
        return line((0.7, y), (0.86, y))

    assert gaps(measure(turned, short(-0.45))) and gaps(measure(turned, short(-0.45)))[0] < 0  # on the copper
    assert gaps(measure(turned, short(0.45))) == []  # in the clear, more than 0.15 away


def test_a_padstack_is_unmeasured_not_guessed() -> None:
    result = measure(pad(extra=(SExp.list("padstack", SExp.list("mode", _sym("front_inner_back"))),)), at_gap(0.01))
    assert result["unmeasured"] and "padstack" in result["unmeasured"][0]["reason"] and gaps(result) == []


def test_a_chamfered_pad_is_flagged_approximate() -> None:
    extra = (SExp.list("roundrect_rratio", _n(0)), SExp.list("chamfer_ratio", _n(0.2)), SExp.list("chamfer", _sym("top_left")))
    f = measure(pad(shape="roundrect", extra=extra), at_gap(0.10))["findings"][0]
    assert f["approximate"] is True and "chamfer" in f["approximate_reason"]


def test_the_tool_text_names_what_is_not_measured() -> None:
    mcp = MCPServer("test")
    library_toolset.build(mcp)
    text = next(t.description for t in mcp._tool_manager.list_tools() if t.name == "check_footprint_silk")  # type: ignore[attr-defined]
    for phrase in ("silk text against pads", "larger than its drill", "back-side"):
        assert phrase in text


def test_a_board_measures_every_front_copy_and_groups_identical_findings(tmp_path: Path) -> None:
    board = tmp_path / "c.kicad_pcb"
    write_layer.save_pcb(PCB.create(width=40.0, height=30.0, title="c"), board)
    root = write_layer.load(board)
    for i, size in enumerate([1.0, 1.0, 0.8]):  # the third copy has its Value text resized below the minimum
        copy = footprint(pad(), at_gap(0.10), text("Reference", f"R{i}", 1.0, 0.15), text("Value", "10k", size, 0.15), name="lib:R")
        copy.append(SExp.list("at", _n(10 * i), _n(5)))
        root.append(copy)
    write_layer.save(root, board)
    entry = tool()(str(board))["footprints"][0]
    assert entry["instances"] == 3 and entry["copies_measured"] == 3
    by_check = {f["check"]: f for f in entry["findings"]}
    assert by_check["silk_to_pad"]["copies"] == 3  # one grouped finding, not three
    assert by_check["text_height"]["copies"] == 1 and by_check["text_height"]["value_mm"] == 0.8
    assert len(entry["findings"]) == 2


@pytest.mark.parametrize(("offset", "copper"), [("0.5 0.2", True), ("0 0", False)])
def test_an_unplated_hole_with_a_drill_offset_is_read(offset: str, copper: bool) -> None:
    """The (offset ...) node was taken for a drill size and raised a TypeError (issue 620); KiCad flashes the shifted pad."""
    pad = parse_string(f'(pad "" np_thru_hole circle (at 0 0) (size 1 1) (drill 1 (offset {offset})) (layers "*.Cu" "*.Mask"))')
    assert fs._Pad(pad, 0.0).carries_copper is copper
