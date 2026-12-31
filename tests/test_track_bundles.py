"""report_track_bundles (src/boardproof/track_bundles.py; GitHub issue 313, report part).

Fixture: the ``simple_led`` board (nets VCC 1, LED_ANODE 2, GND 3; copper F.Cu and B.Cu) plus hand-written
``(segment ...)`` and ``(arc ...)`` nodes added through the write layer, as in tests/test_critical_nets.py.
"""

from __future__ import annotations

import json
import math
import random
import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import track_bundles, write_layer
from tests.test_critical_nets import arc, board, seg

# Three horizontal tracks of three nets, 0.5 mm apart, overlapping from x 142 to 150.
BUNDLE = (seg(140, 80, 150, 80, net=1), seg(142, 80.5, 152, 80.5, net=2), seg(141, 81, 150, 81, net=3))


def rep(pcb: Path, **kw) -> dict:
    return track_bundles.report_track_bundles(pcb, **kw)


def test_three_parallel_nets_form_one_bundle_with_pitch_and_overlap(tmp_path: Path) -> None:
    r = rep(board(tmp_path, *BUNDLE))
    assert r["status"] == "findings"
    [b] = r["bundles"]
    assert (b["layer"], b["direction_deg"], b["nets"]) == ("F.Cu", 0.0, ["GND", "LED_ANODE", "VCC"])
    # the outer pair (1.0 mm, within max_pitch) is not a neighbour pair: the middle track lies between them
    assert (b["pitch_median_mm"], b["pitch_min_mm"], b["pitch_max_mm"]) == (0.5, 0.5, 0.5)
    assert b["overlap_mm"] == 9.0  # 141..150 (outer pair) is inside the union of the pair overlaps
    assert b["outliers"] == [] and r["summary"]["coverage_complete"] is True
    assert r["lines"] == sorted(r["lines"]) and len(r["lines"]) == 1 and "uuid" not in r["lines"][0]


def test_pitch_figures_differ_when_spacings_differ(tmp_path: Path) -> None:
    r = rep(board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.4, 150, 80.4, net=2), seg(140, 81.2, 150, 81.2, net=3)))
    [b] = r["bundles"]
    assert (b["pitch_min_mm"], b["pitch_max_mm"]) == (0.4, 0.8) and abs(b["pitch_median_mm"] - 0.6) < 1e-9


def test_a_spacing_equal_to_max_pitch_joins_and_above_does_not(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 81, 150, 81, net=2))
    assert rep(pcb, max_pitch_mm=1.0)["status"] == "findings"
    assert rep(pcb, max_pitch_mm=0.999)["status"] == "none_found"


def test_tracks_that_do_not_overlap_along_the_direction_are_no_bundle(tmp_path: Path) -> None:
    assert rep(board(tmp_path, seg(140, 80, 145, 80, net=1), seg(145.5, 80.5, 150, 80.5, net=2)))["status"] == "none_found"


def test_one_net_alone_is_no_bundle(tmp_path: Path) -> None:
    assert rep(board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.5, 150, 80.5, net=1)))["status"] == "none_found"


def test_tracks_on_different_layers_are_no_bundle(tmp_path: Path) -> None:
    assert rep(board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.5, 150, 80.5, layer="B.Cu", net=2)))["status"] == "none_found"


def test_tracks_that_are_not_parallel_are_no_bundle(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.3, 150, 80.6, net=2))  # about 1.7 degrees
    assert rep(pcb)["status"] == "none_found"
    assert rep(pcb, parallel_tol_deg=2.0)["status"] == "findings"


def test_directions_near_0_and_180_degrees_are_parallel(tmp_path: Path) -> None:
    r = rep(board(tmp_path, seg(140, 80, 150, 80, net=1), seg(150, 80.55, 140, 80.5, net=2)))  # 179.7 degrees
    [b] = r["bundles"]
    assert b["nets"] == ["LED_ANODE", "VCC"]


def test_vertical_and_diagonal_bundles_name_their_direction(tmp_path: Path) -> None:
    r = rep(board(tmp_path, seg(140, 80, 140, 90, net=1), seg(140.5, 80, 140.5, 90, net=2),
                  seg(160, 80, 165, 85, net=1), seg(160.5, 80, 165.5, 85, net=2)))
    assert sorted(b["direction_deg"] for b in r["bundles"]) == [45.0, 90.0]
    diag = next(b for b in r["bundles"] if b["direction_deg"] == 45.0)
    assert abs(diag["pitch_median_mm"] - 0.5 / 2 ** 0.5) < 1e-4


def test_an_outlier_runs_the_same_way_beyond_the_pitch(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.5, 150, 80.5, net=2), seg(140, 82.5, 150, 82.5, net=3))
    [b] = rep(pcb)["bundles"]
    assert b["nets"] == ["LED_ANODE", "VCC"]
    assert b["outliers"] == [{"net": "GND", "distance_mm": 2.0, "overlap_mm": 10.0}]
    assert any("\toutlier\tGND\t" in line for line in rep(pcb)["lines"])
    assert rep(pcb, outlier_max_mm=1.999)["bundles"][0]["outliers"] == []


def test_a_parallel_track_that_does_not_overlap_the_bundle_is_no_outlier(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.5, 150, 80.5, net=2), seg(151, 82, 160, 82, net=3))
    assert rep(pcb)["bundles"][0]["outliers"] == []


def test_a_crossing_track_is_no_outlier(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.5, 150, 80.5, net=2), seg(145, 82, 146, 84, net=3))
    assert rep(pcb)["bundles"][0]["outliers"] == []


def test_an_arc_without_a_finding_is_incomplete_and_with_one_coverage_is_incomplete(tmp_path: Path) -> None:
    alone = rep(board(tmp_path / "a", arc((140, 80), (141, 81), (142, 80))))
    assert alone["status"] == "incomplete" and alone["summary"]["arcs_not_checked"] == 1
    both = rep(board(tmp_path / "b", *BUNDLE, arc((140, 90), (141, 91), (142, 90))))
    assert both["status"] == "findings" and both["summary"]["coverage_complete"] is False and both["incomplete_reasons"]


def test_unreadable_items_make_the_result_incomplete(tmp_path: Path) -> None:
    for bad in ('(segment (start 140 80) (width 0.25) (layer "F.Cu") (net 1) (uuid "00000000-0000-4000-8000-999999999991"))',
                '(segment (start 140 80) (end 150 80) (width 0.25) (net 1) (uuid "00000000-0000-4000-8000-999999999992"))',
                '(segment (start 140 80) (end 150 80) (width 0.25) (layer "F.Cu") (uuid "00000000-0000-4000-8000-999999999993"))',
                '(segment (start 140 80) (end 150 80) (width 0.25) (layer "In7.Cu") (net 1) (uuid "00000000-0000-4000-8000-999999999994"))'):
        pcb = board(tmp_path / str(abs(hash(bad))), seg(140, 90, 150, 90, net=1))
        root = write_layer.load(pcb)
        root.append(parse_string(bad))
        write_layer.save(root, pcb)
        r = rep(pcb)
        assert r["status"] == "incomplete" and len(r["unreadable"]) == 1, bad


def test_no_segment_is_nothing_checked(tmp_path: Path) -> None:
    assert rep(board(tmp_path))["status"] == "nothing_checked"


def test_a_zero_length_segment_is_skipped_not_bundled(tmp_path: Path) -> None:
    r = rep(board(tmp_path, seg(140, 80, 140, 80, net=1), seg(140, 80.5, 150, 80.5, net=2)))
    assert r["status"] == "none_found" and r["summary"]["zero_length_skipped"] == 1


def test_lines_do_not_depend_on_file_order_or_segment_direction(tmp_path: Path) -> None:
    first = rep(board(tmp_path / "x", *BUNDLE))
    swapped = rep(board(tmp_path / "y", *reversed(BUNDLE)))
    flipped = rep(board(tmp_path / "z", seg(150, 80, 140, 80, net=1), seg(152, 80.5, 142, 80.5, net=2), seg(150, 81, 141, 81, net=3)))
    assert first["lines"] == swapped["lines"] == flipped["lines"]


def test_bad_parameters_are_refused(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BUNDLE)
    for kw in ({"max_pitch_mm": 0}, {"max_pitch_mm": float("nan")}, {"max_pitch_mm": True}, {"max_pitch_mm": 21},
               {"parallel_tol_deg": 0}, {"parallel_tol_deg": 11}, {"outlier_max_mm": 0.5}, {"outlier_max_mm": 21},
               {"pitch_spread_tol_mm": 0}, {"pitch_spread_tol_mm": 6}):
        assert rep(pcb, **kw)["status"] == "error", kw
    assert rep(tmp_path / "missing.kicad_pcb")["status"] == "error"


def test_the_board_is_not_changed(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BUNDLE)
    before = pcb.read_bytes()
    rep(pcb)
    assert pcb.read_bytes() == before


def test_kicad_demo_pic_programmer_bundles_checked_against_the_raw_tokens(kicad_demos_dir: Path) -> None:
    """Read from the install, never written. Every bundle member pair is re-measured from raw segment tokens."""
    pcb = kicad_demos_dir / "pic_programmer" / "pic_programmer.kicad_pcb"
    assert rep(pcb)["status"] == "none_found"  # a through-hole board: no two nets within the default 1.0 mm pitch
    r = rep(pcb, max_pitch_mm=2.0, outlier_max_mm=5.0)
    assert r["status"] == "findings" and r["summary"]["coverage_complete"] is True
    assert (r["summary"]["segments_checked"], r["summary"]["bundles"]) == (370, 20)
    assert r["lines"] == rep(pcb, max_pitch_mm=2.0, outlier_max_mm=5.0)["lines"] == sorted(r["lines"])
    root = write_layer.load(pcb)
    raw = {}
    for c in root.children:
        if not c.is_atom and c.name == "segment":
            a = tuple(float(v) for v in c.find("start").values[:2])
            b = tuple(float(v) for v in c.find("end").values[:2])
            raw[tuple(sorted((a, b)))] = str(c.find("layer").values[0])
    for b in r["bundles"]:
        assert len(b["nets"]) >= 2 and b["pitch_max_mm"] <= 2.0 and b["overlap_mm"] > 0
        for m in b["members"]:
            assert raw[(tuple(m["from"]), tuple(m["to"]))] == b["layer"]
    first = next(b for b in r["bundles"] if b["layer"] == "B.Cu" and b["nets"] == ["/CLOCK-RB6", "/DATA-RB7"])
    ys = sorted({m["from"][1] for m in first["members"]} | {m["to"][1] for m in first["members"]})
    assert first["direction_deg"] == 0.0 and len(ys) == 2 and abs(first["pitch_median_mm"] - (ys[1] - ys[0])) < 1e-4
    assert first["pitch_median_mm"] == 1.905 and first["overlap_mm"] == 24.13


def test_the_pitch_median_is_the_middle_spacing_not_the_mean(tmp_path: Path) -> None:
    r = rep(board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.3, 150, 80.3, net=2), seg(140, 80.7, 150, 80.7, net=3),
                  seg(140, 81.6, 150, 81.6, net=1)))
    [b] = r["bundles"]
    assert (b["pitch_min_mm"], b["pitch_median_mm"], b["pitch_max_mm"]) == (0.3, 0.4, 0.9)


def test_a_same_net_pair_does_not_join_a_bundle(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.5, 150, 80.5, net=1), seg(140, 81.5, 150, 81.5, net=2))
    [b] = rep(pcb)["bundles"]
    assert len(b["members"]) == 2 and b["pitch_min_mm"] == 1.0


def test_an_outlier_must_overlap_the_bundle_span_not_only_one_member(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80, net=1), seg(145, 80.5, 150, 80.5, net=2), seg(140, 82.5, 144, 82.5, net=3))
    assert rep(pcb)["bundles"][0]["outliers"] == []


def test_a_member_net_further_out_is_no_outlier(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.5, 150, 80.5, net=2), seg(140, 82.5, 150, 82.5, net=1))
    assert rep(pcb)["bundles"][0]["outliers"] == []


def test_three_tracks_with_unequal_pitch_are_an_uneven_pitch_finding(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.4, 150, 80.4, net=2), seg(140, 81.0, 150, 81.0, net=3))
    r = rep(pcb)
    [b] = r["bundles"]
    assert b["uneven_pitch"] is True and b["pitch_spread_mm"] == 0.2
    assert any("\tuneven_pitch\t" in line for line in r["lines"]) and r["summary"]["uneven_pitch"] == 1
    assert rep(pcb, pitch_spread_tol_mm=0.2)["bundles"][0]["uneven_pitch"] is False  # a spread equal to the tolerance is even


def test_a_pair_is_never_uneven(tmp_path: Path) -> None:
    [b] = rep(board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.9, 150, 80.9, net=2)), pitch_spread_tol_mm=0.001)["bundles"]
    assert b["uneven_pitch"] is False


def test_target_pitch_is_width_plus_clearance_from_the_rules(tmp_path: Path) -> None:
    [b] = rep(board(tmp_path, *BUNDLE))["bundles"]
    assert b["target_pitch_mm"] == 0.45  # 0.25 width + 0.2 Default class clearance of simple_led.kicad_pro


def test_target_pitch_is_none_when_widths_differ_or_rules_are_unreadable(tmp_path: Path) -> None:
    [b] = rep(board(tmp_path / "w", seg(140, 80, 150, 80, net=1), seg(140, 80.5, 150, 80.5, net=2, w=0.3)))["bundles"]
    assert b["target_pitch_mm"] is None
    pcb = board(tmp_path / "p", *BUNDLE)
    pcb.with_suffix(".kicad_pro").unlink()
    assert rep(pcb)["bundles"][0]["target_pitch_mm"] is None
    pcb = board(tmp_path / "d", *BUNDLE)
    shutil.copy(Path(__file__).parent / "fixtures" / "custom_rules.kicad_dru", pcb.with_suffix(".kicad_dru"))  # custom rules are not read
    assert rep(pcb)["bundles"][0]["target_pitch_mm"] is None


def _edit_project(pcb: Path, change) -> None:
    data = json.loads(pcb.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    change(data)
    write_layer.save_project(data, pcb.with_suffix(".kicad_pro"))


def test_target_pitch_uses_the_board_minimum_clearance_when_it_is_larger(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80, net=1, w=0.2), seg(140, 80.5, 150, 80.5, net=2, w=0.2))

    def change(data: dict) -> None:
        for cls in data["net_settings"]["classes"]:
            cls["clearance"] = 0.1
        data["board"]["design_settings"]["rules"]["min_clearance"] = 0.2

    _edit_project(pcb, change)
    assert rep(pcb)["bundles"][0]["target_pitch_mm"] == 0.4


def test_target_pitch_is_none_when_a_net_has_no_readable_clearance(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BUNDLE)

    def change(data: dict) -> None:
        for cls in data["net_settings"]["classes"]:
            cls.pop("clearance", None)

    _edit_project(pcb, change)
    r = rep(pcb)
    assert r["status"] == "findings" and r["bundles"][0]["target_pitch_mm"] is None


def test_not_checked_says_the_pitch_is_centreline_spacing_and_no_false_claim(tmp_path: Path) -> None:
    text = " ".join(rep(board(tmp_path, *BUNDLE))["not_checked"])
    assert "The pitch is the centreline spacing, not a gap between copper edges." in text
    assert "clearances are not read" not in text


@pytest.mark.parametrize(
    "routed, bundles, digest",
    [
        ("r2krt/out/pic_programmer.kicad_pcb", 11, "968adf3fc5969af55551c644cd82923df677da6d4ce53b4c63e31c9fd4abb9b1"),
        ("r1krt/out/rung1_usbc_attiny1616.kicad_pcb", 10, "49f183e8249209e57110138452a877261af6930852cb44de011d2502c8f586a9"),
    ],
)
def test_the_report_of_a_routed_board_is_byte_identical_to_before_the_neighbour_extraction(routed: str, bundles: int, digest: str) -> None:
    """Issue 372 moved the neighbour test into ``centre_distance``; each sha256 was taken with the code of main 16d4261,
    before it. Boards of this repository, because KiCad's demo ``video`` changed in 10.0.8 (issue 611)."""
    import hashlib

    report = rep(Path(__file__).parent / "fixtures" / "uw" / routed)
    assert report["summary"]["bundles"] == bundles
    assert hashlib.sha256(json.dumps(report, sort_keys=True).encode()).hexdigest() == digest


def test_the_pitch_of_tracks_that_are_not_quite_parallel_is_measured_at_the_midpoint(tmp_path: Path) -> None:
    """The second track rises by 0.1 mm over 10 mm (0.57 degrees): 0.5 mm apart at its start, 0.55 at its midpoint, 0.6 at its end."""
    [b] = rep(board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.5, 150, 80.6, net=2)))["bundles"]
    assert b["pitch_median_mm"] == b["pitch_min_mm"] == b["pitch_max_mm"] == 0.55


def test_a_long_slanted_track_whose_midpoint_is_on_the_line_is_still_a_neighbour(tmp_path: Path) -> None:
    # issue 877: the distance is the OTHER track's midpoint from this line. Here the long track runs past the short
    # diagonal one about 17 mm to the side, outside a plain box grown by outlier_max_mm, while its midpoint lies on the line.
    short = seg(100, 100, 102, 102, net=1)
    long = seg(111.93, 89.29, 228.07, 252.11, net=2)  # 54.5 degrees, 200 mm, starting after the short one
    pcb = board(tmp_path, short, long)
    assert track_bundles.centre_distance((100, 100), (102, 102), (111.93, 89.29), (228.07, 252.11),
                                         math.sin(math.radians(10))) < 1.0
    assert rep(pcb, parallel_tol_deg=10.0)["status"] == "findings"


def test_the_candidate_pairs_hold_every_neighbour_pair_in_order() -> None:
    # issue 877: against all pairs, on directions and lengths that differ widely
    rnd = random.Random(877)
    sin_tol = math.sin(math.radians(10))
    segs = []
    for _ in range(300):
        x, y = rnd.uniform(0, 60), rnd.uniform(0, 60)
        length = rnd.choice((0.2, 2.0, 20.0, 150.0))
        turn = math.radians(rnd.choice((0, 45, 90, 135)) + rnd.uniform(-9, 9))
        a, b = sorted(((x, y), (x + length * math.cos(turn), y + length * math.sin(turn))))
        segs.append({"a": a, "b": b, "len": math.dist(a, b)})

    def near(i: int, j: int) -> bool:
        d = track_bundles.centre_distance(segs[i]["a"], segs[i]["b"], segs[j]["a"], segs[j]["b"], sin_tol)
        return d is not None and d <= 3.0

    every = [(i, j) for i in range(len(segs)) for j in range(i + 1, len(segs)) if near(i, j)]
    found = [(i, j) for i, later in track_bundles._candidates(segs, sin_tol, 3.0) for j in later if near(i, j)]
    assert len(every) > 100 and found == every
