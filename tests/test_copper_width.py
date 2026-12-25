"""report_copper_width (src/boardproof/copper_width.py; GitHub issue 537).

Fixture: the ``simple_led`` board with its footprints replaced by hand-made ones, plus tracks, vias and zones added
through the write layer. Every expected width follows from the drawn geometry. A reported width may be below the true
one by the resolution (0.005 mm) and 0.2 percent, never above it.
"""

from __future__ import annotations

import math
import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import copper_width, kicad_cli, write_layer
from tests.test_zone_fill_pieces import rect, zone

FIXTURES = Path(__file__).parent / "fixtures"
_N = iter(range(1, 10_000))
VCC, GND = 1, 3


def uid() -> str:
    return f'(uuid "00000000-0000-4000-8000-{next(_N):012d}")'


def smd(ref, x, y, size=(1.0, 1.0), net=(VCC, "VCC"), layer="F.Cu", shape="rect") -> str:
    return (f'(footprint "t:p" (layer "{layer}") {uid()} (at {x} {y}) (property "Reference" "{ref}" (at 0 0) (layer "F.SilkS") {uid()}) '
            f'(pad "1" smd {shape} (at 0 0) (size {size[0]} {size[1]}) (layers "{layer}") (net {net[0]} "{net[1]}") {uid()}))')


def tht(ref, x, y, size=1.6, drill=0.8, net=(VCC, "VCC")) -> str:
    return (f'(footprint "t:h" (layer "F.Cu") {uid()} (at {x} {y}) (property "Reference" "{ref}" (at 0 0) (layer "F.SilkS") {uid()}) '
            f'(pad "1" thru_hole circle (at 0 0) (size {size} {size}) (drill {drill}) (layers "*.Cu") (net {net[0]} "{net[1]}") {uid()}))')


def seg(a, b, width=1.0, layer="F.Cu", net=VCC) -> str:
    return f'(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width {width}) (layer "{layer}") (net {net}) {uid()})'


def via(x, y, size=0.6, drill=0.3, net=VCC) -> str:
    return f'(via (at {x} {y}) (size {size}) (drill {drill}) (layers "F.Cu" "B.Cu") (net {net}) {uid()})'


def board(tmp_path: Path, *nodes: str) -> Path:
    dest = tmp_path / "board"
    dest.mkdir(parents=True)
    for suffix in (".kicad_pcb", ".kicad_pro"):
        shutil.copy(FIXTURES / f"simple_led{suffix}", dest / f"simple_led{suffix}")
    pcb = dest / "simple_led.kicad_pcb"
    root = write_layer.load(pcb)
    for child in [c for c in root.children if c.name in ("footprint", "segment", "via", "zone", "gr_rect")]:
        root.children.remove(child)
    root.append(parse_string(f'(gr_rect (start 90 70) (end 130 100) (stroke (width 0.1) (type default)) (fill no) (layer "Edge.Cuts") {uid()})'))
    for text in nodes:
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    return pcb


ENDS = (smd("J1", 100, 80), smd("J2", 120, 80))


def measure(pcb: Path, **kw) -> dict:
    return copper_width.report_copper_width(pcb, kw.pop("nets", ["VCC"]), **kw)


def only(report: dict) -> dict:
    [path] = report["paths"]
    return path


def assert_width(value: float, true: float) -> None:
    assert true - 0.005 - 0.002 * true - 1e-9 <= value <= true, value


def test_a_plain_track_reads_its_width_and_never_more(tmp_path: Path) -> None:
    path = only(measure(board(tmp_path, *ENDS, seg((100, 80), (120, 80), 1.0))))
    assert path["status"] == "measured" and path["pads"] == ["J1.1", "J2.1"]
    assert_width(path["width_mm"], 1.0)
    assert_width(path["per_layer"]["F.Cu"], 1.0)
    assert path["via_transitions"] == []


def test_of_two_parallel_paths_the_wider_one_counts_and_widths_are_not_added(tmp_path: Path) -> None:
    pcb = board(tmp_path, *ENDS,
                seg((100, 80), (100, 76), 0.5), seg((100, 76), (120, 76), 0.5), seg((120, 76), (120, 80), 0.5),
                seg((100, 80), (100, 84), 0.8), seg((100, 84), (120, 84), 0.8), seg((120, 84), (120, 80), 0.8))
    assert_width(only(measure(pcb))["width_mm"], 0.8)


def test_a_layer_change_is_listed_with_its_via_barrel_and_no_single_layer_path(tmp_path: Path) -> None:
    pcb = board(tmp_path, smd("J1", 100, 80), smd("J2", 120, 80, layer="B.Cu"),
                seg((100, 80), (110, 80), 2.0), via(110, 80), seg((110, 80), (120, 80), 1.5, layer="B.Cu"))
    path = only(measure(pcb))
    assert_width(path["width_mm"], 1.5)
    assert path["single_layer"] == {}  # neither pad is on the other's layer
    assert_width(path["per_layer"]["F.Cu"], 2.0)
    assert_width(path["per_layer"]["B.Cu"], 1.5)
    [change] = path["via_transitions"]
    assert change["at_mm"] == [110.0, 80.0] and change["barrel_circumference_mm"] == round(math.pi * 0.3, 3)
    assert path["barrels_narrower_than_width"] == 1


@pytest.mark.parametrize("start", [1, 2, 6, 7, 8, 9, 40, 1000])
def test_the_width_search_finds_the_same_limit_from_any_starting_guess(start: int) -> None:
    for limit in (0, 1, 7, 8, 33):
        assert copper_width._largest(lambda k, top=limit: 0 < k <= top, start) == limit, limit


def test_pads_with_no_copper_between_them_are_no_path(tmp_path: Path) -> None:
    report = measure(board(tmp_path, *ENDS, seg((100, 80), (105, 80))))
    path = only(report)
    assert path["status"] == "no_path" and path["width_mm"] is None and report["status"] == "measured"


def test_a_crossing_track_of_another_net_does_not_count_as_copper(tmp_path: Path) -> None:
    pcb = board(tmp_path, *ENDS, seg((100, 80), (105, 80)), seg((105, 80), (120, 80), net=GND))
    assert only(measure(pcb))["status"] == "no_path"


def test_a_thru_hole_pad_without_a_readable_drill_gives_no_number(tmp_path: Path) -> None:
    broken = tht("J3", 110, 80).replace("(drill 0.8) ", "")
    report = measure(board(tmp_path, *ENDS, seg((100, 80), (120, 80)), broken))
    assert report["status"] == "incomplete" and "drill" in " ".join(report["incomplete_reasons"])


def test_pads_select_the_pairs_and_an_unknown_one_is_an_error(tmp_path: Path) -> None:
    pcb = board(tmp_path, *ENDS, smd("J3", 110, 90), seg((100, 80), (120, 80)), seg((110, 80), (110, 90), 0.3))
    assert len(measure(pcb)["paths"]) == 3
    path = only(measure(pcb, pads=["J1.1", "J3.1"]))
    assert_width(path["width_mm"], 0.3)
    bad = measure(pcb, pads=["J1.1", "J9.1"])
    assert bad["status"] == "error" and "J9.1" in bad["reason"]
    assert measure(pcb, pads=["J1.1"])["status"] == "error"


def test_an_unknown_net_and_too_many_pairs_are_not_measured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = board(tmp_path, *ENDS, seg((100, 80), (120, 80)))
    report = measure(pcb, nets=["VCC", "NOPE"])
    assert report["status"] == "incomplete" and "NOPE" in " ".join(report["incomplete_reasons"])
    monkeypatch.setattr(copper_width, "MAX_PAIRS", 0)
    assert measure(pcb)["status"] == "error"


# --- zones: the stored fill, confirmed by a refill of a scratch copy ------------------------------------------------

# two 6 x 6 blocks joined by a 4 mm long, 0.8 mm wide bridge
NECKED = "(pts " + " ".join(f"(xy {x} {y})" for x, y in [
    (97, 77), (103, 77), (103, 79.6), (117, 79.6), (117, 77), (123, 77), (123, 83), (117, 83), (117, 80.4),
    (103, 80.4), (103, 83), (97, 83)]) + ")"


def stub_refill(monkeypatch: pytest.MonkeyPatch, change=None) -> None:
    """A refill that saves the scratch copy, after ``change`` of its parsed tree (None: the same fill again)."""

    def refill(path: Path) -> None:
        if change is not None:
            root = write_layer.load(path)
            change(root)
            write_layer.save(root, path)
        path.write_bytes(path.read_bytes() + b"\n")

    monkeypatch.setattr(copper_width, "_refill_board", refill)


def zone_board(tmp_path: Path, pts: str = NECKED, layers=("F.Cu",)) -> Path:
    body = zone(("F.Cu", pts), net=(VCC, "VCC"), layers=layers, outline=(96, 76, 124, 84))
    return board(tmp_path, *ENDS, body)


def test_a_stale_fill_gives_no_number(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def shrink(root) -> None:
        [z] = [c for c in root.children if c.name == "zone"]
        z.children.remove(z.find("filled_polygon"))
        z.append(parse_string(f'(filled_polygon (layer "F.Cu") {rect(97, 77, 103, 83)})'))

    stub_refill(monkeypatch, shrink)
    report = measure(zone_board(tmp_path))
    assert report["status"] == "incomplete" and only(report)["width_mm"] is None
    assert "stale" in " ".join(report["incomplete_reasons"])


def test_no_refill_is_run_without_a_zone_on_the_net(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(copper_width, "_refill_board", lambda path: pytest.fail("refill ran"))
    assert only(measure(board(tmp_path, *ENDS, seg((100, 80), (120, 80)))))["status"] == "measured"


@pytest.mark.parametrize("connect, low, high", [
    ("(connect_pads yes ", 1.0, 84 - 82.25 - 0.2),
])
def test_a_real_kicad_fill_is_measured(tmp_path: Path, connect: str, low: float, high: float) -> None:
    """kicad-cli fills the zone itself (fractured outline, thermal spokes at the pads)."""
    kicad_cli.ensure_kicad_cli_on_path()
    body = zone(net=(VCC, "VCC"), outline=(96, 76, 124, 84)).replace("(connect_pads ", connect)
    pcb = board(tmp_path, *ENDS, body, seg((110, 74), (110, 82), 0.5, net=GND))
    kicad_cli.refill_and_save(pcb)
    report = measure(pcb)
    assert report["status"] == "measured", report["incomplete_reasons"]
    path = only(report)
    assert low <= path["width_mm"] <= high
    spot = path["bottleneck"]
    if low >= 1:
        assert abs(spot["x_mm"] - 110) < 1.5 and spot["y_mm"] > 82
    else:
        assert min(abs(spot["x_mm"] - 100), abs(spot["x_mm"] - 120)) < 1.5 and abs(spot["y_mm"] - 80) < 1.5


def test_a_track_with_a_solder_mask_opening_is_still_copper(tmp_path: Path) -> None:
    masked = seg((100, 80), (120, 80), 1.0).replace('(layer "F.Cu")', '(layers "F.Cu" "F.Mask")')
    assert_width(only(measure(board(tmp_path, *ENDS, masked)))["width_mm"], 1.0)


def test_a_diagonal_gap_between_two_corners_is_never_overstated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The corners sit half an arc step off the axes, where an inscribed erosion arc would read 0.1 percent too wide."""
    gap, a = 10.0, math.radians(90 / 16 / 2)
    px, py = 109.0, 74.0
    qx, qy = round(px + gap * math.sin(a), 6), round(py + gap * math.cos(a), 6)
    pts = "(pts " + " ".join(f"(xy {x} {y})" for x, y in [
        (95, 65), (px - 1, 65), (px - 1, py), (px, py), (px, 65), (125, 65), (125, 95), (qx + 1, 95), (qx + 1, qy),
        (qx, qy), (qx, 95), (95, 95)]) + ")"
    stub_refill(monkeypatch)
    path = only(measure(zone_board(tmp_path, pts), resolution_mm=0.001))
    true = math.hypot(qx - px, qy - py)
    assert true - 0.001 - 0.002 * true <= path["width_mm"] <= true, path["width_mm"]
    spot = path["bottleneck"]  # a pinch between two corners: the spot is between them
    assert math.hypot(spot["x_mm"] - (px + qx) / 2, spot["y_mm"] - (py + qy) / 2) <= 0.5, spot


# --- review of add7a7a --------------------------------------------------------------------------------------------

STUB = (*ENDS, seg((100, 80), (120, 80), 2.0), via(110, 80), seg((110, 80), (110, 83), 3.0, layer="B.Cu"))


def test_two_overlapping_drills_are_one_barrel(tmp_path: Path) -> None:
    pcb = board(tmp_path, *STUB, via(110.05, 80))
    assert only(measure(pcb))["width_mm"] <= 0.85


def test_an_unsettled_via_search_gives_no_number(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(copper_width, "MAX_PATH_TRIES", 1)
    report = measure(board(tmp_path, *STUB))
    assert report["status"] == "incomplete" and only(report)["width_mm"] is None


def with_pad(ref: str, x: float, pad_body: str, y: float = 80) -> str:
    return (f'(footprint "t:p" (layer "F.Cu") {uid()} (at {x} {y}) (property "Reference" "{ref}" (at 0 0) (layer "F.SilkS") {uid()}) '
            f'(pad "1" {pad_body} (layers "F.Cu") (net {VCC} "VCC") {uid()}))')


@pytest.mark.parametrize("stack", [
    '(padstack (mode front_inner_back) (layer "Inner" (shape rect) (size 1 1)) (layer "B.Cu" (shape rect) (size 1 1)))',
    '(padstack (mode custom) (layer "B.Cu" (shape rect) (size 1 1) (offset 2 0)))',
])
def test_every_padstack_pad_is_refused(tmp_path: Path, stack: str) -> None:
    pad = tht("J3", 110, 80).replace('(layers "*.Cu")', f'(layers "*.Cu") {stack}')
    report = measure(board(tmp_path, *ENDS, seg((100, 80), (120, 80)), pad))
    assert report["status"] == "incomplete" and "padstack" in " ".join(report["incomplete_reasons"])
    assert all(p["width_mm"] is None for p in report["paths"])


def test_copper_narrower_than_the_resolution_is_not_no_path(tmp_path: Path) -> None:
    report = measure(board(tmp_path, *ENDS, seg((100, 80), (120, 80), 0.4)), resolution_mm=0.5)
    path = only(report)
    assert report["status"] == "incomplete" and path["status"] == "incomplete" and path["width_mm"] is None
    assert "narrower than resolution_mm" in " ".join(report["incomplete_reasons"])


def test_an_oval_pad_is_a_stadium_not_its_box_or_its_small_circle(tmp_path: Path) -> None:
    oval = with_pad("J1", 100, "smd oval (at 0 0) (size 4 1)")
    miss = board(tmp_path / "m", oval, smd("J2", 120, 80), seg((120, 80), (120, 80.55), 0.1),
                 seg((120, 80.55), (102, 80.55), 0.1))
    assert only(measure(miss))["status"] == "no_path"
    hit = board(tmp_path / "h", oval, smd("J2", 120, 80), seg((101.9, 80), (120, 80), 0.3))
    assert only(measure(hit))["status"] == "measured"


def test_a_pad_offset_moves_the_copper(tmp_path: Path) -> None:
    shifted = with_pad("J1", 100, "smd rect (at 0 0) (size 1 1) (drill (offset 3 0))")
    pcb = board(tmp_path, shifted, smd("J2", 120, 80), seg((103, 80), (120, 80), 0.6))
    assert_width(only(measure(pcb))["width_mm"], 0.6)


def test_a_chamfered_pad_is_refused(tmp_path: Path) -> None:
    pad = with_pad("J3", 110, "smd roundrect (at 0 0) (size 1 1) (roundrect_rratio 0.1) (chamfer_ratio 0.3) (chamfer top_left)")
    report = measure(board(tmp_path, *ENDS, seg((100, 80), (120, 80)), pad))
    assert report["status"] == "incomplete" and "chamfered" in " ".join(report["incomplete_reasons"])


@pytest.mark.parametrize("flags, status", [
    ("(remove_unused_layers yes)", "no_path"),
    ('(remove_unused_layers yes) (zone_layer_connections "F.Cu")', "measured"),
])
def test_a_via_ring_counts_only_where_the_file_keeps_it(tmp_path: Path, flags: str, status: str) -> None:
    ring = via(110, 80, size=3.0).replace("(net ", f"{flags} (net ")
    pcb = board(tmp_path, *ENDS, seg((100, 80), (108.6, 80), 0.4), ring, seg((110, 80), (120, 80), 0.4, layer="F.Cu"))
    assert only(measure(pcb))["status"] == status


@pytest.mark.parametrize("extra, word", [
    (via(110, 90).replace("(net ", '(padstack (mode front_inner_back) (layer "B.Cu" (size 1))) (net '), "via padstack"),
    (with_pad("J3", 110, "smd rect (at 0 0) (size 1 1)", 90).replace(
        "(pad ", f'(zone (net {VCC}) (net_name "VCC") (layer "F.Cu") {uid()} (hatch edge 0.5) (polygon {rect(1, 1, 2, 2)})) (pad '),
     "zone inside footprint"),
    (f'(gr_line (start 100 90) (end 110 90) (stroke (width 1) (type default)) (layer "F.Cu") (net {VCC}) {uid()})',
     "copper graphic"),
    (seg((100, 90), (110, 90), layer="F.SilkS"), "not a copper layer"),
])
def test_each_thing_that_is_not_drawn_is_named_and_gives_no_number(tmp_path: Path, extra: str, word: str) -> None:
    report = measure(board(tmp_path, *ENDS, seg((100, 80), (120, 80)), extra))
    assert report["status"] == "incomplete", report
    assert word in " ".join(report["incomplete_reasons"])
    assert all(p["width_mm"] is None for p in report["paths"])


def test_a_net_holding_none_of_the_named_pads_does_not_spoil_the_report(tmp_path: Path) -> None:
    ground = (smd("G1", 100, 90, net=(GND, "GND")), smd("G2", 120, 90, net=(GND, "GND")))
    pcb = board(tmp_path, *ENDS, *ground, seg((100, 80), (120, 80)))
    report = measure(pcb, nets=["VCC", "GND"], pads=["J1.1", "J2.1"])
    assert report["status"] == "measured" and len(report["paths"]) == 1, report
    assert measure(pcb, nets=["VCC", "NOPE"], pads=["J1.1", "J2.1"])["status"] == "incomplete"


def test_a_neck_that_cannot_be_shown_is_not_given_a_place(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from shapely.geometry import box

    monkeypatch.setattr(copper_width._Net, "anchor", lambda self, key, layer, width: (box(0, 0, 1, 1), str(key[1])))
    spot = only(measure(board(tmp_path, *ENDS, seg((100, 80), (120, 80), 1.0))))["bottleneck"]
    assert spot["x_mm"] is None and spot["y_mm"] is None and spot["layer"] == "F.Cu" and "not located" in spot["note"]


def test_a_dead_end_stub_off_the_neck_is_not_the_bottleneck(tmp_path: Path) -> None:
    pcb = board(tmp_path, smd("J1", 108, 80), smd("J2", 112, 80), seg((108, 80), (112, 80), 0.7), seg((110, 80), (110, 71), 0.7))
    spot = only(measure(pcb))["bottleneck"]
    assert 108.4 < spot["x_mm"] < 111.6 and abs(spot["y_mm"] - 80) < 0.5, spot
