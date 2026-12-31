"""The placement hull and the box per board side count the copper of every padstack layer (issue 601).

The oracle is KiCad's own ``pcbnew`` (``_pcbnew_layer_copper.py``): the outline of each pad per copper layer. The
padstack forms are those of ``test_custom_pad_box``, with a few for the layers a pad or its padstack leaves out.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import placement_anchor, raw_geometry, write_layer
from tests import test_courtyard_pad_forms as forms
from tests import test_custom_pad_box as box
from tests.test_placement_toolset import _build_and_get_fns
from tests.two_sided_board import board, courtyard, fp, smd

INNER = (["4", "'In1.Cu", "signal"], ["6", "'In2.Cu", "signal"])
WIDE_BACK = ["layer", "'B.Cu", ["shape", "rect"], ["size", 4, 1]]
OFFSET_DRILL = ["drill", 0.4, ["offset", 0.5, 0.2]]


def _inner(name, w, h):
    return ["layer", f"'{name}", ["shape", "rect"], ["size", w, h]]


def _hole(*stack, layers=("'*.Cu",), drill=("drill", 0.4), kind="thru_hole", shape="rect", size=(1, 1)):
    return ["pad", "'1", kind, shape, ["at", 3, 1, 0], ["size", *size], *([list(drill)] if drill else []), ["layers", *layers],
            *([["padstack", *stack]] if stack else [])]  # fmt: skip


FIB, CUSTOM = ["mode", "front_inner_back"], ["mode", "custom"]
FORMS = {
    **{f"{name}, {mode}": box._stacked(name, mode) for name in box.STACKS for mode in ("front_inner_back", "custom")},
    "the case of the issue": _hole(FIB, _inner("Inner", 1, 1), WIDE_BACK, shape="circle"),
    "wide inner": _hole(FIB, _inner("Inner", 5, 2), ["layer", "'B.Cu", ["shape", "circle"], ["size", 1, 1]]),
    "wide inner of a custom stack": _hole(CUSTOM, _inner("In2.Cu", 5, 2), ["layer", "'B.Cu", ["shape", "circle"], ["size", 1, 1]]),
    "custom without a back entry": _hole(CUSTOM, _inner("In1.Cu", 0.5, 0.5), drill=OFFSET_DRILL, size=(3, 1)),
    "custom without an inner entry": _hole(CUSTOM, ["layer", "'B.Cu", ["shape", "rect"], ["size", 1, 1]], drill=OFFSET_DRILL, size=(3, 1)),
    "outer layers only": _hole(FIB, _inner("Inner", 5, 2), WIDE_BACK, layers=("'F&B.Cu",)),
    "outer layers only, not plated": _hole(FIB, _inner("Inner", 5, 2), WIDE_BACK, layers=("'F&B.Cu",), kind="np_thru_hole"),
    "one inner layer, not plated": _hole(FIB, _inner("Inner", 5, 2), WIDE_BACK, layers=("'F&B.Cu", "'In1.Cu"), kind="np_thru_hole"),
    "surface pad on both sides": _hole(CUSTOM, WIDE_BACK, kind="smd", drill=None, layers=("'F.Cu", "'B.Cu")),
    "surface pad on the front": _hole(FIB, _inner("Inner", 5, 2), WIDE_BACK, kind="smd", drill=None, layers=("'F.Cu",)),
    "surface pad on the back": _hole(FIB, _inner("Inner", 5, 2), WIDE_BACK, kind="smd", drill=None, layers=("'B.Cu",)),
    "bare hole": _hole(FIB, _inner("Inner", 1, 1), WIDE_BACK, kind="np_thru_hole"),
    "polygon on the front only": _hole(CUSTOM, ["layer", "'B.Cu", ["shape", "rect"], ["size", 1, 1]], kind="smd", drill=None, shape="custom", layers=("'F&B.Cu",))
    + [["options", ["clearance", "outline"], ["anchor", "rect"]], ["primitives", box.FAR]],
    "bare hole with an offset": _hole(kind="np_thru_hole", shape="circle", drill=OFFSET_DRILL),
    "bare hole with an offset, no larger than the hole": _hole(kind="np_thru_hole", shape="circle", drill=["drill", 1, ["offset", 0.5, 0.2]]),
    "bare hole with an offset and a padstack": _hole(FIB, _inner("Inner", 1, 1), WIDE_BACK, kind="np_thru_hole", drill=OFFSET_DRILL),
    "no padstack": _hole(drill=OFFSET_DRILL, size=(3, 1)),
}  # fmt: skip
ANGLES = {"": 0, "turned": 30}
LARGER = ("round anchor", "default anchor", "trapezoid, both deltas")  # not exact: these may only be larger than KiCad's copper


def _board(copper_layers: int):
    inner = INNER if copper_layers == 4 else ()
    placed = []
    for index, pad in enumerate(FORMS.values()):
        for row, (back, angle) in enumerate((b, a) for b in (False, True) for a in ANGLES.values()):
            turned = [["at", *c[1:3], c[3] + angle] if isinstance(c, list) and c[0] == "at" else c for c in pad]
            item = box._placed(f"U{index}-{row}", turned, at=(20 * index, 20 * row, angle))
            item[2] = ["layer", "'B.Cu" if back else "'F.Cu"]
            placed.append(item)
    return box._board(*placed, edge=(-50, -50, 1000, 200), inner=inner)


@pytest.fixture(scope="module", params=[2, 4])
def boards(tmp_path_factory, request):
    tmp = tmp_path_factory.mktemp("sides")
    path = tmp / "b.kicad_pcb"
    write_layer.save(_board(request.param), path)
    script = Path(__file__).with_name("_pcbnew_layer_copper.py")
    found = forms._kicad_oracle._run_pcbnew_script(forms._kicad_python(), script, [path], tmp)
    return {p.reference: p for p in placement_anchor.read_parts(write_layer.load(path))}, found


def _expected(part, layers, side):
    """The box of KiCad's copper on ``side`` and the inner layers, and of the hole."""
    outer = {"front": "F.Cu", "back": "B.Cu"}
    points = [(x / 1e6, y / 1e6) for name, found in layers.items() if name == outer[side] or name.startswith("In") for x, y in found]
    if not points:
        return None
    (pad,), drill = part.pads, part.node.find("pad").find("drill")
    if drill is not None:
        r = drill.values[0] / 2
        points += [raw_geometry.place(pad.at_mm, pad.angle_deg, c) for c in ((-r, -r), (r, -r), (r, r), (-r, r))]
    return placement_anchor._box(points)


@pytest.mark.parametrize("name", FORMS)
def test_the_boxes_of_each_side_are_the_copper_kicad_draws(boards, name: str) -> None:
    parts, found = boards
    for row in range(4):
        ref = f"U{list(FORMS).index(name)}-{row}"
        part, straight = parts[ref], row % 2 == 0
        real = {side: _expected(part, found[ref], side) for side in ("front", "back")}
        sides = [side for side in real if real[side]]
        assert sides
        for side in sides:
            ((ours),) = part.boxes_on(side, part.box)
            assert forms._short_by(ours, real[side]) <= forms._CHORD, (ref, side, ours, real[side])
            if straight and not name.startswith(LARGER):
                assert ours == pytest.approx(real[side], abs=forms._CHORD), (ref, side)
        whole = placement_anchor._box([p for side in sides for p in (real[side][:2], real[side][2:])])
        assert forms._short_by(part.box, whole) <= forms._CHORD, (ref, part.box, whole)
        if straight and not name.startswith(LARGER):
            assert part.box == pytest.approx(whole, abs=forms._CHORD), ref


@pytest.mark.parametrize("name", FORMS)
def test_a_part_measured_at_another_pose_keeps_its_padstack(boards, name: str) -> None:
    """The turned copy of the board is what ``posed`` and ``box_at`` say of the straight one."""
    parts, _ = boards
    for straight, turned in ((0, 1), (2, 3)):
        index = list(FORMS).index(name)
        part, real = parts[f"U{index}-{straight}"], parts[f"U{index}-{turned}"]
        moved = placement_anchor.posed(part, real.at, real.angle)
        assert placement_anchor.box_at(part, real.at, real.angle) == moved.box == pytest.approx(real.box, abs=1e-6)
        for side in ("front", "back"):
            for ours, theirs in zip(moved.boxes_on(side, moved.box), real.boxes_on(side, real.box), strict=True):
                assert ours == pytest.approx(theirs, abs=1e-6)


@pytest.mark.parametrize("name", [n for n in FORMS if n.startswith("bare hole")])
def test_an_unplated_hole_with_an_offset_carries_the_copper_kicad_flashes(boards, name: str) -> None:
    parts, found = boards
    ref = f"U{list(FORMS).index(name)}-0"
    assert parts[ref].pads[0].carries_copper is True and set(found[ref]) >= {"F.Cu", "B.Cu"}


# --- layers that are not measured --------------------------------------------------------------------------------------

BAD = ["layer", "'B.Cu", ["shape", "star"], ["size", 1, 1]]
UNPROVEN = {
    "back layer of an unknown shape": (_hole(FIB, _inner("Inner", 1, 1), BAD), "on B.Cu has shape 'star'"),
    "size given twice": (_hole(CUSTOM, [*WIDE_BACK, ["size", 9, 9]]), "on B.Cu has a repeated size"),
    "inner layer of an unknown shape": (_hole(CUSTOM, ["layer", "'In1.Cu", ["shape", "star"], ["size", 1, 1]], WIDE_BACK), "on In1.Cu has shape 'star'"),
    "no back entry": (_hole(FIB, _inner("Inner", 5, 1)), "holds no 'B.Cu' entry"),
    "no inner entry": (_hole(FIB, WIDE_BACK), "holds no 'Inner' entry"),
}  # fmt: skip


@pytest.mark.parametrize("name", UNPROVEN)
def test_a_padstack_layer_that_is_not_proven_is_not_measured(name: str) -> None:
    pad, reason = UNPROVEN[name]
    root = box._board(box._placed("U1", pad), box._placed("U2", _hole(), at=(20, 0)), inner=INNER)
    with pytest.raises(raw_geometry.RawGeometryError, match="U1.* pad 1.*not measured") as caught:
        placement_anchor.read_parts(root)
    assert reason in str(caught.value), caught.value
    assert [p.reference for p in placement_anchor.read_parts(root, {"U2"})] == ["U2"]


def test_a_layer_the_pad_has_no_copper_on_does_not_refuse_it() -> None:
    pad = _hole(FIB, _inner("Inner", 1, 1), BAD, kind="smd", drill=None, layers=("'F.Cu",))
    (part,) = placement_anchor.read_parts(box._board(box._placed("U1", pad)))
    assert part.box == pytest.approx((2.5, 0.5, 3.5, 1.5))


def test_every_padstack_layer_counts_when_the_board_names_no_copper_layers() -> None:
    root = box._board(box._placed("U1", _hole(FIB, _inner("Inner", 5, 2), WIDE_BACK)))
    root.children.remove(root.find("layers"))
    (part,) = placement_anchor.read_parts(root)
    assert part.box == pytest.approx((0.5, 0.0, 5.5, 2.0))


# --- the tools ----------------------------------------------------------------------------------------------------------

STACK = ('(pad "1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (layers "*.Cu" "*.Mask") (padstack (mode front_inner_back) '
         '(layer "Inner" (shape circle) (size 1 1)) (layer "B.Cu" (shape rect) (size 4 1){more})))')  # fmt: skip
YARD = (-0.6, -0.6, 0.6, 0.6)


def _move(path: str, side: str, x: float) -> dict:
    origin = placement_anchor.outline_rect(write_layer.load(Path(path)))[0].origin
    fns = _build_and_get_fns(MCPServer("test"))
    return fns["place_footprints"](path, [{"reference": "R1", "x": x - origin[0], "y": 30 - origin[1], "layer": f"{side}.Cu"}])


def _two(tmp_path: Path, side: str, more: str = "") -> str:
    return board(tmp_path / "b.kicad_pcb", fp("J1", "F", 30, 30, courtyard("F", YARD), STACK.format(more=more)),
                 fp("R1", side, 70, 70, courtyard(side, YARD), smd(0, 0, side=side)))


def test_a_part_placed_on_the_wide_back_copper_is_reported(tmp_path: Path) -> None:
    """J1's copper is 1 mm wide on the front and 4 mm on the back; a part 1.8 mm away overlaps it on the back only."""
    path = _two(tmp_path, "B")
    on_copper = _move(path, "B", 31.8)
    assert on_copper["status"] == "incomplete" and [c["between"] for c in on_copper["collisions"]] == [["J1", "R1"]], on_copper
    clear = _move(path, "B", 32.8)
    assert clear["status"] == "ok" and clear["collisions"] == [], clear


def test_the_wide_back_copper_takes_no_room_on_the_front(tmp_path: Path) -> None:
    result = _move(_two(tmp_path, "F"), "F", 31.8)
    assert result["status"] == "ok" and result["collisions"] == [], result


def test_a_back_layer_that_is_not_measured_is_no_free_place(tmp_path: Path) -> None:
    """KiCad loads a size given twice and takes the second one; the readers here do not measure such a layer."""
    result = _move(_two(tmp_path, "B", " (size 4 1)"), "B", 31.8)
    assert result["collision_check"] == "not_measured" and "collisions" not in result, result
    assert "J1" in str(result) and "B.Cu" in str(result), result
