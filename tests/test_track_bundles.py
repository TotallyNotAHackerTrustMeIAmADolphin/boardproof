"""report_track_bundles (src/boardproof/track_bundles.py; GitHub issue 313, report part).

Fixture: the ``simple_led`` board (nets VCC 1, LED_ANODE 2, GND 3; copper F.Cu and B.Cu) plus hand-written
``(segment ...)`` and ``(arc ...)`` nodes added through the write layer, as in tests/test_critical_nets.py.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from boardproof import track_bundles, write_layer
from tests.test_critical_nets import arc, board, seg

# Three horizontal tracks of three nets, 0.5 mm apart, overlapping from x 142 to 150.
BUNDLE = (seg(140, 80, 150, 80, net=1), seg(142, 80.5, 152, 80.5, net=2), seg(141, 81, 150, 81, net=3))


def rep(pcb: Path, **kw) -> dict:
    return track_bundles.report_track_bundles(pcb, **kw)


def test_an_arc_without_a_finding_is_incomplete_and_with_one_coverage_is_incomplete(tmp_path: Path) -> None:
    alone = rep(board(tmp_path / "a", arc((140, 80), (141, 81), (142, 80))))
    assert alone["status"] == "incomplete" and alone["summary"]["arcs_not_checked"] == 1
    both = rep(board(tmp_path / "b", *BUNDLE, arc((140, 90), (141, 91), (142, 90))))
    assert both["status"] == "findings" and both["summary"]["coverage_complete"] is False and both["incomplete_reasons"]


def test_a_zero_length_segment_is_skipped_not_bundled(tmp_path: Path) -> None:
    r = rep(board(tmp_path, seg(140, 80, 140, 80, net=1), seg(140, 80.5, 150, 80.5, net=2)))
    assert r["status"] == "none_found" and r["summary"]["zero_length_skipped"] == 1


def test_bad_parameters_are_refused(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BUNDLE)
    for kw in ({"max_pitch_mm": 0}, {"max_pitch_mm": float("nan")}, {"max_pitch_mm": True}, {"max_pitch_mm": 21},
               {"parallel_tol_deg": 0}, {"parallel_tol_deg": 11}, {"outlier_max_mm": 0.5}, {"outlier_max_mm": 21},
               {"pitch_spread_tol_mm": 0}, {"pitch_spread_tol_mm": 6}):
        assert rep(pcb, **kw)["status"] == "error", kw
    assert rep(tmp_path / "missing.kicad_pcb")["status"] == "error"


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


def test_a_pair_is_never_uneven(tmp_path: Path) -> None:
    [b] = rep(board(tmp_path, seg(140, 80, 150, 80, net=1), seg(140, 80.9, 150, 80.9, net=2)), pitch_spread_tol_mm=0.001)["bundles"]
    assert b["uneven_pitch"] is False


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


def test_target_pitch_is_none_when_a_net_has_no_readable_clearance(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BUNDLE)

    def change(data: dict) -> None:
        for cls in data["net_settings"]["classes"]:
            cls.pop("clearance", None)

    _edit_project(pcb, change)
    r = rep(pcb)
    assert r["status"] == "findings" and r["bundles"][0]["target_pitch_mm"] is None


@pytest.mark.parametrize(
    "routed, bundles, digest",
    [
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
