"""The collision report compares the courtyard outlines, not their boxes (issue 637). The reference of every
case is kicad-cli's DRC on the same board (the reported round test point: the case "circle, a part in the corner of its box")."""

from __future__ import annotations

import ast
import itertools
import math
import re
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import courtyard_area, placement_anchor, write_layer
from tests.test_placement_toolset import _build_and_get_fns
from tests.two_sided_board import board, courtyard, drc_pairs, fp, pth, smd

_STROKE = "(stroke (width 0.05) (type solid))"


def circle(side: str, r: float, x: float = 0.0, y: float = 0.0) -> str:
    return f'(fp_circle (center {x} {y}) (end {x + r} {y}) {_STROKE} (fill no) (layer "{side}.CrtYd"))'


def lines(side: str, *points: tuple[float, float], closed: bool = True) -> str:
    ring = [*points, points[0]] if closed else list(points)
    return " ".join(f'(fp_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) {_STROKE} (layer "{side}.CrtYd"))'
                    for a, b in zip(ring, ring[1:], strict=False))


def poly(side: str, *points: tuple[float, float]) -> str:
    pts = " ".join(f"(xy {x} {y})" for x, y in points)
    return f'(fp_poly (pts {pts}) {_STROKE} (fill no) (layer "{side}.CrtYd"))'


def pill(side: str) -> str:
    """Two half circles of radius 2 at x = -2 and 2, joined by two lines."""
    arcs = [((2, -2), (4, 0), (2, 2)), ((-2, 2), (-4, 0), (-2, -2))]
    out = [f'(fp_arc (start {s[0]} {s[1]}) (mid {m[0]} {m[1]}) (end {e[0]} {e[1]}) {_STROKE} (layer "{side}.CrtYd"))'
           for s, m, e in arcs]
    return " ".join(out) + " " + lines(side, (-2, -2), (2, -2), closed=False) + " " + lines(side, (2, 2), (-2, 2), closed=False)


SMALL = (-0.5, -0.5, 0.5, 0.5)
L = ((-3, -3), (3, -3), (3, -1), (-1, -1), (-1, 3), (-3, 3))  # the notch is x > -1, y > -1


def part(ref: str, x: float, y: float, *items: str, side: str = "F", angle: float = 0, pad: str | None = None) -> str:
    return fp(ref, side, x, y, *items, pad or smd(0, 0, 0.4, 0.4, side), angle=angle)


def small(ref: str, x: float, y: float, side: str = "F") -> str:
    return part(ref, x, y, courtyard(side, SMALL), side=side)


# name: (footprint A, footprint B, whether KiCad reports the pair)
CASES = {
    "circle, a part in the corner of its box": (part("A", 30, 30, circle("F", 3)), small("B", 32.8, 32.8), False),
    "circle, a part on its rim": (part("A", 30, 30, circle("F", 3)), small("B", 32.4, 32.4), True),
    "circle, barely into a side": (part("A", 30, 30, circle("F", 3)), small("B", 33.48, 30), True),
    "two circles apart, boxes into each other": (part("A", 30, 30, circle("F", 2)), part("B", 33, 33, circle("F", 2)), False),
    "two circles into each other": (part("A", 30, 30, circle("F", 2)), part("B", 32.7, 32.7, circle("F", 2)), True),
    "two circles that touch": (part("A", 30, 30, circle("F", 2)), part("B", 34, 30, circle("F", 2)), False),
    "turned rectangle, a part off its slope": (part("A", 30, 30, courtyard("F", (-3, -3, 3, 3)), angle=45), small("B", 33, 33), False),
    "turned rectangle, a part on its tip": (part("A", 30, 30, courtyard("F", (-3, -3, 3, 3)), angle=45), small("B", 34.5, 30), True),
    "L of lines, a part in the notch": (part("A", 30, 30, lines("F", *L), pad=smd(-2, -2)), small("B", 31, 31), False),
    "L of lines, a part on the arm": (part("A", 30, 30, lines("F", *L), pad=smd(-2, -2)), small("B", 31, 28), True),
    "L polygon, a part in the notch": (part("A", 30, 30, poly("F", *L), pad=smd(-2, -2)), small("B", 31, 31), False),
    "L polygon turned": (part("A", 30, 30, poly("F", *L), angle=90, pad=smd(-2, -2)), small("B", 31, 29), False),
    "arcs and lines, off the round end": (part("A", 30, 30, pill("F")), small("B", 34, 32), False),
    "arcs and lines, on the round end": (part("A", 30, 30, pill("F")), small("B", 34.2, 30), True),
    "back circles apart": (part("A", 30, 30, circle("B", 2), side="B"), part("B", 33, 33, circle("B", 2), side="B"), False),
    "back circles meeting": (part("A", 30, 30, circle("B", 2), side="B"), part("B", 32.7, 32.7, circle("B", 2), side="B"), True),
    "inside a ring": (part("A", 30, 30, circle("F", 4), circle("F", 2), pad=smd(3, 0)), small("B", 30, 30), False),
    "across a ring": (part("A", 30, 30, circle("F", 4), circle("F", 2), pad=smd(3, 0)), small("B", 31.8, 30), True),
    "a hole off the circle": (part("A", 30, 30, circle("F", 3)), part("B", 33.5, 33.5, pad=pth(0, 0)), False),
    "in the corner of a rounded hole": (part("A", 30, 30, circle("F", 6), '(fp_rect (start -3 -3) (end 3 3) (radius 1.5) '
                                        f'{_STROKE} (fill no) (layer "F.CrtYd"))', pad=smd(4.5, 0)), small("B", 32.4, 32.4), True),
    "off the corner of a fully rounded rectangle, turned": (
        part("A", 30, 30, f'(fp_rect (start -3 -2) (end 3 2) (radius 2) {_STROKE} (fill no) (layer "F.CrtYd"))', angle=90),
        small("B", 32.2, 33.2), False),
    "a pin outside its own circle": (part("A", 30, 30, circle("F", 1), pad=pth(4, 0)), small("B", 34, 30), True),
    "a hole in the circle": (part("A", 30, 30, circle("F", 3)), part("B", 32.2, 32.2, pad=pth(0, 0)), True),
}


def _report(path: str, moved: set[str]) -> dict:
    root = write_layer.load(Path(path))
    return placement_anchor.collision_report(root, root, moved, Path(path))


def _between(report: dict) -> list[list[str]]:
    return [c["between"] for c in report["collisions"]]


def _moved_to(text: str, ref: str, dx: float, dy: float) -> str:
    """The case's footprint, built around page (30, 30), as footprint ``ref`` moved by ``(dx, dy)``."""
    text = re.sub(r"\(at (\S+) (\S+) ", lambda m: f"(at {float(m[1]) + dx} {float(m[2]) + dy} ", text, count=1)
    return re.sub(r'"Reference" "[AB]"', f'"Reference" "{ref}"', text)


def test_the_report_finds_what_kicad_finds(tmp_path):
    """Every case on one board, so kicad-cli runs once: case k is Ak with Bk, 15 mm from its neighbours."""
    footprints = []
    for k, (a, b, _collide) in enumerate(CASES.values()):
        dx, dy = 15 * (k % 5), 15 * (k // 5)
        footprints += [_moved_to(a, f"A{k}", dx, dy), _moved_to(b, f"B{k}", dx, dy)]
    path = board(tmp_path / "b.kicad_pcb", *footprints)
    wanted = {name: sorted([f"A{k}", f"B{k}"]) for k, (name, case) in enumerate(CASES.items()) if case[2]}
    assert {pair for pairs in drc_pairs(path).values() for pair in pairs} == {tuple(v) for v in wanted.values()}
    for side in "AB":
        report = _report(path, {f"{side}{k}" for k in range(len(CASES))})
        assert sorted(_between(report)) == sorted(wanted.values()), report
        assert not any("by_box" in c for c in report["collisions"]), report


@pytest.mark.parametrize("outline, at", [
    (lines("F", (-3, -3), (3, -3), (3, 3), (-3, 3), closed=False), (32.8, 32.8)),  # open
    (lines("F", (-3, -3), (3, 3), (3, -3), (-3, 3)), (32.8, 32.8)),  # crosses itself
    (circle("F", 2) + " " + circle("F", 2, 1), (32.8, 31.9)),  # outlines that cross
    (lines("F", (-3, 3), (-3, -3), (3, -3), closed=False) + ' (fp_curve (pts (xy 3 -3) (xy 3 0) (xy 0 3) (xy -3 3)) '
     '(stroke (width 0.05) (type solid)) (layer "F.CrtYd"))', (32.8, 32.8)),  # a Bezier curve: its polyline is not proven
])
def test_an_outline_that_cannot_be_used_counts_as_its_box_and_the_report_says_so(tmp_path, outline, at):
    path = board(tmp_path / "b.kicad_pcb", part("A", 30, 30, outline), small("B", *at))
    report = _report(path, {"B"})
    assert _between(report) == [["A", "B"]], report
    assert report["collisions"][0]["by_box"] == ["A"], report


def _rules(path: str, text: str) -> None:
    Path(path).with_suffix(".kicad_dru").write_text(text, encoding="utf-8")


def test_a_courtyard_clearance_rule_keeps_the_outlines_apart_by_its_value(tmp_path):
    path = board(tmp_path / "b.kicad_pcb", part("A", 30, 30, circle("F", 3)), small("B", 32.8, 32.8))
    _rules(path, '(version 1)\n(rule "gap" (constraint courtyard_clearance (min 1mm)))\n')
    assert drc_pairs(path)
    assert _between(_report(path, {"B"})) == [["A", "B"]]


def test_custom_rules_that_cannot_be_read_leave_the_boxes_and_the_report_says_so(tmp_path):
    path = board(tmp_path / "b.kicad_pcb", part("A", 30, 30, circle("F", 3)), small("B", 32.8, 32.8))
    _rules(path, '(version 1)\n(rule "gap" (constraint courtyard_clearance (min 1 + 1mm)))\n')
    report = _report(path, {"B"})
    assert _between(report) == [["A", "B"]], report
    assert "custom rules" in report["collision_outlines_not_used"], report


def test_place_footprints_round_test_point_beside_two_neighbours(tmp_path):
    """The reported case: a round test point, a neighbour in each of two corners of its box."""
    path = board(tmp_path / "b.kicad_pcb", part("TP1", 60, 60, circle("F", 1.25), pad=pth(0, 0, 1.5, 0.7)),
                 small("R1", 31.45, 31.45), small("R2", 28.55, 31.45))
    origin = placement_anchor.outline_rect(write_layer.load(Path(path)))[0].origin
    tools = _build_and_get_fns(MCPServer("test"))
    answer = tools["place_footprints"](path, [{"reference": "TP1", "x": 30 - origin[0], "y": 30 - origin[1]}])
    assert answer["status"] == "ok" and answer["collisions"] == [], answer


def test_the_outline_moves_with_a_planned_box_and_another_box_is_taken_as_it_is(tmp_path):
    path = board(tmp_path / "b.kicad_pcb", part("A", 60, 60, circle("F", 3)), small("B", 32.8, 32.8))
    parts = placement_anchor.read_parts(write_layer.load(Path(path)))
    onto = placement_anchor.shift(parts[0].box, -30, -30)

    def pairs(box: placement_anchor.Box) -> list[dict]:
        return placement_anchor.collisions({"A": box}, parts, Path(path))

    assert pairs(onto) == []  # beside the circle at its new place
    assert pairs(placement_anchor.shift(onto, 0, 0.5)) != []  # on it there
    assert pairs((onto[0], onto[1], onto[2] + 1, onto[3])) != []  # no translation of the measured box: the box counts


def test_an_outline_that_raises_counts_as_its_box(tmp_path, monkeypatch):
    path = board(tmp_path / "b.kicad_pcb", part("A", 30, 30, circle("F", 3)), small("B", 32.8, 32.8))
    monkeypatch.setattr(courtyard_area, "side_area", lambda *a, **k: 1 / 0)
    assert _report(path, {"B"})["collisions"][0]["by_box"] == ["A", "B"]


def test_a_refusal_names_the_rules_that_cannot_be_read_and_a_missing_board_gives_no_distance(tmp_path):
    path = board(tmp_path / "b.kicad_pcb", part("A", 30, 30, circle("F", 3)), small("B", 32.8, 32.8))
    assert placement_anchor.courtyard_gap(tmp_path / "gone.kicad_pcb") is None
    _rules(path, "(version 1)\n(rule")
    parts = placement_anchor.read_parts(write_layer.load(Path(path)))
    [pair] = placement_anchor.collisions({"B": parts[1].box}, parts, Path(path))
    assert "custom rules" in placement_anchor.pair_text(pair), pair


def test_every_caller_of_the_collision_check_passes_the_board():
    needed = {"collisions": 3, "collision_report": 4, "plan_edge_placement": 5}  # positional arguments up to the board
    short, seen = [], 0
    for source in Path(placement_anchor.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
            if name in needed:
                seen += 1
                if len(node.args) < needed[name]:
                    short.append(f"{source.name}:{node.lineno}")
    assert seen >= 10 and not short, short


@pytest.mark.parametrize("sag", [None, 5e-4])
def test_a_fully_rounded_rectangle_has_its_area_at_every_quarter_turn(sag):
    for radius, angle in itertools.product((2, 3), (0, 90, 180, 270)):
        node = write_layer.parse_string(part("A", 30, 30, f'(fp_rect (start -3 -2) (end 3 2) (radius {radius}) {_STROKE} '
                                             '(fill no) (layer "F.CrtYd"))'))
        area, broken, _rings = courtyard_area.side_area(node, (30, 30), angle, "F.CrtYd", sag)
        assert not broken and area.area == pytest.approx(24 - (4 - math.pi) * 4, abs=0.01), (radius, angle)


@pytest.mark.parametrize("radius", ["0", "0.000000000000001", "0.00000000000001"])
def test_a_corner_radius_below_kicads_unit_is_no_rounding(radius):
    node = write_layer.parse_string(part("A", 30, 30, f'(fp_rect (start -3 -2) (end 3 2) (radius {radius}) {_STROKE} '
                                         '(fill no) (layer "F.CrtYd"))'))
    area, broken, _rings = courtyard_area.side_area(node, (61.85, 100.05), 0, "F.CrtYd")
    assert not broken and area.area == pytest.approx(24)


def test_an_empty_shape_is_never_a_usable_area():
    node = write_layer.parse_string(part("A", 30, 30, circle("F", 0)))
    area, broken, _rings = courtyard_area.side_area(node, (30, 30), 0, "F.CrtYd")
    assert area is None and broken
