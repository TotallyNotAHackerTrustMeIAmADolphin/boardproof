"""The courtyard check measures the real copper of a pad, or says it is not measured (issue 543).

The oracle is KiCad's own ``pcbnew`` (``tests/_pcbnew_pad_copper.py``): the outline KiCad gives each pad, in a
library footprint and in copies turned by 30 degrees on the front and on the back of a board.
"""

from __future__ import annotations

import math
import shutil
import subprocess
from pathlib import Path

import pytest

from boardproof import footprint_courtyard as fc
from boardproof import part_adoption as pa
from boardproof import kicad_cli, raw_geometry, write_layer

from tests import _kicad_demos, _kicad_oracle
from tests._fixture_copy import copy_fixture
from tests._kicad_faults import write_unchecked
from tests.test_courtyard_hull import _tools
from tests.test_courtyard_rewrite import _ref, make_project
from tests.test_part_adoption import _part_assets, _propose, needs_cli

_CHORD = 0.006  # KiCad flattens round outlines to 5 um here
S = write_layer.SExp.list


def _node(spec):
    """``["size", 2, 1]`` as a node; a string starting with a quote mark is a quoted string, any other a symbol."""
    if isinstance(spec, list):
        return S(spec[0], *[_node(c) for c in spec[1:]])
    if isinstance(spec, str):
        return write_layer.string(spec[1:]) if spec.startswith("'") else write_layer.symbol(spec)
    return write_layer.number(spec)


def _pad(shape, size=(2, 1), *extra, angle=20, number="1"):
    return ["pad", f"'{number}", "smd", shape, ["at", 3, 1, angle], ["size", *size], ["layers", "'F.Cu"], *extra]


def _through(shape, size, *extra):
    pad = _pad(shape, size, ["drill", 0.4], *extra)
    pad[2], pad[6] = "thru_hole", ["layers", "'*.Cu"]
    return pad


def _custom(anchor, size, *primitives, extra=()):
    options = [["options", ["clearance", "outline"], ["anchor", anchor]]] if anchor else []
    return _pad("custom", size, *options, ["primitives", *primitives], *extra)


def _offset(x, y):
    return ["drill", ["offset", x, y]]


def _pts(*points):
    return ["pts", *[["xy", *p] if isinstance(p, tuple) else p for p in points]]


def _on(radius, degrees):
    """A point on a circle around the origin, at whole nanometres."""
    return round(radius * math.cos(math.radians(degrees)), 6), round(radius * math.sin(math.radians(degrees)), 6)


def _arc(start, mid, end):
    return ["arc", ["start", *start], ["mid", *mid], ["end", *end]]


def _poly(*points, width=0, fill="yes"):
    return ["gr_poly", _pts(*points), ["width", width], ["fill", fill]]


ARC = ["arc", ["start", 0, 0], ["mid", -5, 3], ["end", 0, 6]]
FLAT_ARC = ["arc", ["start", 0, 0], ["mid", 5, 0], ["end", 2, 0]]
NEAR_ARC = ["arc", ["start", 0, 0], ["mid", -0.1, 1], ["end", 0, 2]]
# KiCad 10.0.9 draws the other part of this arc's circle, which reaches 0.02 mm further to the left
OFF_MIDDLE = ["gr_arc", ["start", -1.859996, 0.058484], ["mid", 0.130973, -1.817552], ["end", -0.841612, 2.264968], ["width", 0.1]]
SMALL = _poly((0, 0), (0.1, 0), (0, 0.1))
LINE = ["gr_line", ["start", 0, 0], ["end", 1, 1]]
RECT = ["gr_rect", ["start", 0, 0], ["end", 1, 1]]
CIRCLE = ["gr_circle", ["center", 1, 0], ["end", 2, 0]]

MEASURED = {
    "rect": _pad("rect"),
    "oval": _pad("oval"),
    "roundrect": _pad("roundrect", (2, 1), ["roundrect_rratio", 0.25]),
    "circle": _pad("circle", (2, 2)),
    "wide_circle": _pad("circle", (2, 1)),
    "tall_circle": _pad("circle", (1, 2)),
    "offset": _pad("rect", (2, 1), _offset(-1, 0.3)),
    "offset_circle": _pad("circle", (1, 1), _offset(-1, 0.3)),
    "offset_custom": _custom("rect", (1, 1), _poly((0, 0), (2, 0), (0, 1)), extra=[_offset(0.4, 0.2)]),
    "trapezoid": _pad("trapezoid", (2, 1), ["rect_delta", 0.4, 0]),
    "trapezoid_other_axis": _pad("trapezoid", (2, 1), ["rect_delta", 0, -0.7]),
    "trapezoid_offset": _pad("trapezoid", (2, 1), ["rect_delta", 0, 0.7], _offset(-0.5, 0.3)),
    "trapezoid_plain": _pad("trapezoid", (2, 1)),
    "delta_kicad_ignores": _pad("rect", (2, 1), ["rect_delta", 0, 1]),
    "round_anchor": _custom("circle", (1, 0.4), SMALL),
    "no_anchor": _custom(None, (1, 0.4), SMALL),
    "polygon": _custom("rect", (1, 1), _poly((0, 0), (2, 0), (0, 1), width=0.2)),
    "polygon_arc": _custom("rect", (1, 1), _poly((0, 0), ARC, (0.5, 0.5), width=0.1)),
    "polygon_two_arcs": _custom("rect", (1, 1), _poly((0, 0), ARC, (3, 3), FLAT_ARC, (0.5, 0.5))),
    "line": _custom("rect", (0.1, 0.1), [*LINE, ["width", 0.4]]),
    "line_stroke": _custom("rect", (0.1, 0.1), [*LINE, ["stroke", ["width", 0.4], ["type", "solid"]]]),
    "line_without_width": _custom("rect", (0.1, 0.1), LINE),
    "line_zero_width": _custom("rect", (0.1, 0.1), [*LINE, ["width", 0]]),
    "rect_open_zero_width": _custom("rect", (0.1, 0.1), [*RECT, ["width", 0], ["fill", "no"]]),
    # KiCad 10 writes the corner radius of a rectangle: round corners lie inside the box of the square ones
    "rect_round_corners": _custom("rect", (0.1, 0.1), ["gr_rect", ["start", 0, 0], ["end", 2, 1], ["radius", 0.3], ["width", 0.2], ["fill", "yes"]]),
    "rect_round_corners_open": _custom("rect", (0.1, 0.1), ["gr_rect", ["start", 0, 0], ["end", 2, 1], ["radius", 0.3], ["width", 0], ["fill", "no"]]),
    "rect_radius_above_half": _custom("rect", (0.1, 0.1), ["gr_rect", ["start", 0, 0], ["end", 2, 1], ["radius", 5], ["width", 0.2], ["fill", "yes"]]),
    "rect_radius_negative": _custom("rect", (0.1, 0.1), ["gr_rect", ["start", 0, 0], ["end", 2, 1], ["radius", -0.3], ["width", 0.2], ["fill", "yes"]]),
    "circle_open_zero_width": _custom("rect", (0.1, 0.1), [*CIRCLE, ["width", 0], ["fill", "no"]]),
    "polygon_open_zero_width": _custom("rect", (0.1, 0.1), _poly((0, 0), (2, 0), (0, 1), fill="no")),
    "arc": _custom("rect", (0.1, 0.1), ["gr_arc", ["start", 0, 0], ["mid", -2, 1], ["end", 0, 2], ["width", 0.2]]),
    "arc_long_way": _custom("rect", (0.1, 0.1), ["gr_arc", ["start", 0, 2], ["mid", -3, 1], ["end", 0, 0], ["width", 0.2]]),
    "polygon_arc_mid_off_middle": _custom("rect", (0.1, 0.1), _poly((0, 0), _arc((0, 0), (-0.2, -0.4), (0, 2)), (0.5, 0.5))),
    # KiCad keeps whole nanometres: the end is (2, 2) nm there, which moves the circle by more than a millimetre
    "polygon_arc_end_between_nanometres": _custom("rect", (0.1, 0.1), _poly((0, 0), _arc((0, 0), (2, 1), (0.0000016, 0.0000024)), (0.5, 0.5))),
    # half a nanometre: KiCad rounds it away from zero, Python's round to the even one
    "polygon_arc_half_nanometre": _custom("rect", (0.1, 0.1), _poly((0, 0), _arc((0, 0), (2, 1), (0.0000024999999999999998, 0.000001)), (0.5, 0.5))),
    "polygon_arc_half_nanometre_far": _custom("rect", (0.1, 0.1), _poly(
        (0, 0), _arc((14.189412, 13.663775), (12.456579, 17.348973), (14.1894105, 13.6637765)), (0.5, 0.5))),
    "polygon_arc_ends_one_nanometre_apart": _custom("rect", (0.1, 0.1), _poly((0, 0), _arc((0, 0), (2, 1), (0.000001, 0)), (0.5, 0.5))),
    "curve": _custom("rect", (0.1, 0.1), ["gr_curve", _pts((0, 0), (3, 0), (3, 3), (0, 3)), ["width", 0.2]]),
}  # fmt: skip
# A chamfer token can make KiCad draw a chamfered rectangle of the size, or leave the shape as it is
_CHAMFERS = {"ratio": [["chamfer_ratio", 0.2]], "corner": [["chamfer", "top_left"]], "both": [["chamfer_ratio", 0.2], ["chamfer", "top_left"]],
             "ratio_zero": [["chamfer_ratio", 0]], "ratio_negative": [["chamfer_ratio", -0.2]], "no_corner": [["chamfer"]]}
CHAMFERED = {f"{shape}_{k}": pad(tokens) for k, tokens in _CHAMFERS.items() for shape, pad in {
    "wide_circle_chamfer": lambda c: _pad("circle", (2, 1), *c), "tall_circle_chamfer": lambda c: _pad("circle", (1, 2), *c),
    "oval_chamfer": lambda c: _pad("oval", (1, 2), *c), "trapezoid_chamfer": lambda c: _pad("trapezoid", (1, 1), ["rect_delta", 0, 0.9], *c),
    "round_anchor_chamfer": lambda c: _custom("circle", (1, 0.4), SMALL, extra=c), "tall_anchor_chamfer": lambda c: _custom("circle", (0.4, 1), SMALL, extra=c),
}.items()}  # fmt: skip
MEASURED |= CHAMFERED
# the forms whose box is exact when the pad is not turned
EXACT = [k for k in MEASURED if k != "curve" and k != "polygon_two_arcs" and k not in CHAMFERED]

FIB = ["padstack", ["mode", "front_inner_back"], ["layer", "'Inner", ["shape", "circle"], ["size", 1, 1]],
       ["layer", "'B.Cu", ["shape", "rect"], ["size", 4, 1]]]  # fmt: skip
UNMEASURED = {
    "padstack": (_through("circle", (1, 1), FIB), "padstack"),
    "unknown pad token": (_pad("rect", (2, 1), ["future_growth", 1]), "future_growth"),
    "unknown shape": (_pad("star"), "star"),
    "unknown word": (["pad", "'1", "smd", "rect", "grown", *_pad("rect")[4:]], "grown"),
    "unknown drill token": (_pad("rect", (2, 1), ["drill", 0.5, ["shift", 1, 0]]), "shift"),
    "unknown anchor": (_custom("oval", (1, 1), SMALL), "oval"),
    "unknown option": (_pad("custom", (1, 1), ["options", ["anchor", "rect"], ["grow", 1]], ["primitives", SMALL]), "grow"),
    "unknown primitive": (_custom("rect", (1, 1), ["gr_star", ["start", 0, 0]]), "gr_star"),
    "primitive KiCad cannot load": (_custom("rect", (1, 1), ["gr_bezier", _pts((0, 0), (1, 0), (1, 1), (2, 2)), ["width", 0.1]]), "gr_bezier"),
    "unknown primitive token": (_custom("rect", (1, 1), [*SMALL, ["radius", 1]]), "radius"),
    "repeated mid in a polygon arc": (_custom("rect", (1, 1), _poly((0, 0), [*NEAR_ARC, ["mid", -5, 1]], (1, 1))), "mid"),
    "repeated end in a polygon arc": (_custom("rect", (1, 1), _poly((0, 0), [*NEAR_ARC, ["end", 0, 9]], (1, 1))), "end"),
    "unknown token in a polygon arc": (_custom("rect", (1, 1), _poly((0, 0), [*NEAR_ARC, ["grow", 1]], (1, 1))), "grow"),
    "polygon arc that closes on itself": (_custom("rect", (1, 1), _poly((0, 0), _arc((0, 0), (2, 0), (0, 0)), (1, 1))), "same point"),
    "polygon arc that closes within a nanometre": (_custom("rect", (1, 1), _poly((0, 0), _arc((0, 0), (2, 1), (0.0000004, 0)), (1, 1))), "same point"),
    "polygon arc of a huge circle": (_custom("rect", (1, 1), _poly((0, 0), _arc((2.750121, 0.006755), (6.278211, 0.255512), (-0.605395, -0.229964)), (1, 1))), "radius"),
    "nearly straight polygon arc": (_custom("rect", (1, 1), _poly((0, 0), _arc((-1.96398, -2.744096), (-2.480804, 0.724619), (-2.746306, 2.499826)), (1, 1))), "radius"),
    "arc whose mid is not its middle": (_custom("rect", (0.1, 0.1), OFF_MIDDLE), "middle"),
    "arc that closes on itself": (_custom("rect", (0.1, 0.1), ["gr_arc", ["start", 0, 0], ["mid", 2, 0], ["end", 0, 0], ["width", 0.1]]), "same point"),
    "unknown polygon part": (_custom("rect", (1, 1), _poly((0, 0), ["spline", 1], (1, 1))), "spline"),
    "arc without mid": (_custom("rect", (1, 1), ["gr_arc", ["start", 0, 0], ["end", 1, 0], ["width", 0.1]]), "mid"),
    "line without start": (_custom("rect", (1, 1), ["gr_line", ["end", 1, 0], ["width", 0.1]]), "without (start)"),
    "rectangle without end": (_custom("rect", (1, 1), ["gr_rect", ["start", 0, 0], ["width", 0.1]]), "without (end)"),
    "circle without center": (_custom("rect", (1, 1), ["gr_circle", ["end", 1, 0], ["width", 0.1]]), "without (center)"),
    "polygon without points": (_custom("rect", (1, 1), _poly()), "without points"),
    "curve without pts": (_custom("rect", (1, 1), ["gr_curve", ["width", 0.1]]), "without points"),
    "repeated size": (_pad("rect", (2, 1), ["size", 5, 5]), "size"),
    "repeated drill": (_pad("rect", (2, 1), _offset(1, 0), ["drill", 0.5]), "drill"),
    "repeated offset": (_pad("rect", (2, 1), ["drill", ["offset", 0, 0], ["offset", 1, 0]]), "offset"),
    "repeated rect_delta": (_pad("trapezoid", (2, 1), ["rect_delta", 0, 0], ["rect_delta", 0, 0.5]), "rect_delta"),
    "repeated anchor": (_pad("custom", (1, 1), ["options", ["anchor", "rect"], ["anchor", "circle"]], ["primitives", SMALL]), "anchor"),
    "repeated primitives": (_pad("custom", (1, 1), ["primitives", SMALL], ["primitives", LINE]), "primitives"),
    "repeated end": (_custom("rect", (1, 1), [*LINE, ["end", 5, 5], ["width", 0.1]]), "end"),
    "width and stroke": (_custom("rect", (1, 1), [*LINE, ["width", 0.1], ["stroke", ["width", 9]]]), "stroke"),
    "repeated stroke width": (_custom("rect", (1, 1), [*LINE, ["stroke", ["width", 0.1], ["width", 9]]]), "width"),
    "folded trapezoid": (_pad("trapezoid", (2, 1), ["rect_delta", 0, 5]), "convex"),
    "a word for a number": (_pad("rect", ("nan", 1)), "size"),
    "a word in a primitive": (_custom("rect", (1, 1), ["gr_line", ["start", 0, 0], ["end", "nan", 1], ["width", 0.1]]), "end"),
    "short offset": (_pad("rect", (2, 1), ["drill", ["offset", 1]]), "offset"),
}  # fmt: skip


def _footprint(name, *pads, court=None):
    items = [f"'{name}", ["version", 20241229], ["generator", "'pcbnew"], ["layer", "'F.Cu"], ["attr", "smd"], *pads]
    if court is not None:
        items.append(["fp_rect", ["start", *court[:2]], ["end", *court[2:]], ["stroke", ["width", 0.05], ["type", "solid"]],
                      ["fill", "none"], ["layer", "'F.CrtYd"]])  # fmt: skip
    return _node(["footprint", *items])


def _box(points, at=(0.0, 0.0), turn=0.0):
    """The box of KiCad's outline points (nm, page), in the frame of a footprint at ``at`` turned by ``turn``."""
    local = [raw_geometry.place((0.0, 0.0), -turn, (x / 1e6 - at[0], y / 1e6 - at[1])) for x, y in points]
    return min(p[0] for p in local), min(p[1] for p in local), max(p[0] for p in local), max(p[1] for p in local)


def _short_by(ours, kicads):
    return max(ours[0] - kicads[0], ours[1] - kicads[1], kicads[2] - ours[2], kicads[3] - ours[3])


def _kicad_python() -> Path:
    """A Python that can import ``pcbnew`` (``_kicad_oracle.kicad_python`` also wants ``wx``, which this needs not)."""
    cli = Path(kicad_cli.ensure_kicad_cli_on_path())
    for candidate in (cli.parent / "python.exe", cli.parent / "python3", Path("/usr/bin/python3")):
        if candidate.is_file() and subprocess.run([str(candidate), "-I", "-c", "import pcbnew"], capture_output=True, timeout=120).returncode == 0:
            return candidate
    _kicad_demos.missing("no Python that can import pcbnew", what="KiCad's Python (pcbnew)")


def _kicad_loads(library: Path, tmp: Path) -> None:
    """The write layer's parse check, made once for the whole folder and not with one kicad-cli start per footprint (issue 650)."""
    kicad_cli.upgrade_footprint_library(copy_fixture(library, tmp / "check.pretty"))


@pytest.fixture(scope="module")
def kicad(tmp_path_factory):
    """(library folder, board, what KiCad made of the pads), each form once turned by 20 degrees and once straight."""
    tmp = tmp_path_factory.mktemp("pad_forms")
    library = tmp / "forms.pretty"
    library.mkdir()
    for name, pad in MEASURED.items():
        straight = [["at", 3, 1] if isinstance(c, list) and c[0] == "at" else c for c in pad]
        write_unchecked(_footprint(name, pad), library / f"{name}.kicad_mod")
        write_unchecked(_footprint(f"{name}-straight", straight), library / f"{name}-straight.kicad_mod")
    _kicad_loads(library, tmp)
    python = _kicad_python()
    script = Path(__file__).with_name("_pcbnew_pad_copper.py")
    found = _kicad_oracle._run_pcbnew_script(python, script, [library, tmp / "forms.kicad_pcb"], tmp)
    return library, tmp / "forms.kicad_pcb", found


@pytest.mark.parametrize("name", [n + s for n in MEASURED for s in ("", "-straight")])
def test_the_measured_box_holds_the_copper_kicad_draws(kicad, name: str) -> None:
    library, _, found = kicad
    ours = fc._pads(write_layer.load(library / f"{name}.kicad_mod"))
    assert len(ours) == len(found["library"][name]) == 1
    real = _box(found["library"][name][0][1])
    assert _short_by(ours[0][1], real) <= _CHORD, (ours, real)
    if name.removesuffix("-straight") in EXACT and name.endswith("-straight"):
        assert ours[0][1] == pytest.approx(real, abs=_CHORD)


def test_placed_copies_turned_and_flipped_are_measured_as_kicad_draws_them(kicad) -> None:
    _, board, found = kicad
    seen, bad = 0, []
    for fp in write_layer.load(board).children:
        if fp.is_atom or fp.name != "footprint":
            continue
        uuid = next(str(c.values[0]) for c in fp.children if not c.is_atom and c.name == "uuid")
        name, back, pads = found["board"][uuid]
        x, y, turn = raw_geometry.at_of(fp, name)
        ours = fc._pads(fp, placed=True)[0][1]
        real = _box(pads[0][1], (x, y), turn)
        seen += 1
        if _short_by(ours, real) > _CHORD:
            bad.append((name, back, ours, real))
        elif name.removesuffix("-straight") in EXACT and name.endswith("-straight") and ours != pytest.approx(real, abs=_CHORD):
            bad.append((name, back, ours, real))
    assert seen == 4 * len(MEASURED) and bad == []


def _turned(turn, late, court=(2, -1.5, 4, 3.5), angle=0):
    root = _footprint("T", _pad("rect", (4, 1), angle=angle), court=court)
    root.children.insert(len(root.children) if late else 4, _node(["at", 0, 0, turn]))
    return root


@pytest.mark.parametrize("late", [False, True])
def test_a_library_footprint_with_its_own_turn_is_refused(tmp_path: Path, late: bool) -> None:
    """A pad after the (at): ``pcbnew`` takes the turn from its angle, ``fp upgrade`` drops the (at) and keeps the
    angle. A pad before it: KiCad adds the turn to its angle. So no one reading of the angle is proven."""
    pretty = tmp_path / "lib" / "project_parts.pretty"
    pretty.mkdir(parents=True)
    write_layer.save(_turned(90, late), pretty / "T.kicad_mod")
    with pytest.raises(raw_geometry.RawGeometryError, match="turned"):
        fc.check(write_layer.load(pretty / "T.kicad_mod"))
    found = fc.list_adopted(tmp_path / "x.kicad_pcb")
    assert found["status"] == "incomplete" and [u["footprint"] for u in found["unreadable"]] == ["T"]
    assert _tools()["validate_klc"](str(pretty / "T.kicad_mod"))["checks"]["courtyard_encloses_pads"] is False
    assert fc.check(_turned(0, late, court=BIG))["encloses"] is True  # an (at) without a turn changes nothing


def test_a_placed_turn_that_follows_a_pad_is_unmeasured(tmp_path: Path) -> None:
    board = make_project(tmp_path, ok_too=True)
    root = write_layer.load(board)
    c3 = next(n for n in root.children if not n.is_atom and n.name == "footprint" and _ref(n) == "C3")
    at = c3.find("at")
    c3.children.remove(at)
    c3.append(_node(["at", *at.values[:2], 90]))
    write_layer.save(root, board)
    found = fc.list_board(board)
    assert [(u["reference"], "follows a pad" in u["reason"]) for u in found["unmeasured"]] == [("C3", True)], found


# (pad, a courtyard that holds the box of (at) and (size) but not the copper)
STICKS_OUT = {
    "drill offset": (_pad("rect", (2, 1), _offset(-1, 0), angle=0), (1.5, 0, 4.5, 2)),
    "trapezoid": (_pad("trapezoid", (2, 1), ["rect_delta", 0, 1], angle=0), (1.75, 0, 4.25, 2)),
    "arc in a polygon": (_custom("rect", (1, 1), _poly((0, 0), ARC, (0.5, 0.5))), (0, -1, 6, 3)),
    "round pad": (_pad("circle", (2, 1), angle=0), (1.75, 0.25, 4.25, 1.75)),
    "round anchor": (_custom("circle", (2, 1), SMALL, extra=()), (1.5, 0.1, 4.5, 1.9)),
}  # fmt: skip


@pytest.mark.parametrize("kind", STICKS_OUT)
def test_copper_outside_the_courtyard_is_not_enclosed_and_the_fix_encloses_it(kind: str) -> None:
    pad, court = STICKS_OUT[kind]
    root = _footprint("F", pad, court=court)
    fit = fc.check(root)
    assert fit["encloses"] is False and fit["uncovered_pads"] == ["1"], fit
    box = fc.fix(root)
    assert box is not None and fc.check(root)["encloses"] is True
    assert box[0] <= fit["pads_box"][0] - fc.MARGIN_MM + 1e-9 and box[2] >= fit["pads_box"][2] + fc.MARGIN_MM - 1e-9


@pytest.mark.parametrize("kind", UNMEASURED)
def test_a_form_that_is_not_proven_is_unmeasured_by_pad_and_nothing_is_written(kind: str) -> None:
    pad, word = UNMEASURED[kind]
    root = _footprint("F", _pad("rect", number="7"), pad, court=(-50, -50, 50, 50))  # a courtyard round anything
    before = write_layer.serialise(root)
    for call in (fc.check, fc.fix):
        with pytest.raises(fc.UnmeasuredPads) as caught:
            call(root)
        assert [p["pad"] for p in caught.value.pads] == ["1"] and word in caught.value.pads[0]["reason"], caught.value.pads
        assert "pad 1" in str(caught.value) and word in str(caught.value)
    assert write_layer.serialise(root) == before


def test_every_unmeasured_pad_is_named() -> None:
    stack = _through("circle", (1, 1), FIB)
    blank = ["pad", "'", *stack[2:]]
    with pytest.raises(fc.UnmeasuredPads) as caught:
        fc.check(_footprint("F", stack, _pad("rect", number="2"), blank, ["pad", "'4", "smd", "rect", ["size", 1, 1]]))
    assert [p["pad"] for p in caught.value.pads] == ["1", "(unnumbered pad at 3, 1)", "4"]


@pytest.mark.parametrize("mid, word", [((0.130973, -1.817552), "middle"), (None, "same point")])
def test_a_courtyard_arc_kicad_draws_otherwise_never_encloses_a_pad(mid, word: str) -> None:
    """KiCad 10.0.9 reads the first as the other part of its circle: 1 mm wide, not the 4.4 mm its points say."""
    start, end = (-1.859996, 0.058484), (-0.841612, 2.264968)
    if mid is None:
        mid, end = (2, 2), start
    arc = ["fp_arc", *_arc(start, mid, end)[1:], ["stroke", ["width", 0.05], ["type", "solid"]], ["layer", "'F.CrtYd"]]
    root = _footprint("F", ["pad", "'1", "smd", "rect", ["at", 0, 0], ["size", 1, 1], ["layers", "'F.Cu"]])
    root.append(_node(arc))
    before = write_layer.serialise(root)
    for call in (fc.check, fc.fix):
        with pytest.raises(raw_geometry.RawGeometryError, match=word):
            call(root)
    assert write_layer.serialise(root) == before


def test_a_flat_courtyard_arc_is_not_called_almost_closed() -> None:
    def arc(*points):
        return _node(["fp_arc", *_arc(*points)[1:]])

    assert (0.02, 0.0) in fc._arc_points(arc((0, 0), (0.01, 0.000001), (0.02, 0)), "x")  # 50 mm radius
    with pytest.raises(raw_geometry.RawGeometryError, match="radius above 100 mm"):
        fc._arc_points(arc((0, 0), (5, 0.000001), (10, 0)), "x")


@pytest.mark.parametrize("gap, measured", [(1e-6, False), (2e-6, False), (1e-4, False), (4e-3, False), (6e-3, True)])
@pytest.mark.parametrize("turn", [30, 200])
def test_a_nearly_closed_courtyard_arc_is_unmeasured_on_a_board(tmp_path: Path, gap: float, measured: bool, turn: int) -> None:
    """KiCad rounds the points of a placed courtyard arc again after turning it. With ends this close, 1 nm moves the
    whole circle: at 10 mm radius and a gap of 2 nm by a millimetre, so the file's own box can be too large."""
    board = make_project(tmp_path, ok_too=True)
    root = write_layer.load(board)
    c3 = next(n for n in root.children if not n.is_atom and n.name == "footprint" and _ref(n) == "C3")
    for item in fc._crtyd_items(c3):
        c3.children.remove(item)
    half = math.degrees(gap / 20)
    ends = (_on(10, half), _on(10, -half)) if gap > 1e-6 else ((10, 0), (10, gap))
    c3.append(_node(["fp_arc", *_arc(ends[0], (-10, 0), ends[1])[1:],
                     ["stroke", ["width", 0.05], ["type", "solid"]], ["layer", "'F.CrtYd"]]))  # fmt: skip
    at = c3.find("at")
    c3.children[c3.children.index(at)] = _node(["at", *at.values[:2], turn])
    write_layer.save(root, board)
    found = fc.list_board(board)
    assert [(u["reference"], "almost closed" in u["reason"]) for u in found["unmeasured"]] == ([] if measured else [("C3", True)]), found


def test_an_arc_almost_at_its_middle_is_measured_and_a_little_further_is_not() -> None:
    """Points rounded to 0.01 mm, as in KiCad's own CR2032 holder courtyard; KiCad's re-save keeps that box."""
    def arc(mid):
        return _node(["fp_arc", *_arc((0.5, -2.3), mid, (20.68, -1.32))[1:]])

    assert min(y for _, y in fc._arc_points(arc((10.99, -10.25)), "x")) == pytest.approx(-10.2616, abs=1e-3)
    assert fc._arc_points(_node(["fp_arc", *_arc((3, 4), (3, 4), (3, 4))[1:]]), "x") == [(3, 4)] * 3  # a dot
    with pytest.raises(raw_geometry.RawGeometryError, match="middle"):
        fc._arc_points(arc((11.5, -10.24)), "x")  # its circle and KiCad's differ by 0.01 mm
    with pytest.raises(raw_geometry.RawGeometryError, match="middle"):  # nearly a full circle
        fc._arc_points(_node(["fp_arc", *_arc((4.173726, -19.34713), (1.49913, 19.73535), (4.144947, -19.353316))[1:]]), "x")
    with pytest.raises(raw_geometry.RawGeometryError, match="middle"):  # on one line, mid outside: KiCad's line ends at 2
        fc._arc_points(_node(["fp_arc", *_arc((0, 0), (5, 0), (2, 0))[1:]]), "x")


@pytest.mark.parametrize("arc, word", [
    (((0, 0), (99, 99), (198, 0)), None), (((0, 0), (101, 101), (202, 0)), "radius"),  # 100 mm
    # quarter arcs of 20 mm radius, the mid moved along the arc by an angle: 0.0018 and 0.0024 mm of effect
    ((_on(20, 0), _on(20, 45 + 0.77), _on(20, 90)), None), ((_on(20, 0), _on(20, 45 + 0.89), _on(20, 90)), "middle"),
    # of 0.1 mm radius: 4.5 and 5.5 percent of it
    ((_on(0.1, 0), _on(0.1, 45 + 2.58), _on(0.1, 90)), None), ((_on(0.1, 0), _on(0.1, 45 + 3.15), _on(0.1, 90)), "middle"),
])  # fmt: skip
def test_the_limits_of_a_measured_arc(arc, word) -> None:
    node = _node(["gr_arc", *_arc(*arc)[1:]])
    if word is None:
        assert len(fc._arc_points(node, "x")) >= 3
        return
    with pytest.raises(raw_geometry.RawGeometryError, match=word):
        fc._arc_points(node, "x")


# ---- what each caller makes of it

BIG = (-50, -50, 50, 50)


def test_the_library_list_and_validate_klc_never_pass_an_unmeasured_pad(tmp_path: Path) -> None:
    pretty = tmp_path / "proj" / "lib" / "project_parts.pretty"
    pretty.mkdir(parents=True)
    write_layer.save(_footprint("STACK", _through("circle", (1, 1), FIB), court=BIG), pretty / "STACK.kicad_mod")
    write_layer.save(_footprint("OFFSET", *STICKS_OUT["drill offset"][:1], court=STICKS_OUT["drill offset"][1]), pretty / "OFFSET.kicad_mod")
    found = fc.list_adopted(tmp_path / "proj" / "x.kicad_pcb")
    assert found["status"] == "incomplete" and [v["footprint"] for v in found["violations"]] == ["OFFSET"], found
    assert [(u["footprint"], "pad 1 has a padstack" in u["reason"]) for u in found["unreadable"]] == [("STACK", True)]
    klc = {n: _tools()["validate_klc"](str(pretty / f"{n}.kicad_mod")) for n in ("STACK", "OFFSET")}
    assert [k["checks"]["courtyard_encloses_pads"] for k in klc.values()] == [False, False]
    assert "pad 1 has a padstack" in klc["STACK"]["courtyard"]["unmeasurable"] and klc["OFFSET"]["courtyard"]["uncovered_pads"] == ["1"]


def test_the_board_list_shows_offset_copper_and_an_unmeasured_copy(tmp_path: Path) -> None:
    board = make_project(tmp_path, ok_too=True)
    root = write_layer.load(board)
    copies = {_ref(n): n for n in root.children if not n.is_atom and n.name == "footprint"}
    copies["C3"].find_all("pad")[0].append(_node(_offset(-1, 0)))  # its courtyard holds (at) and (size)
    copies["C1"].find_all("pad")[0].append(_node(["padstack", ["mode", "front_inner_back"]]))
    write_layer.save(root, board)
    found = fc.list_board(board)
    assert found["status"] == "incomplete" and [u["reference"] for u in found["unmeasured"]] == ["C1"], found
    assert {v["reference"]: v["uncovered_pads"] for v in found["violations"]} == {"C2": ["1", "2"], "C3": ["1"]}


def test_a_copy_with_two_places_is_unmeasured(tmp_path: Path) -> None:
    board = make_project(tmp_path, ok_too=True)
    root = write_layer.load(board)
    c3 = next(n for n in root.children if not n.is_atom and n.name == "footprint" and _ref(n) == "C3")
    c3.children.insert(c3.children.index(c3.find("at")) + 1, _node(["at", 20, 30, 90]))  # KiCad turns it by the last one
    write_layer.save(root, board)
    assert [(u["reference"], u["reason"]) for u in fc.list_board(board)["unmeasured"]] == [("C3", "a repeated at")]


@needs_cli
def test_adoption_writes_a_courtyard_round_offset_copper_and_rejects_a_padstack(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    shutil.rmtree(project.parent / "lib")  # adoption makes its own library
    parts = []
    for lcsc, extra in (("C100", _offset(-1, 0)), ("C200", ["padstack", ["mode", "front_inner_back"]])):
        parts.append(_part_assets(tmp_path, lcsc))
        file = next(Path(parts[-1]["footprint_dir"]).glob("*.kicad_mod"))
        root = write_layer.load(file)
        root.find_all("pad")[0].append(_node(extra))
        write_layer.save(root, file)
    refused = _propose(project, parts[1:], tmp_path / "no")
    assert refused.get("revision_token") is None and "has a padstack" in str(refused), refused
    proposed = _propose(project, parts[:1], tmp_path / "rev")
    reach = proposed["parts"][0]["courtyard_check"]["pads_box"][0]
    assert pa.confirm_adopt_parts(project, proposed["revision_token"])["status"] == "adopted"
    written = fc.check(write_layer.load(tmp_path / "rev" / "lib" / "project_parts.pretty" / "R_C100.kicad_mod"))
    assert written["encloses"] is True and written["courtyard_box"][0] <= reach - fc.MARGIN_MM + 1e-9
