"""``raw_geometry.pad_drawing``: the copper that is surely there and the copper that may be there (issue 613).

The oracle is KiCad's own ``pcbnew`` (``tests/_pcbnew_pad_outlines.py``): the pad forms of ``test_courtyard_pad_forms`` and the
padstack layers of ``test_custom_pad_box``, each with its outline and holes per layer.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union

from boardproof import raw_geometry, write_layer
from tests import test_courtyard_pad_forms as forms
from tests import test_custom_pad_box as box

TOL = 0.007  # KiCad flattens round outlines to 5 um, the drawing its arcs to 1 um
FOUR = tuple((name, "") for name in ("F.Cu", "In1.Cu", "In2.Cu", "B.Cu"))
MORE = {
    "chamfered": forms._pad("roundrect", (2, 1), ["roundrect_rratio", 0], ["chamfer_ratio", 0.3], ["chamfer", "top_left", "bottom_right"]),
    "chamfered_round": forms._pad("roundrect", (1, 2), ["roundrect_rratio", 0.2], ["chamfer_ratio", 0.5], ["chamfer", "top_right"]),
    "chamfered_offset": forms._pad("roundrect", (2, 1), ["roundrect_rratio", 0.25], ["chamfer_ratio", 0.2], ["chamfer", "bottom_left"], forms._offset(0.7, 0)),
    "chamfer_above_half": forms._pad("roundrect", (2, 1), ["roundrect_rratio", 0], ["chamfer_ratio", 0.8], ["chamfer", "top_left"]),
    "chamfered_rect": forms._pad("rect", (2, 1), ["chamfer_ratio", 0.3], ["chamfer", "top_left"]),
    "bow_tie": forms._custom("rect", (0.1, 0.1), forms._poly((0, 0), (2, 2), (2, 0), (0, 2))),
    "polygon_back_over_itself": forms._custom("rect", (0.1, 0.1), forms._poly((0, 0), (2, 0), (1, 0), (1, 1))),
    "tall_round_anchor": forms._custom("circle", (0.4, 1), forms.SMALL),
    "bow_tie_over_a_line": forms._custom("rect", (1, 1), forms._poly((-6, -3), (-6, 3), (1.5, -1.5), (1.5, 1.5)),
                                         ["gr_line", ["start", 0.8, 0], ["end", 0.8, 3], ["width", 0.4]]),
    "ring": forms._custom("circle", (0.2, 0.2), ["gr_circle", ["center", 0, 0], ["end", 1, 0], ["width", 0.2], ["fill", "no"]]),
    "two_axes_trapezoid": forms._pad("trapezoid", (2, 1), ["rect_delta", 0.3, 0.4]),
    "one_axis_trapezoid": forms._pad("trapezoid", (1, 1), ["rect_delta", 0, 0.5]),  # the foreign pad of test_open_links
    "roundrect_default": forms._pad("roundrect", (2, 1)),
}
# the forms whose copper is only held by a box, never drawn exactly
BOXED = {"curve", "rect_round_corners", "rect_round_corners_open", "rect_radius_above_half", "rect_radius_negative", "chamfer_above_half", "chamfered_rect",
         "bow_tie", "bow_tie_over_a_line", "polygon_two_arcs", "polygon_arc_end_between_nanometres", "polygon_back_over_itself", "stack default anchor", *forms.CHAMFERED}  # fmt: skip
PADS = {**forms.MEASURED, **MORE, **{f"stack {n}": box._stacked(n, "custom") for n in box.STACKS}}


def geometry(pieces):
    """Shapely's area of the pieces."""
    out = []
    for p in pieces:
        core = Point(p.points[0]) if len(p.points) == 1 else Polygon(p.points) if p.filled else LineString(p.points)
        out.append(core.buffer(p.radius, quad_segs=64) if p.radius else core)
    return unary_union(out)


@pytest.fixture(scope="module")
def drawn(tmp_path_factory):
    library = tmp_path_factory.mktemp("drawings") / "l.pretty"
    library.mkdir()
    pads = [[*pad[:1], f"'{index}", *pad[2:]] for index, pad in enumerate(PADS.values())]  # one footprint: KiCad reads a library again per load
    write_layer.save(forms._footprint("F", *pads), library / "F.kicad_mod")
    script = Path(__file__).with_name("_pcbnew_pad_outlines.py")
    found = forms._kicad_oracle._run_pcbnew_script(forms._kicad_python(), script, [library, "F"], library)
    return {name: found[str(index)] for index, name in enumerate(PADS)}


def test_every_drawing_is_inside_the_copper_kicad_draws_and_holds_it(drawn) -> None:
    bad, boxed = [], set()
    for name, node in PADS.items():
        pad = raw_geometry.read_pad(forms._node(node), (0.0, 0.0), 0.0, "F", FOUR)
        assert drawn[name]
        for layer, outlines in drawn[name].items():
            real = unary_union([Polygon([(x / 1e6, y / 1e6) for x, y in o[0]], [[(x / 1e6, y / 1e6) for x, y in h] for h in o[1:]]).buffer(0) for o in outlines])
            drawing = raw_geometry.pad_drawing(pad, pad.copper_on(layer))
            sure, hold = geometry(drawing.sure), geometry(drawing.hold)
            if drawing.sure and not real.buffer(TOL).covers(sure):
                bad.append((name, layer, "sure copper that is not there"))
            if not hold.buffer(TOL).covers(real):
                bad.append((name, layer, "copper that is not held"))
            if not drawing.exact:
                boxed.add(name)
            elif not real.buffer(TOL).covers(hold):
                bad.append((name, layer, "not exact"))
    assert bad == []
    assert boxed == BOXED


def test_copper_that_is_not_measured_has_no_drawing() -> None:
    pad = raw_geometry.read_pad(forms._node(forms._pad("star")), (0.0, 0.0), 0.0, "U1", FOUR)
    with pytest.raises(raw_geometry.UnmeasuredCopper, match="U1 pad 1 on F.Cu has shape 'star'"):
        raw_geometry.pad_drawing(pad, pad.copper[0], "U1")
