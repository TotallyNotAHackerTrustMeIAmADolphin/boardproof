"""The total width over all parallel routes (``cuts`` of report_copper_width; src/boardproof/copper_cut.py; GitHub issue 703).

Fixtures as in tests/test_copper_width.py. A figure is a lower bound of the minimum cut: never over the width worked
out by hand, and here within 3 percent under it.
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest
from kicad_tools.sexp import parse_string
from shapely.geometry import box

from boardproof import copper_cut, copper_width, sheet_current, write_layer
from tests.test_copper_width import board, seg, smd, stub_refill, tht, via, zone_board
from tests.test_zone_fill_pieces import rect

scipy_optimize = pytest.importorskip("scipy.optimize")

BIG = (smd("J1", 100, 80, (3, 3)), smd("J2", 120, 80, (3, 3)))
CUT = [{"net": "VCC", "source": ["J1.1"], "sink": ["J2.1"]}]


def ask(pcb: Path, cuts: list = CUT) -> dict:
    return copper_width.report_copper_width(pcb, ["VCC"], cuts=cuts)


def one(report: dict) -> dict:
    [row] = report["cuts"]
    return row


def assert_cut(value: float, true: float) -> None:
    assert 0.97 * true - 0.01 <= value <= true, (value, true)


def loop(y: float, width: float) -> tuple[str, str, str]:
    return seg((100, 80), (100, y), width), seg((100, y), (120, y), width), seg((120, y), (120, 80), width)


def test_two_parallel_tracks_add_up_and_the_single_path_stays(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BIG, *loop(76, 0.5), *loop(84, 0.8))
    report = ask(pcb)
    row = one(report)
    assert report["status"] == "measured" and row["status"] == "measured"
    assert_cut(row["total_width_mm"], 0.5 + 0.8)  # by hand: one crossing of each track
    assert row["per_layer_mm"] == {"F.Cu": pytest.approx(row["total_width_mm"], abs=0.002)} and row["barrels_mm"] == 0
    assert sorted(round(p["y_mm"]) < 80 for p in row["neck"]) == [False, True]
    assert report["paths"] == copper_width.report_copper_width(pcb, ["VCC"])["paths"]
    assert 0.79 < report["paths"][0]["width_mm"] <= 0.8
    assert "equal share" in report["figures"] and "cuts" not in copper_width.report_copper_width(pcb, ["VCC"])


def test_a_neck_in_one_of_two_layers_is_split_per_layer_and_located(tmp_path: Path) -> None:
    pcb = board(tmp_path, tht("J1", 100, 80, 3, 1.0), tht("J2", 120, 80, 3, 1.0), seg((100, 80), (120, 80), 1.0),
                seg((100, 80), (108, 80), 1.0, "B.Cu"), seg((108, 80), (112, 80), 0.3, "B.Cu"), seg((112, 80), (120, 80), 1.0, "B.Cu"))
    row = one(ask(pcb))
    assert_cut(row["total_width_mm"], 1.0 + 0.3)
    assert_cut(row["per_layer_mm"]["F.Cu"], 1.0)
    assert_cut(row["per_layer_mm"]["B.Cu"], 0.3)
    [neck] = [p for p in row["neck"] if p["layer"] == "B.Cu"]
    assert 108 <= neck["x_mm"] <= 112 and abs(neck["y_mm"] - 80) < 0.2


def test_a_via_counts_with_its_circumference_and_is_listed(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BIG, seg((100, 80), (108, 80), 2.0), via(108, 80), seg((108, 80), (112, 80), 2.0, "B.Cu"), via(112, 80),
                seg((112, 80), (120, 80), 2.0))
    row = one(ask(pcb))
    assert_cut(row["total_width_mm"], math.pi * 0.3)
    assert row["barrels_mm"] == pytest.approx(row["total_width_mm"], abs=0.005) and row["per_layer_mm"] == {}
    assert row["barrels_in_cut"][0]["item"].startswith("via at (1")


def test_a_via_in_a_source_pad_passes_flow_to_the_other_layer(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BIG, via(100, 80), seg((100, 80), (120, 80), 2.0, "B.Cu"), via(120, 80))
    row = one(ask(pcb))
    assert row["status"] == "measured"
    assert_cut(row["total_width_mm"], math.pi * 0.3)


def test_a_drill_in_a_neck_is_not_crossed(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BIG, seg((100, 80), (120, 80), 1.0), via(110, 80))
    assert_cut(one(ask(pcb))["total_width_mm"], 1.0 - 0.3)


def test_pads_that_are_not_connected_get_no_figure(tmp_path: Path) -> None:
    row = one(ask(board(tmp_path, *BIG, seg((100, 80), (108, 80), 1.0), seg((112, 80), (120, 80), 1.0))))
    assert row["status"] == "no_path" and row["total_width_mm"] is None


def test_copper_joined_by_less_than_the_shrink_is_not_called_unconnected(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BIG, seg((100, 80), (108, 80), 1.0), seg((108, 80), (112, 80), 0.003), seg((112, 80), (120, 80), 1.0))
    report = ask(pcb)
    assert report["status"] == "incomplete" and one(report)["total_width_mm"] is None
    assert any("narrower than" in r for r in report["incomplete_reasons"])


def test_a_confirmed_fill_counts_and_a_stale_one_gets_no_figure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def shrink(root) -> None:
        [z] = [c for c in root.children if c.name == "zone"]
        z.children.remove(z.find("filled_polygon"))
        z.append(parse_string(f'(filled_polygon (layer "F.Cu") {rect(97, 77, 103, 83)})'))

    pcb = zone_board(tmp_path)  # two blocks joined by a 0.8 mm bridge
    stub_refill(monkeypatch)
    assert_cut(one(ask(pcb))["total_width_mm"], 0.8)
    stub_refill(monkeypatch, shrink)
    report = ask(pcb)
    assert report["status"] == "incomplete" and one(report)["total_width_mm"] is None
    assert any("stale" in r for r in report["incomplete_reasons"])


def test_touching_terminals_and_a_solver_failure_give_no_figure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    touching = board(tmp_path / "a", smd("J1", 100, 80), smd("J2", 100.5, 80))
    assert "touch" in " ".join(ask(touching)["incomplete_reasons"])
    monkeypatch.setattr(copper_cut, "MAX_TRIANGLES", 2)
    report = ask(board(tmp_path / "b", *BIG, seg((100, 80), (120, 80), 1.0)))
    assert report["status"] == "incomplete" and one(report)["total_width_mm"] is None


@pytest.mark.parametrize("cuts", [
    [], [{"net": "VCC", "source": ["J1.1"]}], [{"net": "VCC", "source": ["J1.1"], "sink": ["J1.1"]}],
    [{"net": "GND", "source": ["J1.1"], "sink": ["J2.1"]}], [{"net": "VCC", "source": ["J1.1"], "sink": ["X9.1"]}],
])
def test_a_bad_cut_is_refused(tmp_path: Path, cuts: list) -> None:
    assert ask(board(tmp_path, *BIG), cuts)["status"] == "error"


@pytest.mark.parametrize(("source", "drill", "true"), [
    (smd("J1", 100, 80, (0.5, 0.5)), (100.5, 0.6), 0.4),
    (tht("J1", 100, 80, 1.0, 0.5), (100.8, 0.7), 0.3),
])
def test_a_hole_partly_under_a_terminal_pad_is_not_crossed(tmp_path: Path, source: str, drill: tuple, true: float) -> None:
    x, d = drill
    pcb = board(tmp_path, source, BIG[1], via(x, 80, 1.0, d), seg((x, 80), (120, 80), 1.0))
    assert one(ask(pcb))["total_width_mm"] <= true


def test_a_track_neck_beside_vias_is_layer_copper_not_barrel(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BIG, seg((100, 80), (108, 80), 0.5), via(108, 80), seg((108, 80), (112, 80), 0.5, "B.Cu"), via(112, 80),
                seg((112, 80), (120, 80), 0.5))
    row = one(ask(pcb))
    assert row["barrels_mm"] < 0.01
    assert_cut(sum(row["per_layer_mm"].values()), 0.5)


@pytest.mark.parametrize(("near", "true"), [((), 1.0), (((100, 0.3),), 1.3)])
def test_a_drilled_pad_apart_from_the_surface_pad_of_its_number_is_a_terminal(tmp_path: Path, near: tuple, true: float) -> None:
    second = tht("J1", 100, 90, 3, 1.0).replace('(property "Reference" "J1"', '(property "Reference" "J9"')
    pads = second[second.index("(pad "):-1]
    first = smd("J1", 100, 80, (3, 3))[:-1] + " " + pads.replace("(at 0 0)", "(at 0 10)") + ")"
    extra = [t for _x, w in near for t in (seg((100, 80), (120, 80), w),)]
    pcb = board(tmp_path, first, BIG[1], seg((100, 90), (120, 90), 1.0), seg((120, 90), (120, 80), 1.0), *extra)
    assert_cut(one(ask(pcb))["total_width_mm"], true)


@pytest.mark.parametrize("extra", ["piece", "arc"])
def test_a_net_with_a_reason_gets_no_figure_though_it_is_joined(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: str) -> None:
    def add(root) -> None:
        [z] = [c for c in root.children if c.name == "zone"]
        z.append(parse_string(f'(filled_polygon (layer "F.Cu") {rect(97, 85, 103, 95)})'))

    stub_refill(monkeypatch, add if extra == "piece" else None)
    pcb = zone_board(tmp_path)
    if extra == "arc":
        root = write_layer.load(pcb)
        root.append(parse_string('(arc (start 100 80) (mid 101 81) (end 102 80) (width 0.2) (layer "F.Cu") (net 1) '
                                 '(uuid "00000000-0000-4000-8000-999999999999"))'))
        write_layer.save(root, pcb)
    assert one(ask(pcb))["total_width_mm"] is None


def test_an_unsolved_program_and_a_hole_shared_by_both_sides_give_no_figure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shared = board(tmp_path / "a", smd("J1", 100, 80), smd("J2", 101.2, 80), via(100.6, 80, 0.6, 0.4), seg((100, 80), (101.2, 80), 0.2))
    assert "share a via" in " ".join(ask(shared)["incomplete_reasons"])
    real = scipy_optimize.linprog

    def stopped(*args, **kwargs):
        result = real(*args, **kwargs)
        result.status = 1
        return result

    monkeypatch.setattr(scipy_optimize, "linprog", stopped)
    assert one(ask(board(tmp_path / "b", *BIG, seg((100, 80), (120, 80), 1.0))))["total_width_mm"] is None


def test_pads_joined_by_a_via_alone_say_so(tmp_path: Path) -> None:
    report = ask(board(tmp_path, smd("J1", 100, 80), smd("J2", 100, 80, layer="B.Cu"), via(100, 80)))
    assert one(report)["total_width_mm"] is None and "no copper between" in " ".join(report["incomplete_reasons"])


def test_two_layers_joined_mid_way_add_up(tmp_path: Path) -> None:
    pcb = board(tmp_path, tht("J1", 100, 80, 3, 1.0), tht("J2", 120, 80, 3, 1.0), seg((100, 80), (120, 80), 1.0),
                seg((100, 80), (120, 80), 1.0, "B.Cu"), via(110, 80))
    assert_cut(one(ask(pcb))["total_width_mm"], 1.4)


def through(x: float, *front: str) -> tuple[str, ...]:
    """A via at x on the edge of J1 (its pad ends at 101.5), on by B.Cu and up again before J2."""
    return (*BIG, via(x, 80), *front, seg((x, 80), (112, 80), 2.0, "B.Cu"), via(112, 80), seg((112, 80), (120, 80), 2.0))


@pytest.mark.parametrize("x", [101.5, 101.65])
def test_copper_round_a_partly_covered_hole_feeds_its_barrel(tmp_path: Path, x: float) -> None:
    assert one(ask(board(tmp_path, *through(x, seg((100, 80), (x, 80), 2.0)))))["total_width_mm"] >= 0.9


def test_a_pad_touching_little_of_a_barrel_feeds_it_little(tmp_path: Path) -> None:
    assert one(ask(board(tmp_path, *through(101.649))))["total_width_mm"] <= 0.55


def test_a_thermal_via_passes_no_more_than_its_barrel(tmp_path: Path) -> None:
    pin = tht("J1", 100, 80, 1.0, 0.4)
    first = smd("J1", 100, 80, (3, 3))[:-1] + " " + pin[pin.index("(pad "):-1] + ")"
    pcb = board(tmp_path, first, tht("J2", 120, 80, 3, 1.0), seg((100, 80), (120, 80), 2.0, "B.Cu"))
    assert one(ask(pcb))["total_width_mm"] <= math.pi * 0.4


def test_the_cut_through_a_touched_rim_is_in_a_layer_and_in_the_neck(tmp_path: Path) -> None:
    row = one(ask(board(tmp_path, *through(101.5))))
    split = sum(row["per_layer_mm"].values()) + row["barrels_mm"]
    assert split == pytest.approx(row["total_width_mm"], abs=0.01)
    assert sum(p["width_mm"] for p in row["neck"]) == pytest.approx(sum(row["per_layer_mm"].values()), abs=0.01)


def test_a_contact_piece_that_is_no_triangle_side_is_refused() -> None:
    mesh = sheet_current._Mesh(sheet_current.Sheet(box(0, 0, 1, 1), 1.0, [sheet_current.Contact(box(-0.1, 0, 0, 1), 0)]))
    n = len(mesh.pts)
    mesh._add(np.array([[5.0, 5.0], [6.0, 6.0]]))  # two points no triangle has
    mesh.segs = np.concatenate([mesh.segs, [[n, n + 1]]])
    mesh.touch = np.concatenate([mesh.touch, [0]])
    with pytest.raises(sheet_current.Unsettled):
        mesh._number()
