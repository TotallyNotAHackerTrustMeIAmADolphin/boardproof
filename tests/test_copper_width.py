"""report_copper_width (src/boardproof/copper_width.py; GitHub issue 537).

Fixture: the ``simple_led`` board with its footprints replaced by hand-made ones, plus tracks, vias and zones added
through the write layer. Every expected width follows from the drawn geometry. A reported width may be below the true
one by the resolution (0.005 mm) and 0.2 percent, never above it.
"""

from __future__ import annotations

import math
import random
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


def test_the_neck_is_the_width_and_the_bottleneck_is_located_in_it(tmp_path: Path) -> None:
    pcb = board(tmp_path, *ENDS, seg((100, 80), (108, 80), 2.0), seg((108, 80), (112, 80), 0.4), seg((112, 80), (120, 80), 2.0))
    path = only(measure(pcb))
    assert_width(path["width_mm"], 0.4)
    spot = path["bottleneck"]
    assert 108 < spot["x_mm"] < 112 and abs(spot["y_mm"] - 80) < 0.2 and spot["layer"] == "F.Cu"
    assert "track" in spot["on"]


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


def test_a_hole_in_a_neck_takes_its_width_from_the_neck(tmp_path: Path) -> None:
    pcb = board(tmp_path, *ENDS, seg((100, 80), (120, 80), 1.0), via(110, 80))
    path = only(measure(pcb))
    assert_width(path["width_mm"], (1.0 - 0.3) / 2)
    assert abs(path["bottleneck"]["x_mm"] - 110) < 0.5


def test_through_hole_end_pads_do_not_limit_the_track(tmp_path: Path) -> None:
    pcb = board(tmp_path, tht("J1", 100, 80), tht("J2", 120, 80), seg((100, 80), (120, 80), 2.5, layer="B.Cu"))
    path = only(measure(pcb))
    assert_width(path["width_mm"], 2.5)
    assert_width(path["single_layer"]["B.Cu"], 2.5)
    assert path["single_layer"]["F.Cu"] is None


def test_a_drill_offset_is_read_beside_the_drill_size(tmp_path: Path) -> None:
    shifted = tht("J1", 100, 80).replace("(drill 0.8)", "(drill 0.8 (offset 0.2 0))")
    path = only(measure(board(tmp_path, shifted, tht("J2", 120, 80), seg((100, 80), (120, 80), 2.5))))
    assert_width(path["width_mm"], 2.5)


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


@pytest.mark.parametrize("extra, word", [
    (f'(arc (start 100 80) (mid 110 75) (end 120 80) (width 1) (layer "F.Cu") (net {VCC}) {uid()})', "arc"),
    (smd("J3", 110, 80, shape="trapezoid"), "trapezoid"),
])
def test_unsupported_copper_on_the_net_gives_no_number(tmp_path: Path, extra: str, word: str) -> None:
    report = measure(board(tmp_path, *ENDS, seg((100, 80), (120, 80)), extra))
    assert report["status"] == "incomplete"
    assert all(p["status"] == "incomplete" and p["width_mm"] is None and not p["per_layer"] and not p["single_layer"] for p in report["paths"])
    assert word in " ".join(report["incomplete_reasons"])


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


@pytest.mark.parametrize("kw", [{"nets": []}, {"nets": "VCC"}, {"resolution_mm": 0}, {"resolution_mm": float("nan")},
                                {"resolution_mm": True}, {"pads": "J1.1"}])
def test_bad_arguments_are_refused(tmp_path: Path, kw: dict) -> None:
    assert measure(board(tmp_path, *ENDS), **kw)["status"] == "error"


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


def test_the_stored_fill_is_measured_when_a_refill_confirms_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub_refill(monkeypatch)
    pcb = zone_board(tmp_path)
    before = pcb.read_bytes()
    path = only(measure(pcb))
    assert_width(path["width_mm"], 0.8)
    assert 103 <= path["bottleneck"]["x_mm"] <= 117 and any("zone" in on for on in path["bottleneck"]["on"])
    assert pcb.read_bytes() == before


def test_a_stale_fill_gives_no_number(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def shrink(root) -> None:
        [z] = [c for c in root.children if c.name == "zone"]
        z.children.remove(z.find("filled_polygon"))
        z.append(parse_string(f'(filled_polygon (layer "F.Cu") {rect(97, 77, 103, 83)})'))

    stub_refill(monkeypatch, shrink)
    report = measure(zone_board(tmp_path))
    assert report["status"] == "incomplete" and only(report)["width_mm"] is None
    assert "stale" in " ".join(report["incomplete_reasons"])


def test_an_unfilled_zone_and_a_failing_refill_give_no_number(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    unfilled = board(tmp_path / "u", *ENDS, seg((100, 80), (120, 80)),
                     zone(net=(VCC, "VCC"), outline=(96, 76, 124, 84)))

    def fill(root) -> None:
        [z] = [c for c in root.children if c.name == "zone"]
        z.append(parse_string(f'(filled_polygon (layer "F.Cu") {NECKED})'))

    stub_refill(monkeypatch, fill)
    assert only(measure(unfilled))["width_mm"] is None

    def fail(path: Path) -> None:
        raise kicad_cli.KiCadCliError("kicad-cli is missing")

    monkeypatch.setattr(copper_width, "_refill_board", fail)
    report = measure(zone_board(tmp_path / "f"))
    assert report["status"] == "incomplete" and only(report)["width_mm"] is None


def test_no_refill_is_run_without_a_zone_on_the_net(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(copper_width, "_refill_board", lambda path: pytest.fail("refill ran"))
    assert only(measure(board(tmp_path, *ENDS, seg((100, 80), (120, 80)))))["status"] == "measured"


def test_a_zone_that_stored_more_than_the_refill_within_tolerance_reads_the_smaller_copper(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The comparison tolerates a little area; the width is taken over stored AND refilled copper."""
    def nick(root) -> None:
        [z] = [c for c in root.children if c.name == "zone"]
        z.children.remove(z.find("filled_polygon"))
        z.append(parse_string('(filled_polygon (layer "F.Cu") ' + NECKED.replace(
            "(xy 103 79.6)", "(xy 103 79.6) (xy 109.9 79.6) (xy 110 80.1) (xy 110.1 79.6)") + ")"))

    stub_refill(monkeypatch, nick)
    report = measure(zone_board(tmp_path))
    assert report["status"] == "measured", report["incomplete_reasons"]
    assert_width(only(report)["width_mm"], 80.4 - 80.1)


@pytest.mark.parametrize("connect, low, high", [
    ("(connect_pads ", 0.49, 0.5),  # thermal reliefs: the 0.5 mm spokes into the pads are the narrowest copper
    # solid pads: the GND track cuts the pour from above down to y 82.25 (end cap); 84 - 82.25 minus 0.2 clearance is left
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


def test_a_path_cannot_go_down_and_up_the_same_via_around_its_own_drill(tmp_path: Path) -> None:
    path = only(measure(board(tmp_path, *STUB)))
    assert_width(path["width_mm"], (2.0 - 0.3) / 2)
    assert path["via_transitions"] == []


def test_a_back_zone_under_one_via_is_no_way_around_the_drill_either(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub_refill(monkeypatch)
    ground = zone(("B.Cu", rect(105, 75, 115, 85)), net=(VCC, "VCC"), layers=("B.Cu",), outline=(105, 75, 115, 85))
    path = only(measure(board(tmp_path, *ENDS, seg((100, 80), (120, 80), 2.0), via(110, 80), ground)))
    assert_width(path["width_mm"], (2.0 - 0.3) / 2)


def test_two_overlapping_drills_are_one_barrel(tmp_path: Path) -> None:
    pcb = board(tmp_path, *STUB, via(110.05, 80))
    assert only(measure(pcb))["width_mm"] <= 0.85


def test_two_vias_and_a_back_track_are_a_real_way_and_give_both_layers(tmp_path: Path) -> None:
    pcb = board(tmp_path, *ENDS, seg((100, 80), (108, 80), 2.0), via(108, 80), seg((108, 80), (112, 80), 1.2, layer="B.Cu"),
                via(112, 80), seg((112, 80), (120, 80), 1.6))
    path = only(measure(pcb))
    assert_width(path["width_mm"], 1.2)
    assert [c["at_mm"][0] for c in path["via_transitions"]] == [108.0, 112.0]
    assert_width(path["per_layer"]["F.Cu"], 1.6)
    assert_width(path["per_layer"]["B.Cu"], 1.2)
    assert path["single_layer"] == {"F.Cu": None}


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
    ("(remove_unused_layers no)", "measured"),
    ("(remove_unused_layers yes)", "no_path"),
    ('(remove_unused_layers yes) (zone_layer_connections "F.Cu")', "measured"),
    ("(remove_unused_layers yes) (keep_end_layers yes)", "measured"),
])
def test_a_via_ring_counts_only_where_the_file_keeps_it(tmp_path: Path, flags: str, status: str) -> None:
    ring = via(110, 80, size=3.0).replace("(net ", f"{flags} (net ")
    pcb = board(tmp_path, *ENDS, seg((100, 80), (108.6, 80), 0.4), ring, seg((110, 80), (120, 80), 0.4, layer="F.Cu"))
    assert only(measure(pcb))["status"] == status


@pytest.mark.parametrize("extra, word", [
    (via(110, 90).replace("(net ", '(padstack (mode front_inner_back) (layer "B.Cu" (size 1))) (net '), "via padstack"),
    (via(110, 90).replace("(drill 0.3) ", ""), "via could not be read"),
    (with_pad("J3", 110, "smd rect (at 0 0) (size 1 1)", 90).replace(
        "(pad ", f'(zone (net {VCC}) (net_name "VCC") (layer "F.Cu") {uid()} (hatch edge 0.5) (polygon {rect(1, 1, 2, 2)})) (pad '),
     "zone inside footprint"),
    (smd("J1", 110, 90), "footprints are called J1"),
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


def four_layer_board(tmp_path: Path, *spans: tuple[str, str]) -> Path:
    vias = [via(110, 80).replace('(layers "F.Cu" "B.Cu")', f'(layers "{a}" "{b}")').replace("(via ", "(via blind ") for a, b in spans]
    pcb = board(tmp_path, smd("J1", 100, 80), smd("J2", 120, 80, layer="B.Cu"), seg((100, 80), (110, 80)),
                *vias, seg((110, 80), (120, 80), layer="B.Cu"))
    root = write_layer.load(pcb)
    table = root.find("layers")
    for at, row in enumerate(('(4 "In1.Cu" signal)', '(6 "In2.Cu" signal)'), start=1):
        table.children.insert(at, parse_string(row))
    write_layer.save(root, pcb)
    return pcb


def test_drills_on_top_of_each_other_that_share_no_layer_are_not_joined(tmp_path: Path) -> None:
    apart = four_layer_board(tmp_path / "a", ("F.Cu", "In1.Cu"), ("In2.Cu", "B.Cu"))
    assert only(measure(apart))["status"] == "no_path"
    stacked = four_layer_board(tmp_path / "s", ("F.Cu", "In1.Cu"), ("In1.Cu", "B.Cu"))
    assert_width(only(measure(stacked))["width_mm"], 1.0)


def test_the_bottleneck_is_on_the_layer_that_is_narrowest(tmp_path: Path) -> None:
    pcb = board(tmp_path, *ENDS, seg((100, 80), (105, 80), 2.0), via(105, 80, 1.2, 0.6),
                seg((105, 80), (115, 80), 0.7, layer="B.Cu"), via(115, 80, 1.2, 0.6), seg((115, 80), (120, 80), 1.5))
    path = only(measure(pcb))
    assert_width(path["width_mm"], 0.7)
    spot = path["bottleneck"]
    assert spot["layer"] == "B.Cu" and 105 < spot["x_mm"] < 115, spot


def test_a_layer_used_twice_reports_its_narrower_stretch(tmp_path: Path) -> None:
    pcb = board(tmp_path, *ENDS, seg((100, 80), (108, 80), 1.0), via(108, 80), seg((108, 80), (112, 80), 2.0, layer="B.Cu"),
                via(112, 80), seg((112, 80), (120, 80), 1.6))
    path = only(measure(pcb))
    assert_width(path["per_layer"]["F.Cu"], 1.0)
    assert_width(path["per_layer"]["B.Cu"], 2.0)


def neck_board(tmp_path: Path, first: float, back: float, last: float, mirrored: bool = False) -> Path:
    x = (lambda v: 220 - v) if mirrored else (lambda v: v)
    return board(tmp_path, *ENDS, seg((x(100), 80), (x(105), 80), first), via(x(105), 80, 1.2, 0.6),
                 seg((x(105), 80), (x(115), 80), back, layer="B.Cu"), via(x(115), 80, 1.2, 0.6), seg((x(115), 80), (x(120), 80), last))


@pytest.mark.parametrize("first, back, last, mirrored, low, high, layer", [
    (0.7, 2.0, 2.0, False, 100, 105, "F.Cu"),
    (0.7, 2.0, 2.0, True, 115, 120, "F.Cu"),
    (0.7, 0.7, 2.0, False, 100, 115, None),
    (2.0, 0.7, 1.5, False, 105, 115, "B.Cu"),
])
def test_the_bottleneck_is_on_the_stretch_that_is_narrowest(tmp_path: Path, first, back, last, mirrored, low, high, layer) -> None:
    path = only(measure(neck_board(tmp_path, first, back, last, mirrored)))
    assert_width(path["width_mm"], 0.7)
    spot = path["bottleneck"]
    assert low + 0.5 < spot["x_mm"] < high - 0.5 and abs(spot["y_mm"] - 80) < 0.5, spot
    assert layer is None or spot["layer"] == layer
    assert "track" in spot["on"]


def test_three_drills_bridged_by_the_last_one_are_one_barrel(tmp_path: Path) -> None:
    pcb = board(tmp_path, *ENDS, seg((100, 80), (120, 80), 2.0), via(110, 80), via(110.5, 80), via(110.25, 80),
                seg((110, 80), (110, 83), 3.0, layer="B.Cu"))
    assert only(measure(pcb))["width_mm"] <= 0.85


def test_a_neck_that_cannot_be_shown_is_not_given_a_place(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from shapely.geometry import box

    monkeypatch.setattr(copper_width._Net, "anchor", lambda self, key, layer, width: (box(0, 0, 1, 1), str(key[1])))
    spot = only(measure(board(tmp_path, *ENDS, seg((100, 80), (120, 80), 1.0))))["bottleneck"]
    assert spot["x_mm"] is None and spot["y_mm"] is None and spot["layer"] == "F.Cu" and "not located" in spot["note"]


def test_a_dead_end_stub_off_the_neck_is_not_the_bottleneck(tmp_path: Path) -> None:
    pcb = board(tmp_path, smd("J1", 108, 80), smd("J2", 112, 80), seg((108, 80), (112, 80), 0.7), seg((110, 80), (110, 71), 0.7))
    spot = only(measure(pcb))["bottleneck"]
    assert 108.4 < spot["x_mm"] < 111.6 and abs(spot["y_mm"] - 80) < 0.5, spot


# --- the bottleneck spot on random boards ----------------------------------------------------------------------------


def _from_segment(p, a, b) -> float:
    ax, ay, bx, by = *a, *b
    t = max(0.0, min(1.0, ((p[0] - ax) * (bx - ax) + (p[1] - ay) * (by - ay)) / ((bx - ax) ** 2 + (by - ay) ** 2)))
    return math.hypot(p[0] - ax - t * (bx - ax), p[1] - ay - t * (by - ay))


def random_case(tmp_path: Path, kind: str, seed: int, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, tuple, tuple, float]:
    """A board with one narrowest stretch: (board, its two ends, its width)."""
    rnd = random.Random(f"{kind}-{seed}")
    narrow = round(rnd.uniform(0.2, 0.8), 3)
    angle, length = math.radians(rnd.uniform(-60, 60)), rnd.uniform(4, 9)
    a = (105.0, 85.0)
    b = (round(a[0] + length * math.cos(angle), 4), round(a[1] + length * math.sin(angle), 4))
    end = (b[0] + 5, b[1])
    wide = round(rnd.uniform(1.5, 2.5), 3)
    if kind == "chain":
        return board(tmp_path, smd("J1", 100, 85), smd("J2", *end), seg((100, 85), a, wide), seg(a, b, narrow), seg(b, end, wide)), a, b, narrow
    if kind == "pads":
        def turned(ref: str, at: tuple) -> str:
            plain = smd(ref, *at, size=(3.0, 1.6))
            return plain.replace("(at 0 0) (size", f"(at 0 0 {rnd.uniform(0, 180):.2f}) (size")
        return board(tmp_path, turned("J1", (100, 85)), turned("J2", end), seg((100, 85), a, wide), seg(a, b, narrow), seg(b, end, wide)), a, b, narrow
    if kind == "vias":
        pcb = board(tmp_path, smd("J1", 100, 85), smd("J2", *end), seg((100, 85), a, wide), via(*a, 1.4, 0.4),
                    seg(a, b, narrow, layer="B.Cu"), via(*b, 1.4, 0.4), seg(b, end, wide))
        return pcb, a, b, narrow
    ux, uy = math.cos(angle), math.sin(angle)

    def at(along: float, across: float) -> str:
        return f"(xy {a[0] + along * ux - across * uy:.6f} {a[1] + along * uy + across * ux:.6f})"

    half = narrow / 2
    corners = [(-6, -3), (0, -3), (0, -half), (length, -half), (length, -3), (length + 6, -3), (length + 6, 3),
               (length, 3), (length, half), (0, half), (0, 3), (-6, 3)]
    ends = [(round(a[0] + s * ux, 4), round(a[1] + s * uy, 4)) for s in (-3.0, length + 3)]
    stub_refill(monkeypatch)
    body = zone(("F.Cu", "(pts " + " ".join(at(*c) for c in corners) + ")"), net=(VCC, "VCC"), outline=(91, 71, 129, 99))
    return board(tmp_path, smd("J1", *ends[0]), smd("J2", *ends[1]), body), a, b, narrow


@pytest.mark.parametrize("kind", ["chain", "pads", "vias", "zone"])
@pytest.mark.parametrize("seed", range(6))
def test_the_spot_lies_in_the_narrowest_stretch_of_a_random_board(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, seed: int) -> None:
    pcb, a, b, narrow = random_case(tmp_path, kind, seed, monkeypatch)
    path = only(measure(pcb))
    assert_width(path["width_mm"], narrow)
    spot = path["bottleneck"]
    assert spot["x_mm"] is not None, spot
    assert _from_segment((spot["x_mm"], spot["y_mm"]), a, b) <= narrow / 2 + 0.01, (spot, a, b)


def test_an_angled_neck_has_a_spot(tmp_path: Path) -> None:
    """The review's case: a thin diagonal corridor in which an earlier cut test found no place."""
    pcb = board(tmp_path, *ENDS, seg((100, 80), (105, 80), 2.0), seg((105, 80), (113, 75.38), 0.3), seg((113, 75.38), (120, 80), 2.0))
    spot = only(measure(pcb))["bottleneck"]
    assert spot["x_mm"] is not None, spot
    assert _from_segment((spot["x_mm"], spot["y_mm"]), (105, 80), (113, 75.38)) <= 0.16, spot
