"""report_copper_resistance (src/boardproof/copper_resistance.py, sheet_current.py; GitHub issue 561).

Every expected resistance is a closed formula: straight strip (length over width), L corner (0.5587 squares), two discs on
a wide sheet (acosh), a barrel (pi (d + t) t) and strips in parallel. The reported range has to hold it.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from shapely import affinity
from shapely.geometry import Polygon, box

from boardproof import copper_resistance as cr
from boardproof import sheet_current as sc
from boardproof import write_layer
from tests import test_copper_width as w
from tests.test_copper_width import seg, smd, tht, via
from tests.test_zone_fill_pieces import zone

RHO = 1.724e-5  # ohm mm
T = 0.035
BIG = (smd("J1", 100, 80, (2, 2)), smd("J2", 120, 80, (2, 2)))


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


def test_a_range_that_cannot_close_gives_no_figure(monkeypatch: pytest.MonkeyPatch) -> None:
    corner = Polygon([(0, 0), (10, 0), (10, 1), (1, 1), (1, 10), (0, 10)])
    monkeypatch.setattr(sc, "MAX_TRIANGLES", 50)
    with pytest.raises(sc.Unsettled, match="triangles"):
        solve(corner, box(9, -1, 11, 2), box(-1, 9, 2, 11), 0.001)
    monkeypatch.undo()
    monkeypatch.setattr(sc, "MAX_ROUNDS", 1)
    with pytest.raises(sc.Unsettled, match="did not close"):
        solve(corner, box(9, -1, 11, 2), box(-1, 9, 2, 11), 0.001)


# --- boards ----------------------------------------------------------------------------------------------------------


def via_board(tmp_path: Path, dielectric: float, *extra: str, at=((110, 80),)) -> Path:
    return board(tmp_path, smd("J1", 100, 80, (2, 2)), smd("J2", 120, 80, (2, 2), layer="B.Cu"), seg((100, 80), (110, 80), 2.0),
                 seg((110, 80), (120, 80), 2.0, layer="B.Cu"), *(via(x, y) for x, y in at), *extra, stack=stackup(dielectric))


def test_the_temperature_and_the_given_thickness_scale_the_figure(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BIG, seg((100, 80), (120, 80), 1.0))
    base = only(ask(pcb))["resistance_mohm"]
    assert only(ask(pcb, copper_temp_c=100))["resistance_mohm"] == pytest.approx(base * (1 + 0.00393 * 80), rel=1e-3)
    report = ask(pcb, copper_um=70)
    assert report["parameters"]["barrel_length_from"] == "stackup"
    assert only(report)["resistance_mohm"] == pytest.approx(base / 2, rel=1e-3)
    assert report["parameters"]["copper_um_from"] == "copper_um" and report["parameters"]["copper_um"]["F.Cu"] == 70
    assert only(ask(pcb, copper_um={"F.Cu": 17.5}))["resistance_mohm"] == pytest.approx(base * 2, rel=1e-3)


# --- what gives no figure --------------------------------------------------------------------------------------------


def refused(report: dict, word: str) -> None:
    assert report["status"] == "incomplete", report
    for path in report["paths"]:
        assert path["status"] == "incomplete" and path["resistance_mohm"] is None and path["resistance_range_mohm"] is None
        assert path["loss_w"] is None and path["voltage_drop_mv"] is None and path["tightest_spots"] == []
    assert word in " ".join(report["incomplete_reasons"])


def test_a_barrel_of_unknown_length_gives_no_figure(tmp_path: Path) -> None:
    pcb = via_board(tmp_path, 0)
    refused(ask(pcb), "no length")
    bare = with_stackup(w.board(tmp_path / "b", smd("J1", 100, 80, (2, 2)), smd("J2", 120, 80, (2, 2), layer="B.Cu"),
                                seg((100, 80), (110, 80), 2.0), seg((110, 80), (120, 80), 2.0, layer="B.Cu"), via(110, 80)), "")
    report = ask(bare, copper_um=35)
    assert report["parameters"]["barrel_length_from"] == "board thickness"
    assert only(report)["barrels_count"] == 1  # two layers: the board thickness is the length


def test_sublayers_of_a_dielectric_are_added() -> None:
    root = parse_string('(kicad_pcb (setup (stackup (layer "F.Cu" (type "copper") (thickness 0.035)) '
                        '(layer "d" (type "core") (thickness 1) addsublayer (thickness 0.5)) (layer "B.Cu" (type "copper") (thickness 0.035)))))')
    copper, between, where = cr._stackup(root, ["F.Cu", "B.Cu"], None)
    assert copper == {"F.Cu": 0.035, "B.Cu": 0.035} and between == [pytest.approx(1.535)] and where == "stackup"


GOOD = {"net": "VCC", "source": ["J1.1"], "sink": ["J2.1"], "current_a": 1}


@pytest.mark.parametrize("paths, kw", [
    ([{**GOOD, "current_a": float("nan")}], {}),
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


@pytest.mark.parametrize("stack, word", [
    (stackup(dielectric=-1), "not usable"),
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
    monkeypatch.setattr(sc, "crowding", lambda *_a: 1 / 0)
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

    class Broken:
        def solve(self, right):
            return np.full(len(right), np.nan)

    monkeypatch.setattr(scipy.sparse.linalg, "splu", lambda *_a, **_k: Broken())
    with pytest.raises(sc.Unsettled, match="usable"):
        solve(*CORNER)


def test_a_contact_at_one_point_is_no_contact() -> None:
    with pytest.raises(sc.Unsettled, match="more than a point"):
        sc.solve([sc.Sheet(box(0, 0, 10, 1), 1.0, [sc.Contact(box(-1, 0, 0, 1), 0), sc.Contact(box(10, 1, 11, 2), 1)])], [], 2, 0, 1, 0.02)
    far = sc.Sheet(box(20, 0, 30, 1), 1.0, [sc.Contact(box(19, 0, 20, 1), 1), sc.Contact(box(30, 0, 31, 1), 2)])
    with pytest.raises(sc.Unsettled, match="does not join"):
        sc.solve([far], [], 3, 0, 1, 0.02)


def unflashed(ref: str, x: float, keep: str = '(zone_layer_connections "F.Cu")', shape: str = "circle") -> str:
    return tht(ref, x, 80).replace("(drill 0.8)", f"(drill 0.8) (remove_unused_layers yes) {keep}").replace("thru_hole circle", f"thru_hole {shape}")


def test_a_missing_ring_makes_no_path_incomplete(tmp_path: Path) -> None:
    pcb = board(tmp_path, unflashed("J1", 100), tht("J2", 120, 80), seg((100.6, 80.6), (120, 80), 0.1, "B.Cu"))
    refused(ask(pcb), "rings")


def test_an_open_side_between_two_arms_of_a_contact_is_not_a_contact() -> None:
    import numpy as np

    arms = box(-1, -1, 2, 1).difference(box(0, 0, 1, 1))  # touches the unit square on three sides
    mesh = sc._Mesh(sc.Sheet(box(0, 0, 1, 1), 1.0, [sc.Contact(arms, 0)]))
    ends = mesh.pts[mesh.segs[mesh.ties == 0]]
    assert np.hypot(*(ends[:, 1] - ends[:, 0]).T).sum() == pytest.approx(3)


# --- boards with inner layers (review of 61dcb1e) --------------------------------------------------------------------

def test_a_kept_end_layer_with_an_unsupported_shape_gives_no_figure(tmp_path: Path) -> None:
    refused(ask(board(tmp_path, *BIG, seg((100, 80), (120, 80)), unflashed("J3", 110, "(keep_end_layers yes)", "trapezoid"))), "trapezoid")


def test_the_crowding_is_the_mean_over_the_disc_not_its_peak(tmp_path: Path) -> None:
    corner = Polygon([(0, 0), (10, 0), (10, 1), (1, 1), (1, 10), (0, 10)])
    got = solve(corner, box(9, -1, 11, 2), box(-1, 9, 2, 11), 0.002)
    import numpy as np

    [mesh] = got.meshes
    peak = float(np.hypot(*mesh.flow.T).max())
    assert 1.3 < sc.crowding(mesh, 0.5)[0][0] < 1.8 < peak / 1.5  # the peak grows without limit as the mesh gets finer


def test_a_neck_between_two_grid_rows_is_still_a_spot() -> None:
    sheet = Polygon([(0, 0), (9, 0), (9, 1.005), (11, 1.005), (11, 0), (20, 0), (20, 2), (11, 2), (11, 1.025), (9, 1.025), (9, 2), (0, 2)])
    [mesh] = solve(sheet, box(-1, -1, 1, 3), box(19, -1, 21, 3)).meshes
    k, x, _y = sc.crowding(mesh, 0.5)[0]
    assert 9 < x < 11 and 1 / k == pytest.approx(0.02, rel=0.02)  # grid rows lie at 1.000 and 1.038


# --- holes that are drilled again on other nets, and via ring tokens (delta review of adfc199) ------------------------

BACKDRILL = '(backdrill (size 3) (layers "F.Cu" "F.Cu"))'


def foreign(kind: str, y: float, extra: str) -> str:
    if kind == "npth":
        return tht("H1", 110, y, 1, 1).replace("thru_hole", "np_thru_hole").replace('(net 1 "VCC") ', "")[:-2] + extra + "))"
    if kind == "pad":
        return tht("H1", 110, y, 1.2, 1, net=(3, "GND"))[:-2] + extra + "))"
    return via(110, y, 1.2, 1, net=w.GND)[:-1] + extra + ")"


@pytest.mark.parametrize("extra", ["(some_future_drill (size 0.1))"])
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
