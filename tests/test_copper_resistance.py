"""report_copper_resistance (src/boardproof/copper_resistance.py, sheet_current.py; GitHub issue 561).

Every expected resistance is a closed formula: straight strip (length over width), L corner (0.5587 squares), two discs on
a wide sheet (acosh), a barrel (pi (d + t) t) and strips in parallel. The reported range has to hold it.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from shapely import affinity
from shapely.geometry import Point, Polygon, box

from boardproof import copper_resistance as cr
from boardproof import sheet_current as sc
from boardproof import write_layer
from tests import test_copper_width as w
from tests.test_copper_width import seg, smd, tht, via, zone_board
from tests.test_zone_fill_pieces import rect, zone

RHO = 1.724e-5  # ohm mm
T = 0.035
GROWN = 2 * 0.003  # both terminals are drawn this much larger
BIG = (smd("J1", 100, 80, (2, 2)), smd("J2", 120, 80, (2, 2)))
STUB = w.stub_refill


def stackup(dielectric: float = 1.51, copper: str = "(thickness 0.035)", inner: bool = False) -> str:
    cu = "".join(f'(layer "{n}" (type "copper") {copper}) (layer "d{n}" (type "core") (thickness {dielectric}))'
                 for n in (("F.Cu", "In1.Cu", "In2.Cu") if inner else ("F.Cu",)))
    return f'(stackup (layer "F.Mask" (type "Top Solder Mask") (thickness 0.01)) {cu} (layer "B.Cu" (type "copper") {copper}))'


def board(tmp_path: Path, *nodes: str, stack: str | None = None) -> Path:
    return with_stackup(w.board(tmp_path, *nodes), stackup() if stack is None else stack)


def with_stackup(pcb: Path, stack: str) -> Path:
    root = write_layer.load(pcb)
    if stack:
        root.find("setup").append(parse_string(stack))
    write_layer.save(root, pcb)
    return pcb


def ask(pcb: Path, source=("J1.1",), sink=("J2.1",), current=10.0, net="VCC", **kw) -> dict:
    return cr.report_copper_resistance(pcb, [{"net": net, "source": list(source), "sink": list(sink), "current_a": current}], **kw)


def only(report: dict) -> dict:
    assert report["status"] == "measured", report["incomplete_reasons"] if "incomplete_reasons" in report else report
    [path] = report["paths"]
    return path


def holds(path: dict, squares: float, slack: float = 0.0) -> None:
    low, high = path["resistance_range_mohm"]
    true = squares * RHO / T * 1e3
    assert low * (1 - slack) - 1e-9 <= true <= high * (1 + slack) + 1e-9, (low, true, high)
    assert low <= path["resistance_mohm"] * 1.0002 and path["resistance_mohm"] <= high * 1.0002


# --- the solver against closed formulas ------------------------------------------------------------------------------


def solve(poly, a, b, tolerance=0.02) -> sc.Solution:
    return sc.solve([sc.Sheet(poly.difference(a.union(b)), 1.0, [sc.Contact(a, 0), sc.Contact(b, 1)])], [], 2, 0, 1, tolerance)


@pytest.mark.parametrize("angle", [0, 33, 45])
def test_a_strip_is_length_over_width_at_any_angle(angle: int) -> None:
    turn = [affinity.rotate(g, angle, origin=(0, 0)) for g in (box(0, 0, 20, 1), box(-1, -1, 1, 2), box(19, -1, 21, 2))]
    got = solve(*turn)
    assert got.low_ohm == pytest.approx(18, rel=1e-6) and got.high_ohm == pytest.approx(18, rel=1e-6)


@pytest.mark.parametrize("tolerance", [0.05, 0.01, 0.003])
def test_an_l_corner_is_0_5587_squares_and_the_range_is_as_narrow_as_asked(tolerance: float) -> None:
    corner = Polygon([(0, 0), (10, 0), (10, 1), (1, 1), (1, 10), (0, 10)])
    got = solve(corner, box(9, -1, 11, 2), box(-1, 9, 2, 11), tolerance)
    assert got.low_ohm < 16.5587 < got.high_ohm
    assert got.high_ohm - got.low_ohm <= tolerance * 16.6


def test_two_discs_on_a_wide_sheet_follow_the_acosh_formula() -> None:
    a, b = (Point(x, 0).buffer(0.5, quad_segs=32) for x in (-5, 5))
    got = solve(box(-100, -100, 100, 100), a, b, 0.03)
    assert got.low_ohm < math.acosh(10) / math.pi < got.high_ohm


def test_a_range_that_cannot_close_gives_no_figure(monkeypatch: pytest.MonkeyPatch) -> None:
    corner = Polygon([(0, 0), (10, 0), (10, 1), (1, 1), (1, 10), (0, 10)])
    monkeypatch.setattr(sc, "MAX_TRIANGLES", 50)
    with pytest.raises(sc.Unsettled, match="triangles"):
        solve(corner, box(9, -1, 11, 2), box(-1, 9, 2, 11), 0.001)
    monkeypatch.undo()
    monkeypatch.setattr(sc, "MAX_ROUNDS", 1)
    with pytest.raises(sc.Unsettled, match="did not close"):
        solve(corner, box(9, -1, 11, 2), box(-1, 9, 2, 11), 0.001)


def test_very_sharp_corners_are_meshed() -> None:
    spike = Polygon([(0, 0), (20, 0), (20, 2), (10, 2), (9.9, 0.05), (9.8, 2), (0, 2)])
    got = solve(spike, box(-1, -1, 1, 3), box(19, -1, 21, 3))
    assert got.low_ohm > 9  # more than the full strip


@pytest.mark.parametrize("width", [0.05, 0.1, 0.25])
@pytest.mark.parametrize("angle", [0, 1, 7, 15, 30, 73])
def test_thin_straight_tracks_at_odd_angles_match_formula(width: float, angle: int) -> None:
    """Issue 742: thin straight tracks between square pads at odd angles (especially 7 deg) must settle near L / (w * t * sigma)."""
    from shapely.geometry import LineString
    from shapely.ops import unary_union

    grow = 0.003
    rad = math.radians(angle)
    x1, y1 = 100.0, 80.0
    x2, y2 = x1 + 20.0 * math.cos(rad), y1 + 20.0 * math.sin(rad)
    p1 = box(x1 - 0.05, y1 - 0.05, x1 + 0.05, y1 + 0.05)
    p2 = box(x2 - 0.05, y2 - 0.05, x2 + 0.05, y2 + 0.05)
    track = LineString([(x1, y1), (x2, y2)]).buffer(width / 2, cap_style="round")
    c1, c2 = p1.buffer(grow, join_style="mitre"), p2.buffer(grow, join_style="mitre")
    bare = unary_union([p1, p2, track]).simplify(0.002).difference(unary_union([c1, c2]))
    if bare.geom_type != "Polygon":
        bare = max((g for g in bare.geoms if g.geom_type == "Polygon"), key=lambda g: g.area)
    siemens = T / RHO
    got = sc.solve([sc.Sheet(bare, siemens, [sc.Contact(c1, 0), sc.Contact(c2, 1)])], [], 2, 0, 1, 0.02)
    expected = (20.0 - 0.1 - 2 * grow) / (width * siemens)
    mid = (got.low_ohm + got.high_ohm) / 2
    assert mid == pytest.approx(expected, rel=0.05)
    assert got.high_ohm - got.low_ohm <= 0.02 * mid


def test_encroached_edge_cases() -> None:
    """Direct checks on _Mesh._encroached: empty input, zero-length segment, exact boundary, collinear, negative coords, NaN."""
    import numpy as np

    poly = box(-2, -1, 2, 1)
    mesh = sc._Mesh(sc.Sheet(poly, 1.0, [sc.Contact(box(-2.5, -1, -2, 1), 0), sc.Contact(box(2, -1, 2.5, 1), 1)]), build=False)
    # Use a controlled segment array: normal [-2, 0]..[2, 0] (r=2) and degenerate [0, 0]..[0, 0]
    mesh.pts = np.array([[-2.0, 0.0], [2.0, 0.0], [0.0, 0.0]])
    mesh.segs = np.array([[0, 1], [2, 2]])
    assert not mesh._encroached(np.empty((0, 2))).any()
    assert mesh._encroached(np.array([[0.0, 0.5]])).tolist() == [True, False]  # strictly inside, negative-coord seg
    for outside in ([[0.0, 2.0]], [[2.0, 0.0]], [[-2.0, 0.0]], [[3.0, 0.0]], [[float("nan"), 0.0]]):
        assert not mesh._encroached(np.array(outside)).any(), outside


# --- boards ----------------------------------------------------------------------------------------------------------


def test_a_straight_track_with_its_loss_and_equivalent_width(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BIG, seg((100, 80), (120, 80), 1.0))
    before = pcb.read_bytes()
    path = only(ask(pcb))
    holds(path, 18 - GROWN)
    ohm = 18 * RHO / T
    assert path["loss_w"] == pytest.approx(ohm * 100, rel=1e-3) and path["voltage_drop_mv"] == pytest.approx(ohm * 1e4, rel=1e-3)
    assert path["loss_by_layer_w"] == {"F.Cu": pytest.approx(path["loss_w"], rel=1e-3)} and path["loss_in_barrels_w"] == 0
    spot = path["tightest_spots"][0]
    assert spot["equivalent_width_mm"] == pytest.approx(1.0, rel=1e-3) and spot["layer"] == "F.Cu" and "track" in spot["on"]
    assert spot["current_a_per_mm"] == pytest.approx(10, rel=1e-3) and spot["current_density_a_per_mm2"] == pytest.approx(10 / T, rel=1e-3)
    assert pcb.read_bytes() == before


def test_a_thin_track_at_7_degrees_is_measured_through_the_tool(tmp_path: Path) -> None:
    """Issue 742, the board it reports: 0.1 mm x 20 mm between 0.1 mm pads; 98 mOhm = 19.9 mm / (0.1 mm x 35 um x copper)."""
    x, y = round(100 + 20 * math.cos(math.radians(7)), 6), round(75 + 20 * math.sin(math.radians(7)), 6)
    pcb = board(tmp_path, smd("J1", 100, 75, (0.1, 0.1)), smd("J2", x, y, (0.1, 0.1)), seg((100, 75), (x, y), 0.1))
    path = only(ask(pcb, copper_um=35.0, current=1.0))
    assert path["status"] == "measured" and path["resistance_mohm"] == pytest.approx(98.0, rel=0.03)


def test_parallel_strips_add_up(tmp_path: Path) -> None:
    tall = (smd("J1", 100, 80, (2, 6)), smd("J2", 120, 80, (2, 6)))
    pcb = board(tmp_path, *tall, seg((100, 78), (120, 78), 1.0), seg((100, 82), (120, 82), 0.5))
    path = only(ask(pcb))
    holds(path, (18 - GROWN) / 1.5)
    assert path["tightest_spots"][0]["equivalent_width_mm"] == pytest.approx(1.5, rel=1e-3)


def test_an_l_shaped_zone_is_the_strip_plus_one_corner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    STUB(monkeypatch)
    pts = "(pts " + " ".join(f"(xy {x} {y})" for x, y in [(100, 75), (111, 75), (111, 86), (109, 86), (109, 77), (100, 77)]) + ")"
    pcb = board(tmp_path, smd("J1", 100, 76, (2, 3)), smd("J2", 110, 86, (3, 2)),
                zone(("F.Cu", pts), net=(1, "VCC"), outline=(99, 74, 112, 88)))
    path = only(ask(pcb, tolerance_percent=1))
    holds(path, (8 + 8 - GROWN) / 2 + 0.5587)
    spot = path["tightest_spots"][0]
    assert math.hypot(spot["x_mm"] - 109, spot["y_mm"] - 77) < 0.5  # the current crowds at the inner corner
    assert spot["equivalent_width_mm"] < 1.6 and any("zone" in on for on in spot["on"])


def via_board(tmp_path: Path, dielectric: float, *extra: str, at=((110, 80),)) -> Path:
    return board(tmp_path, smd("J1", 100, 80, (2, 2)), smd("J2", 120, 80, (2, 2), layer="B.Cu"), seg((100, 80), (110, 80), 2.0),
                 seg((110, 80), (120, 80), 2.0, layer="B.Cu"), *(via(x, y) for x, y in at), *extra, stack=stackup(dielectric))


def test_a_barrel_adds_length_over_its_plated_ring(tmp_path: Path) -> None:
    ends = [only(ask(via_board(tmp_path / str(d), d), tolerance_percent=0.5)) for d in (1.0, 11.0)]
    grown = ends[1]["resistance_mohm"] - ends[0]["resistance_mohm"]  # the copper is the same: only the barrel is longer
    assert grown == pytest.approx(RHO * 10 / (math.pi * (0.3 + 0.02) * 0.02) * 1e3, rel=2e-3)
    [barrel] = ends[0]["busiest_barrels"]
    assert barrel["current_a"] == pytest.approx(10, rel=1e-3) and barrel["item"] == "via at (110, 80)"
    assert barrel["current_density_a_per_mm2"] == pytest.approx(10 / (math.pi * 0.32 * 0.02), rel=2e-3)
    assert barrel["loss_w"] == pytest.approx(100 * RHO * 1.035 / (math.pi * 0.32 * 0.02), rel=2e-3)
    for path in ends:
        assert sum(path["loss_by_layer_w"].values()) + path["loss_in_barrels_w"] == pytest.approx(path["loss_w"], rel=6e-3)
        assert set(path["loss_by_layer_w"]) == {"F.Cu", "B.Cu"}


def test_two_vias_side_by_side_share_the_current(tmp_path: Path) -> None:
    path = only(ask(via_board(tmp_path, 1.51, at=((110, 79.6), (110, 80.4)))))
    assert path["barrels_count"] == 2
    assert [v["current_a"] for v in path["busiest_barrels"]] == [pytest.approx(5, rel=0.02)] * 2


def test_a_drilled_terminal_is_one_potential_on_every_layer(tmp_path: Path) -> None:
    pcb = board(tmp_path, tht("J1", 100, 80), tht("J2", 120, 80), seg((100, 80), (120, 80), 1.0), seg((100, 80), (120, 80), 1.0, "B.Cu"))
    both = only(ask(pcb))
    one = only(ask(board(tmp_path / "1", tht("J1", 100, 80), tht("J2", 120, 80), seg((100, 80), (120, 80), 1.0))))
    assert both["barrels_count"] == 0
    assert both["resistance_mohm"] == pytest.approx(one["resistance_mohm"] / 2, rel=0.02)


def test_several_pads_are_one_terminal(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BIG, smd("J3", 100, 90, (2, 2)), seg((100, 80), (120, 80), 1.0), seg((100, 90), (120, 80), 1.0))
    alone = only(ask(pcb))["resistance_mohm"]
    assert only(ask(pcb, source=("J1.1", "J3.1")))["resistance_mohm"] < 0.7 * alone


def test_a_neck_is_the_tightest_spot(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BIG, seg((100, 80), (108, 80), 2.0), seg((108, 80), (112, 80), 0.4), seg((112, 80), (120, 80), 2.0))
    spot = only(ask(pcb))["tightest_spots"][0]
    assert 107.5 < spot["x_mm"] < 112.5 and 0.33 < spot["equivalent_width_mm"] <= 0.401


def test_a_place_with_hardly_any_current_is_not_listed_as_tight(tmp_path: Path) -> None:
    pcb = board(tmp_path, smd("J1", 100, 80, (6, 6)), smd("J2", 104.6, 80, (3, 6)), seg((100, 80), (104, 80), 0.3))
    [spot] = only(ask(pcb))["tightest_spots"]  # all else lies within 2 mm of it or carries nothing
    assert spot["equivalent_width_mm"] == pytest.approx(0.3, rel=1e-3)
    wide = board(tmp_path / "w", *BIG, seg((100, 80), (105, 80), 0.1), seg((105, 80), (120, 80), 2.0))
    assert all(s["equivalent_width_mm"] < 1.01 for s in only(ask(wide))["tightest_spots"])


def test_the_temperature_and_the_given_thickness_scale_the_figure(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BIG, seg((100, 80), (120, 80), 1.0))
    base = only(ask(pcb))["resistance_mohm"]
    assert only(ask(pcb, copper_temp_c=100))["resistance_mohm"] == pytest.approx(base * (1 + 0.00393 * 80), rel=1e-3)
    report = ask(pcb, copper_um=70)
    assert report["parameters"]["barrel_length_from"] == "stackup"
    assert only(report)["resistance_mohm"] == pytest.approx(base / 2, rel=1e-3)
    assert report["parameters"]["copper_um_from"] == "copper_um" and report["parameters"]["copper_um"]["F.Cu"] == 70
    assert only(ask(pcb, copper_um={"F.Cu": 17.5}))["resistance_mohm"] == pytest.approx(base * 2, rel=1e-3)


def test_no_copper_between_the_pads_is_no_path(tmp_path: Path) -> None:
    report = ask(board(tmp_path, *BIG, seg((100, 80), (105, 80)), seg((105, 80), (120, 80), net=w.GND)))
    [path] = report["paths"]
    assert path["status"] == "no_path" and path["resistance_mohm"] is None and path["loss_w"] is None


# --- what gives no figure --------------------------------------------------------------------------------------------


def refused(report: dict, word: str) -> None:
    assert report["status"] == "incomplete", report
    for path in report["paths"]:
        assert path["status"] == "incomplete" and path["resistance_mohm"] is None and path["resistance_range_mohm"] is None
        assert path["loss_w"] is None and path["voltage_drop_mv"] is None and path["tightest_spots"] == []
    assert word in " ".join(report["incomplete_reasons"])


def test_a_stale_an_unfilled_and_an_unconfirmed_zone_give_no_figure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    STUB(monkeypatch)
    good = with_stackup(zone_board(tmp_path / "g"), stackup())
    assert only(ask(good))["resistance_mohm"] > 0

    def shrink(root) -> None:
        [z] = [c for c in root.children if c.name == "zone"]
        z.children.remove(z.find("filled_polygon"))
        z.append(parse_string(f'(filled_polygon (layer "F.Cu") {rect(97, 77, 103, 83)})'))

    STUB(monkeypatch, shrink)
    refused(ask(good), "stale")

    def fail(path: Path) -> None:
        raise w.kicad_cli.KiCadCliError("kicad-cli is missing")

    monkeypatch.setattr(w.copper_width, "_refill_board", fail)
    refused(ask(good), "not confirmed")

    def fill(root) -> None:
        [z] = [c for c in root.children if c.name == "zone"]
        z.append(parse_string(f'(filled_polygon (layer "F.Cu") {w.NECKED})'))

    STUB(monkeypatch, fill)
    empty = board(tmp_path / "e", *BIG, seg((100, 80), (120, 80)), zone(net=(1, "VCC"), outline=(96, 76, 124, 84)))
    refused(ask(empty), "not confirmed")


@pytest.mark.parametrize("extra, word", [
    (f'(arc (start 100 80) (mid 110 75) (end 120 80) (width 1) (layer "F.Cu") (net 1) {w.uid()})', "arc"),
    (smd("J3", 110, 80, shape="trapezoid"), "trapezoid"),
    (tht("J3", 110, 80).replace("(drill 0.8) ", ""), "drill"),
])
def test_unsupported_copper_gives_no_figure(tmp_path: Path, extra: str, word: str) -> None:
    refused(ask(board(tmp_path, *BIG, seg((100, 80), (120, 80)), extra)), word)


def test_a_thickness_the_board_does_not_state_is_not_assumed(tmp_path: Path) -> None:
    track = (*BIG, seg((100, 80), (120, 80), 1.0))
    refused(ask(board(tmp_path / "a", *track, stack=stackup(copper=""))), "copper thickness of F.Cu")
    refused(ask(board(tmp_path / "z", *track, stack=stackup(copper="(thickness 0)"))), "copper thickness of F.Cu")
    none = board(tmp_path / "b", *track, stack="")
    refused(ask(none), "copper_um")
    assert only(ask(none, copper_um=35))["resistance_mohm"] > 0
    refused(ask(none, copper_um={"B.Cu": 35}), "copper thickness of F.Cu")


def test_a_barrel_of_unknown_length_gives_no_figure(tmp_path: Path) -> None:
    pcb = via_board(tmp_path, 0)
    refused(ask(pcb), "no length")
    bare = with_stackup(w.board(tmp_path / "b", smd("J1", 100, 80, (2, 2)), smd("J2", 120, 80, (2, 2), layer="B.Cu"),
                                seg((100, 80), (110, 80), 2.0), seg((110, 80), (120, 80), 2.0, layer="B.Cu"), via(110, 80)), "")
    report = ask(bare, copper_um=35)
    assert report["parameters"]["barrel_length_from"] == "board thickness"
    assert only(report)["barrels_count"] == 1  # two layers: the board thickness is the length


def test_a_stackup_with_other_layers_is_an_error(tmp_path: Path) -> None:
    report = ask(board(tmp_path, *BIG, seg((100, 80), (120, 80)), stack=stackup(inner=True)))
    assert report["status"] == "error" and "stackup" in report["reason"]


def test_sublayers_of_a_dielectric_are_added() -> None:
    root = parse_string('(kicad_pcb (setup (stackup (layer "F.Cu" (type "copper") (thickness 0.035)) '
                        '(layer "d" (type "core") (thickness 1) addsublayer (thickness 0.5)) (layer "B.Cu" (type "copper") (thickness 0.035)))))')
    copper, between, where = cr._stackup(root, ["F.Cu", "B.Cu"], None)
    assert copper == {"F.Cu": 0.035, "B.Cu": 0.035} and between == [pytest.approx(1.535)] and where == "stackup"


def test_terminals_that_touch_give_no_figure(tmp_path: Path) -> None:
    refused(ask(board(tmp_path, smd("J1", 100, 80, (2, 2)), smd("J2", 101.5, 80, (2, 2)))), "touch")


def test_an_unsettled_calculation_gives_no_figure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sc, "MAX_TRIANGLES", 1)
    refused(ask(board(tmp_path, *BIG, seg((100, 80), (120, 80)))), "triangles")


def test_one_bad_path_does_not_hide_a_good_one(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BIG, seg((100, 80), (120, 80)), smd("K1", 100, 90, net=(3, "GND")), smd("K2", 110, 90, shape="trapezoid", net=(3, "GND")))
    report = cr.report_copper_resistance(pcb, [
        {"net": "VCC", "source": ["J1.1"], "sink": ["J2.1"], "current_a": 1},
        {"net": "GND", "source": ["K1.1"], "sink": ["K2.1"], "current_a": 1}])
    assert report["status"] == "incomplete" and [p["status"] for p in report["paths"]] == ["measured", "incomplete"]


GOOD = {"net": "VCC", "source": ["J1.1"], "sink": ["J2.1"], "current_a": 1}


@pytest.mark.parametrize("paths, kw", [
    ([], {}), ("x", {}), ([GOOD] * 21, {}), ([{**GOOD, "current_a": 0}], {}), ([{**GOOD, "current_a": True}], {}),
    ([{**GOOD, "current_a": float("nan")}], {}), ([{**GOOD, "extra": 1}], {}), ([{**GOOD, "source": []}], {}),
    ([{**GOOD, "sink": "J2.1"}], {}), ([{**GOOD, "sink": ["J1.1"]}], {}), ([{**GOOD, "sink": ["J9.1"]}], {}),
    ([GOOD], {"copper_temp_c": float("inf")}), ([GOOD], {"via_plating_um": 0}), ([GOOD], {"tolerance_percent": 0}),
    ([GOOD], {"copper_um": 0}), ([GOOD], {"copper_um": {}}), ([GOOD], {"copper_um": {"In7.Cu": 35}}),
])
def test_bad_arguments_are_refused(tmp_path: Path, paths, kw: dict) -> None:
    pcb = board(tmp_path, *BIG, seg((100, 80), (120, 80)))
    assert cr.report_copper_resistance(pcb, paths, **kw)["status"] == "error"


def test_an_unknown_net_is_incomplete_or_refused(tmp_path: Path) -> None:
    assert ask(board(tmp_path, *BIG), net="NOPE")["status"] in ("error", "incomplete")
    assert cr.report_copper_resistance(tmp_path / "no.kicad_pcb", [GOOD])["status"] == "error"


def test_a_real_kicad_fill_is_solved(tmp_path: Path) -> None:
    """The zone is filled by kicad-cli; with solid pads and 2 mm of zone between them the figure is near the strip's."""
    body = zone(net=(1, "VCC"), outline=(99, 79, 121, 81)).replace("(connect_pads ", "(connect_pads yes ")
    pcb = board(tmp_path, *BIG, body)
    w.copper_width._refill_board(pcb)
    before = pcb.read_bytes()
    path = only(ask(pcb))
    assert pcb.read_bytes() == before
    assert path["resistance_mohm"] == pytest.approx(9 * RHO / T * 1e3, rel=0.03)


def test_a_via_in_a_pad_joins_the_pad_and_is_not_a_second_path(tmp_path: Path) -> None:
    pcb = board(tmp_path, smd("J1", 100, 80, (2, 2)), smd("J2", 120, 80, (2, 2), layer="B.Cu"), via(100, 80),
                seg((100, 80), (120, 80), 2.0, layer="B.Cu"))
    path = only(ask(pcb))
    assert path["barrels_count"] == 1 and path["busiest_barrels"][0]["current_a"] == pytest.approx(10, rel=1e-3)
    assert set(path["loss_by_layer_w"]) == {"B.Cu"}


def test_a_via_in_both_pads_is_only_its_barrel(tmp_path: Path) -> None:
    pcb = board(tmp_path, smd("J1", 100, 80, (2, 2)), smd("J2", 100, 80, (2, 2), layer="B.Cu"), via(100, 80))
    path = only(ask(pcb))
    assert path["resistance_mohm"] == pytest.approx(RHO * 1.545 / (math.pi * 0.32 * 0.02) * 1e3, rel=1e-3)
    assert path["tightest_spots"] == [] and path["loss_by_layer_w"] == {}


@pytest.mark.parametrize("stack, word", [
    (stackup().replace('(layer "B.Cu" (type "copper") (thickness 0.035))', ""), "copper layers"),
    (stackup(copper="(thickness -1)"), "not usable"),
    (stackup(dielectric=-1), "not usable"),
    (stackup().replace('(layer "dF.Cu" (type "core")', '(layer "dF.Cu" (type "copper")'), "does not fit"),
])
def test_a_stackup_that_does_not_fit_the_board_is_an_error(tmp_path: Path, stack: str, word: str) -> None:
    report = ask(board(tmp_path, *BIG, seg((100, 80), (120, 80)), stack=stack))
    assert report["status"] == "error" and word in report["reason"], report


def test_without_scipy_nothing_is_calculated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = board(tmp_path, *BIG, seg((100, 80), (120, 80)))
    monkeypatch.setitem(sys.modules, "scipy.spatial", None)
    report = ask(pcb)
    assert report["status"] == "incomplete" and report["paths"] == [] and "scipy" in report["incomplete_reasons"][0]


def test_a_failing_calculation_gives_no_figure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = board(tmp_path, *BIG, seg((100, 80), (120, 80)))
    monkeypatch.setattr(sc, "crowding", lambda *_a, **_k: 1 / 0)  # least= since issue 704
    refused(ask(pcb), "ZeroDivisionError")


CORNER = (Polygon([(0, 0), (10, 0), (10, 1), (1, 1), (1, 10), (0, 10)]), box(9, -1, 11, 2), box(-1, 9, 2, 11))


def test_a_mesh_that_leaves_the_copper_gives_no_figure(monkeypatch: pytest.MonkeyPatch) -> None:
    import numpy as np
    import shapely

    monkeypatch.setattr(shapely, "contains_xy", lambda _p, x, _y: np.ones(len(x), dtype=bool))
    with pytest.raises(sc.Unsettled, match="cover"):
        solve(*CORNER)


def test_an_outline_that_does_not_become_triangle_sides_gives_no_figure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sc, "_MAX_CONFORM", 0)
    with pytest.raises(sc.Unsettled, match="settle"):
        solve(*CORNER)


def test_bounds_in_the_wrong_order_and_unusable_numbers_give_no_figure(monkeypatch: pytest.MonkeyPatch) -> None:
    import numpy as np
    import scipy.sparse.linalg

    real = sc._solve
    monkeypatch.setattr(sc, "_solve", lambda *a: real(*a[:-1], not a[-1]))
    with pytest.raises(sc.Unsettled, match="contradict"):
        solve(*CORNER)
    monkeypatch.undo()

    real_splu = scipy.sparse.linalg.splu

    class Broken:  # since issue 704 the factors are read too, so only its solutions are broken
        def __init__(self, *a, **k) -> None:
            self.real = real_splu(*a, **k)

        def __getattr__(self, name):
            return getattr(self.real, name)

        def solve(self, right):
            return np.full(len(right), np.nan)

    monkeypatch.setattr(scipy.sparse.linalg, "splu", Broken)
    with pytest.raises(sc.Unsettled, match="usable"):
        solve(*CORNER)


def test_a_contact_at_one_point_is_no_contact() -> None:
    with pytest.raises(sc.Unsettled, match="more than a point"):
        sc.solve([sc.Sheet(box(0, 0, 10, 1), 1.0, [sc.Contact(box(-1, 0, 0, 1), 0), sc.Contact(box(10, 1, 11, 2), 1)])], [], 2, 0, 1, 0.02)
    far = sc.Sheet(box(20, 0, 30, 1), 1.0, [sc.Contact(box(19, 0, 20, 1), 1), sc.Contact(box(30, 0, 31, 1), 2)])
    with pytest.raises(sc.Unsettled, match="does not join"):
        sc.solve([far], [], 3, 0, 1, 0.02)


@pytest.mark.filterwarnings("error::RuntimeWarning")
def test_copper_that_carries_nothing_has_no_crowding(tmp_path: Path) -> None:
    pad = Point(0, 0).buffer(0.5)
    got = sc.solve([sc.Sheet(box(-5, -5, 5, 5).difference(box(3, -1, 4, 1).union(pad)), 1.0,
                             [sc.Contact(pad, 0), sc.Contact(box(3, -1, 4, 1), 1)])], [], 2, 0, 1, 0.05)
    [mesh] = got.meshes
    mesh.flow = mesh.flow * 0
    assert {k for k, _x, _y in sc.crowding(mesh, 0.5)} == {0.0}
    # a loop on B.Cu that hangs on the source pad only, by two vias: same potential at both ends
    pcb = board(tmp_path, smd("J1", 100, 80, (2, 4)), smd("J2", 120, 80, (2, 4)), seg((100, 80), (120, 80), 1.0),
                via(100, 79), via(100, 81), seg((100, 79), (100, 81), 0.5, "B.Cu"))
    path = only(ask(pcb))
    holds(path, 18 - GROWN)
    assert all(v["current_a"] < 1e-6 for v in path["busiest_barrels"])
    assert path["tightest_spots"] and {s["layer"] for s in path["tightest_spots"]} == {"F.Cu"}


def test_thermal_vias_of_an_exposed_pad_are_barrels_not_leads(tmp_path: Path) -> None:
    """Drilled pads that share the number of a surface pad hold no lead: the current has to pass their plating."""
    hole = f'(pad "1" thru_hole circle (at 0 0) (size 0.6 0.6) (drill 0.3) (layers "*.Cu") (net 1 "VCC") {w.uid()})'
    exposed = smd("J1", 100, 80, (2, 2))[:-1] + hole + ")"
    pcb = board(tmp_path, exposed, smd("J2", 120, 80, (2, 2), layer="B.Cu"), seg((100, 80), (120, 80), 2.0, "B.Cu"))
    path = only(ask(pcb))
    assert path["barrels_count"] == 1 and path["busiest_barrels"][0]["current_a"] == pytest.approx(10, rel=1e-3)
    assert path["resistance_mohm"] > (RHO * 1.545 / (math.pi * 0.32 * 0.02) + 9 * RHO / T) * 1e3


def unflashed(ref: str, x: float, keep: str = '(zone_layer_connections "F.Cu")', shape: str = "circle") -> str:
    return tht(ref, x, 80).replace("(drill 0.8)", f"(drill 0.8) (remove_unused_layers yes) {keep}").replace("thru_hole circle", f"thru_hole {shape}")


def test_a_lead_fills_its_hole_on_a_layer_without_a_ring_too(tmp_path: Path) -> None:
    pcb = board(tmp_path, unflashed("J1", 100), unflashed("J2", 120), seg((100, 80), (120, 80), 1.0, "B.Cu"))
    path = only(ask(pcb))
    assert path["barrels_count"] == 0 and path["rings_not_drawn"] == 2


def test_a_missing_ring_makes_no_path_incomplete(tmp_path: Path) -> None:
    pcb = board(tmp_path, unflashed("J1", 100), tht("J2", 120, 80), seg((100.6, 80.6), (120, 80), 0.1, "B.Cu"))
    refused(ask(pcb), "rings")


def test_an_unsupported_shape_on_a_kept_layer_gives_no_figure(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BIG, seg((100, 80), (120, 80)), unflashed("J3", 110, shape="trapezoid"))
    refused(ask(pcb), "trapezoid")
    assert w.measure(pcb, pads=["J1.1", "J2.1"])["status"] == "incomplete"  # the same drawing code


def test_copper_that_hangs_on_the_source_only_is_no_path(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BIG, seg((100, 80), (108, 80)), via(108, 80))
    report = ask(pcb)
    assert report["status"] == "measured" and report["paths"][0]["status"] == "no_path"


def test_an_open_side_between_two_arms_of_a_contact_is_not_a_contact() -> None:
    import numpy as np

    arms = box(-1, -1, 2, 1).difference(box(0, 0, 1, 1))  # touches the unit square on three sides
    mesh = sc._Mesh(sc.Sheet(box(0, 0, 1, 1), 1.0, [sc.Contact(arms, 0)]))
    ends = mesh.pts[mesh.segs[mesh.ties == 0]]
    assert np.hypot(*(ends[:, 1] - ends[:, 0]).T).sum() == pytest.approx(3)


# --- boards with inner layers (review of 61dcb1e) --------------------------------------------------------------------

GAPS = (0.1, 1.2, 0.3)
ENDS4 = (smd("J1", 100, 80, (2, 2)), smd("J2", 120, 80, (2, 2), layer="B.Cu"), seg((100, 80), (110, 80), 2.0),
         seg((110, 80), (120, 80), 2.0, "B.Cu"))
RING = math.pi * 0.32 * 0.02


def four(tmp_path: Path, *nodes: str, stack: bool = True) -> Path:
    pcb = w.board(tmp_path, *nodes)
    root = write_layer.load(pcb)
    root.children[[c.name for c in root.children].index("layers")] = parse_string(
        '(layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))')
    write_layer.save(root, pcb)
    names = ("F.Cu", "In1.Cu", "In2.Cu", "B.Cu")
    copper = [f'(layer "{n}" (type "copper") (thickness 0.035))' for n in names]
    body = copper[0] + "".join(f'(layer "d{i}" (type "core") (thickness {g})) {copper[i + 1]}' for i, g in enumerate(GAPS))
    return with_stackup(pcb, f"(stackup {body})" if stack else "")


def test_a_through_barrel_is_as_long_as_the_whole_stack_however_the_pad_names_its_layers(tmp_path: Path) -> None:
    long = sum(GAPS) + 3 * 0.035
    want = 100 * RHO * long / (math.pi * (0.8 + 0.02) * 0.02)
    got = []
    for i, layers in enumerate(('"*.Cu"', '"F.Cu" "B.Cu"', '"F&B.Cu"')):
        path = only(ask(four(tmp_path / str(i), *ENDS4, tht("J3", 110, 80).replace('"*.Cu"', layers))))
        assert path["loss_in_barrels_w"] == pytest.approx(want, rel=2e-3), layers
        got.append(path["resistance_mohm"])
    assert max(got) == pytest.approx(min(got), rel=1e-3)


def test_an_inner_track_takes_current_from_part_of_the_barrel(tmp_path: Path) -> None:
    """Via 1 carries everything from F.Cu to In1.Cu; from there an inner track shares with the lower barrel and B.Cu."""
    pcb = four(tmp_path, *ENDS4, via(110, 80), via(118, 80), seg((110, 80), (118, 80), 2.0, "In1.Cu"))
    rows = {v["item"]: v for v in only(ask(pcb))["busiest_barrels"]}
    first, second = rows["via at (110, 80)"], rows["via at (118, 80)"]
    assert first["current_a"] == pytest.approx(10, rel=1e-3) and 1 < second["current_a"] < 9
    upper, lower = GAPS[0] + 0.035, GAPS[1] + GAPS[2] + 0.07
    rest = 10 - second["current_a"]
    assert first["loss_w"] == pytest.approx(RHO / RING * (100 * upper + rest ** 2 * lower), rel=5e-3)
    assert second["loss_w"] == pytest.approx(RHO / RING * second["current_a"] ** 2 * lower, rel=5e-3)


def test_four_layers_without_a_stackup_have_no_barrel_length(tmp_path: Path) -> None:
    report = ask(four(tmp_path, *ENDS4, via(110, 80), stack=False), copper_um=35)
    refused(report, "no length")
    assert report["parameters"]["barrel_length_from"] == "unknown"


@pytest.mark.parametrize("extra", ['(backdrill (size 0.5) (layers "B.Cu" "In2.Cu"))', '(tertiary_drill (size 0.5) (layers "F.Cu" "In1.Cu"))',
                                   "(front_post_machining counterbore (size 1) (depth 0.2))", "(back_post_machining countersink (size 1) (angle 90))"])
def test_a_hole_that_is_drilled_again_or_not_understood_gives_no_figure(tmp_path: Path, extra: str) -> None:
    word = extra[1:].split()[0]
    pcb = four(tmp_path / "v", *ENDS4, via(110, 80)[:-1] + extra + ")")
    refused(ask(pcb), word)
    assert w.measure(pcb)["status"] == "incomplete"  # the same drawing code
    refused(ask(four(tmp_path / "p", *ENDS4, tht("J3", 110, 80)[:-2] + extra + "))")), word)


@pytest.mark.parametrize("which", ["via", "pad"])
def test_a_token_this_project_does_not_know_is_not_read_past(tmp_path: Path, which: str) -> None:
    root = write_layer.load(board(tmp_path, *BIG, seg((100, 80), (120, 80)), via(110, 80)))
    node = root.find("via") if which == "via" else root.find("footprint").find("pad")
    node.append(parse_string("(some_future_drill 1)"))
    net = w.copper_width._read_nets(root, cr.raw_geometry.net_table(root), ["F.Cu", "B.Cu"], ["VCC"], {})["VCC"]
    assert len(net.reasons) == 1 and "some_future_drill" in net.reasons[0]


def test_a_kept_end_layer_with_an_unsupported_shape_gives_no_figure(tmp_path: Path) -> None:
    refused(ask(board(tmp_path, *BIG, seg((100, 80), (120, 80)), unflashed("J3", 110, "(keep_end_layers yes)", "trapezoid"))), "trapezoid")


def test_the_neck_is_found_among_hundreds_of_hole_edges() -> None:
    """A smooth 6 mm neck in a 10 mm wide sheet. On this fine a mesh the hole edges hold the few thousand triangles with the
    highest point current, so a search at those alone names a place between two holes (7.7 mm)."""
    from shapely.ops import unary_union

    side = [(x / 4, 5 - (2 if abs(x / 4 - 40) < 2 else 1 + math.cos(math.pi * (abs(x / 4 - 40) - 2) / 8)) * (abs(x / 4 - 40) < 10))
            for x in range(321)]
    sheet = Polygon([*side, *((x, -y) for x, y in reversed(side))])
    holes = unary_union([Point(x, y - 4.2).buffer(0.15, quad_segs=5) for x in [*range(3, 28), *range(53, 78)] for y in range(9)])
    [mesh] = solve(sheet.difference(holes), box(-1, -6, 1, 6), box(79, -6, 81, 6), 0.005).meshes
    k, x, _y = sc.crowding(mesh, 0.5)[0]
    assert abs(x - 40) < 4 and 1 / k == pytest.approx(5.55, abs=0.05)


def test_the_crowding_is_the_mean_over_the_disc_not_its_peak(tmp_path: Path) -> None:
    corner = Polygon([(0, 0), (10, 0), (10, 1), (1, 1), (1, 10), (0, 10)])
    got = solve(corner, box(9, -1, 11, 2), box(-1, 9, 2, 11), 0.002)
    import numpy as np

    [mesh] = got.meshes
    peak = float(np.hypot(*mesh.flow.T).max())
    assert 1.3 < sc.crowding(mesh, 0.5)[0][0] < 1.8 < peak / 1.5  # the peak grows without limit as the mesh gets finer


def test_spots_keep_their_distance_and_the_range_is_printed_to_five_digits(tmp_path: Path) -> None:
    path = only(ask(board(tmp_path, *BIG, seg((100, 80), (120, 80), 1.0))))
    spots = [(s["x_mm"], s["y_mm"]) for s in path["tightest_spots"]]
    assert len(spots) == 3 and all(math.dist(a, b) >= 1.99 for i, a in enumerate(spots) for b in spots[:i])
    low, high = path["resistance_range_mohm"]
    assert high - low <= 2.1e-4 * high


def test_a_neck_between_two_grid_rows_is_still_a_spot() -> None:
    sheet = Polygon([(0, 0), (9, 0), (9, 1.005), (11, 1.005), (11, 0), (20, 0), (20, 2), (11, 2), (11, 1.025), (9, 1.025), (9, 2), (0, 2)])
    [mesh] = solve(sheet, box(-1, -1, 1, 3), box(19, -1, 21, 3)).meshes
    k, x, _y = sc.crowding(mesh, 0.5)[0]
    assert 9 < x < 11 and 1 / k == pytest.approx(0.02, rel=0.02)  # grid rows lie at 1.000 and 1.038


# --- holes that are drilled again on other nets, and via ring tokens (delta review of adfc199) ------------------------

COUNTERBORE = "(front_post_machining counterbore (size 3) (depth 0.3))"
BACKDRILL = '(backdrill (size 3) (layers "F.Cu" "F.Cu"))'


def foreign(kind: str, y: float, extra: str) -> str:
    if kind == "npth":
        return tht("H1", 110, y, 1, 1).replace("thru_hole", "np_thru_hole").replace('(net 1 "VCC") ', "")[:-2] + extra + "))"
    if kind == "pad":
        return tht("H1", 110, y, 1.2, 1, net=(3, "GND"))[:-2] + extra + "))"
    return via(110, y, 1.2, 1, net=w.GND)[:-1] + extra + ")"


@pytest.mark.parametrize("kind", ["npth", "pad", "via"])
@pytest.mark.parametrize("extra", [COUNTERBORE, BACKDRILL])
def test_a_foreign_hole_drilled_wider_over_the_track_gives_no_figure(tmp_path: Path, kind: str, extra: str) -> None:
    track = (*BIG, seg((100, 80), (120, 80), 1.0))
    # 2 mm off the axis: only the wide part (1.5 mm radius) meets the track (0.5 mm half width), the drill does not
    near = board(tmp_path / "near", *track, foreign(kind, 81.9, extra))
    refused(ask(near), "drilled wider")
    assert w.measure(near)["status"] == "incomplete"
    holds(only(ask(board(tmp_path / "far", *track, foreign(kind, 83, extra)))), 18 - GROWN)


@pytest.mark.parametrize("extra", ["(front_post_machining counterbore (depth 0.3))", "(some_future_drill 1)",
                                   "(some_future_drill (size 0.1))"])
def test_a_foreign_hole_of_unknown_width_gives_no_figure(tmp_path: Path, extra: str) -> None:
    root = write_layer.load(board(tmp_path, *BIG, seg((100, 80), (120, 80)), via(110, 90, net=w.GND), foreign("npth", 95, "")))
    for node in (root.find("via"), [c for c in root.children if c.name == "footprint"][-1].find("pad")):
        node.append(parse_string(extra))
        net = w.copper_width._read_nets(root, cr.raw_geometry.net_table(root), ["F.Cu", "B.Cu"], ["VCC"], {})["VCC"]
        assert net.reasons and extra[1:].split()[0] in net.reasons[0]
        node.children.pop()


def test_a_wide_hole_of_another_measured_net_is_seen_too(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BIG, seg((100, 80), (120, 80), 1.0), foreign("via", 81.9, BACKDRILL))
    root = write_layer.load(pcb)
    nets = w.copper_width._read_nets(root, cr.raw_geometry.net_table(root), ["F.Cu", "B.Cu"], ["VCC", "GND"], {})
    assert "drilled wider" in nets["VCC"].reasons[0] and "backdrill" in nets["GND"].reasons[0]


@pytest.mark.parametrize("token, layer, word", [
    ("(start_end_only yes)", "In1.Cu", "start_end_only"),
    ("(remove_unused_layers yes) (keep_end_layers no)", "F.Cu", "rings"),
])
def test_a_ring_kicad_does_not_make_is_not_a_contact(tmp_path: Path, token: str, layer: str, word: str) -> None:
    """The track meets the ring (radius 0.6) and not the hole (radius 0.3); kicad-cli reports it as not connected."""
    pcb = four(tmp_path, smd("J1", 100, 80, (2, 2), layer=layer) if layer == "F.Cu" else tht("J1", 100, 80),
               smd("J2", 120, 80, (2, 2), layer="B.Cu"), seg((100, 80.5), (110, 80.5), 0.1, layer),
               via(110, 80, 1.2, 0.6)[:-1] + token + ")", seg((110, 80), (120, 80), 2.0, "B.Cu"))
    refused(ask(pcb), word)


def test_end_rings_that_are_kept_are_drawn(tmp_path: Path) -> None:
    pcb = four(tmp_path, smd("J1", 100, 80, (2, 2)), smd("J2", 120, 80, (2, 2), layer="B.Cu"), seg((100, 80.5), (110, 80.5), 0.1),
               via(110, 80, 1.2, 0.6)[:-1] + "(remove_unused_layers yes) (keep_end_layers yes))", seg((110, 80), (120, 80), 2.0, "B.Cu"))
    path = only(ask(pcb))
    assert path["barrels_count"] == 1 and path["rings_not_drawn"] == 2


def test_a_wide_unplated_hole_that_names_the_net_itself_is_not_skipped(tmp_path: Path) -> None:
    hole = foreign("npth", 81.9, COUNTERBORE).replace("(front_post", '(net 1 "VCC") (front_post')
    root = write_layer.load(board(tmp_path, *BIG, seg((100, 80), (120, 80), 1.0), hole))
    [pad] = [c for c in root.children if c.name == "footprint"][-1].find_all("pad")
    assert pad.find("net") is not None
    nets = w.copper_width._read_nets(root, cr.raw_geometry.net_table(root), ["F.Cu", "B.Cu"], ["VCC"], {})
    assert "drilled wider" in nets["VCC"].reasons[0]


# --- wide holes over the zone fill (delta review of eef45b8) ----------------------------------------------------------


@pytest.mark.parametrize("extra", ['(tertiary_drill (size 3) (layers "F.Cu" "F.Cu"))', "(front_post_machining counterbore (size 3))", BACKDRILL])
@pytest.mark.parametrize("clear, status", [(0.8, "incomplete"), (1.75, "measured")])
def test_a_wide_hole_over_the_zone_fill_gives_no_figure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: str, clear: float,
                                                       status: str) -> None:
    """KiCad's filler keeps clear of some second drillings only, so the stored fill itself decides."""
    STUB(monkeypatch)
    ring = Point(110, 80).buffer(clear, quad_segs=8).exterior.coords
    half = [(x, y) for x, y in ring if y <= 80 + 1e-9]
    across = [*sorted({(round(x, 6), round(y, 6)) for x, y in half})]
    upper = [(100, 77), (120, 77), (120, 80), *reversed(across), (100, 80)]
    lower = [(x, 160 - y) for x, y in upper]
    fills = [("F.Cu", "(pts " + " ".join(f"(xy {x} {y})" for x, y in pts) + ")") for pts in (upper, lower)]
    pcb = board(tmp_path, *BIG, zone(*fills, net=(1, "VCC"), outline=(99, 76, 121, 84)), foreign("via", 80, extra))
    for report in (ask(pcb), w.measure(pcb)):
        assert report["status"] == status, report["incomplete_reasons"]
        assert status == "measured" or "drilled wider" in " ".join(report["incomplete_reasons"])


@pytest.mark.parametrize("extra, word", [
    ("(front_post_machining counterbore (size 1.4) (depth 0.3)) (back_post_machining counterbore (size 3) (depth 0.3))", "drilled wider"),
    ("(front_post_machining counterbore (size 3) (depth 0.3)) (back_post_machining counterbore (size 1.4) (depth 0.3))", "drilled wider"),
    ("(front_post_machining counterbore (size 1.4) (depth 0.3)) (back_post_machining counterbore (depth 0.3))", "readable size"),
])
def test_the_larger_of_two_drillings_decides_and_each_needs_a_size(tmp_path: Path, extra: str, word: str) -> None:
    refused(ask(board(tmp_path, *BIG, seg((100, 80), (120, 80), 1.0), foreign("npth", 81.9, extra))), word)
