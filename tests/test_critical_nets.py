"""report_critical_nets (src/boardproof/critical_nets.py; GitHub issue 299).

Fixture: the ``simple_led`` board (nets VCC 1, LED_ANODE 2, GND 3; copper F.Cu and B.Cu) plus hand-written
``(segment ...)``, ``(arc ...)`` and ``(via ...)`` nodes added through the write layer, as in tests/test_track_jogs.py.
"""

from __future__ import annotations

import math
import shutil
from pathlib import Path

from kicad_tools.sexp import parse_string

from boardproof import critical_nets, write_layer

FIXTURES = Path(__file__).parent / "fixtures"
_N = iter(range(1, 10_000))


def seg(x1, y1, x2, y2, layer="F.Cu", net=1, w=0.25) -> str:
    return (f'(segment (start {x1} {y1}) (end {x2} {y2}) (width {w}) (layer "{layer}") (net {net}) '
            f'(uuid "00000000-0000-4000-8000-{next(_N):012d}"))')


def arc(s, m, e, layer="F.Cu", net=1) -> str:
    return (f'(arc (start {s[0]} {s[1]}) (mid {m[0]} {m[1]}) (end {e[0]} {e[1]}) (width 0.25) (layer "{layer}") (net {net}) '
            f'(uuid "00000000-0000-4000-8000-{next(_N):012d}"))')


def via(x, y, net=1) -> str:
    return (f'(via (at {x} {y}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net {net}) '
            f'(uuid "00000000-0000-4000-8000-{next(_N):012d}"))')


def board(tmp_path: Path, *nodes: str, inner: bool = False) -> Path:
    dest = tmp_path / "board"
    dest.mkdir(parents=True)
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_prl"):
        shutil.copy(FIXTURES / f"simple_led{suffix}", dest / f"simple_led{suffix}")
    pcb = dest / "simple_led.kicad_pcb"
    root = write_layer.load(pcb)
    if inner:
        root.find("layers").append(parse_string('(1 "In1.Cu" signal)'))
    for text in nodes:
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    return pcb


def report(pcb: Path, nets=("VCC",), **kw) -> dict:
    return critical_nets.report_critical_nets(pcb, list(nets), **kw)


def row(rep: dict, net: str) -> dict:
    return next(r for r in rep["nets"] if r["net"] == net)


def test_a_far_neighbour_whose_bounding_box_overlaps_is_still_beyond_the_cutoff(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 90), seg(140, 84, 146, 90, net=3))  # lines 2.83 mm apart, boxes overlap
    assert row(report(pcb), "VCC")["neighbours"] == []
    [n] = row(report(pcb, neighbour_max_mm=3.0), "VCC")["neighbours"]
    assert abs(n["min_gap_mm"] - (4 / math.sqrt(2) - 0.25)) < 1e-9 and abs(n["parallel_mm"] - 6 * math.sqrt(2)) < 1e-9


def test_opposite_copper_counts_the_shared_stretch_once_and_ignores_a_far_one(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80), seg(141, 80, 146, 80, layer="B.Cu", net=3), seg(144, 80, 149, 80, layer="B.Cu", net=3),
                seg(140, 85, 150, 85, layer="B.Cu", net=2))
    [o] = row(report(pcb), "VCC")["opposite"]
    assert abs(o["overlap_mm"] - 8.5) < 1e-9  # 140.75 .. 149.25, once


def test_an_arc_makes_the_result_incomplete_and_a_net_arc_adds_its_length(tmp_path: Path) -> None:
    pcb = board(tmp_path, arc((140, 80), (145, 75), (150, 80)))
    rep = report(pcb)
    assert rep["status"] == "incomplete" and rep["summary"]["rows_complete"] is False and rep["summary"]["arcs_not_analysed"] == 1
    assert abs(row(rep, "VCC")["length_mm"] - 5 * math.pi) < 1e-9 and row(rep, "VCC")["arcs"] == 1
    other = report(board(tmp_path / "o", seg(140, 80, 150, 80), arc((140, 90), (145, 85), (150, 90), net=3)))
    assert other["status"] == "incomplete" and "VCC	total	length_mm=10.0000	vias=0	segments=1	arcs=0" in other["lines"]


def test_a_collinear_arc_is_unreadable_and_incomplete(tmp_path: Path) -> None:
    rep = report(board(tmp_path, seg(140, 80, 150, 80), arc((140, 90), (145, 90), (150, 90))))
    assert rep["status"] == "incomplete" and len(rep["unreadable"]) == 1


def test_an_inner_layer_track_has_no_opposite_layer_and_is_incomplete(tmp_path: Path) -> None:
    rep = report(board(tmp_path, seg(140, 80, 150, 80, layer="In1.Cu"), inner=True))
    assert rep["status"] == "incomplete" and any("inner layer In1.Cu" in x for x in rep["incomplete_reasons"])
    assert row(rep, "VCC")["layers"][0]["layer"] == "In1.Cu"


def test_a_net_not_on_the_board_is_incomplete_and_named(tmp_path: Path) -> None:
    rep = report(board(tmp_path, seg(140, 80, 150, 80)), nets=("VCC", "NOPE"))
    assert rep["status"] == "incomplete" and rep["unknown_nets"] == ["NOPE"] and [r["net"] for r in rep["nets"]] == ["VCC"]
    assert report(board(tmp_path / "b"), nets=("NOPE",))["status"] == "nothing_checked"


def test_a_declared_net_without_track_or_via_is_incomplete_not_clean(tmp_path: Path) -> None:
    rep = report(board(tmp_path, seg(140, 80, 150, 80)), nets=("VCC", "LED_ANODE"))
    assert rep["status"] == "incomplete" and any("LED_ANODE" in x for x in rep["incomplete_reasons"])
    assert row(rep, "LED_ANODE")["length_mm"] == 0.0
    assert report(board(tmp_path / "b"), nets=("LED_ANODE",))["status"] == "nothing_checked"


def test_an_unreadable_item_is_listed_and_the_result_incomplete(tmp_path: Path) -> None:
    bad = f'(segment (start 140 90) (width 0.25) (layer "F.Cu") (net 1) (uuid "00000000-0000-4000-8000-{next(_N):012d}"))'  # no end
    wrong_layer = seg(140, 95, 150, 95, layer="In9.Cu")
    rep = report(board(tmp_path, seg(140, 80, 150, 80), bad, wrong_layer))
    assert rep["status"] == "incomplete" and len(rep["unreadable"]) == 2 and rep["summary"]["rows_complete"] is False
    assert abs(row(rep, "VCC")["length_mm"] - 10.0) < 1e-9


def test_bad_input_is_refused(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 150, 80))
    assert report(tmp_path / "missing.kicad_pcb")["status"] == "error"
    for bad in ([], "VCC", [1], None):
        assert critical_nets.report_critical_nets(pcb, bad)["status"] == "error"  # type: ignore[arg-type]
    for kw in ({"neighbour_max_mm": -1}, {"neighbour_max_mm": 21}, {"neighbour_max_mm": float("nan")}, {"neighbour_max_mm": True},
               {"parallel_tol_deg": 0}, {"parallel_tol_deg": 11}, {"opposite_margin_mm": -0.1}, {"opposite_margin_mm": 6}):
        assert report(pcb, **kw)["status"] == "error", kw


def test_a_missing_or_negative_width_is_refused_by_the_reader() -> None:
    import pytest

    from boardproof import raw_geometry

    for text in ('(segment (start 1 1) (end 2 2) (layer "F.Cu"))', "(segment (width -0.1))", "(segment (width x))"):
        with pytest.raises(raw_geometry.RawGeometryError):
            critical_nets._width(parse_string(text))
    assert critical_nets._width(parse_string("(segment (width 0.2))")) == 0.2


def test_kicad_demo_pic_programmer_figures_checked_against_the_raw_tokens(kicad_demos_dir: Path) -> None:
    """Read from the install, never written. Figures measured with KiCad 10.0.7's demo (a baseline, not a target)."""
    pcb = kicad_demos_dir / "pic_programmer" / "pic_programmer.kicad_pcb"
    rep = report(pcb, nets=("/DATA-RB7",))
    assert rep["status"] == "listed", rep["incomplete_reasons"]
    r = row(rep, "/DATA-RB7")
    assert (r["vias"], r["segments"]) == (3, 34) and abs(r["length_mm"] - 214.2284) < 1e-4
    assert [(x["layer"], round(x["length_mm"], 4)) for x in r["layers"]] == [("B.Cu", 119.9589), ("F.Cu", 94.2695)]
    assert "/DATA-RB7\tB.Cu\tneighbour\t/pic_sockets/VCC_PIC\tparallel_mm=7.6200\tmin_gap_mm=0.7700" in rep["lines"]
    assert "/DATA-RB7\tF.Cu\topposite B.Cu\t/pic_sockets/VCC_PIC\toverlap_mm=4.0355" in rep["lines"]
    # the same total from the raw (start)/(end) tokens of the net's segments, and its vias from the raw (via) nodes
    root = write_layer.load(pcb)
    total, vias = 0.0, 0
    for c in root.children:
        if c.is_atom or c.name not in ("segment", "via") or c.find("net").values != ["/DATA-RB7"]:
            continue
        if c.name == "via":
            vias += 1
        else:
            (x1, y1), (x2, y2) = (tuple(float(v) for v in c.find(k).values[:2]) for k in ("start", "end"))
            total += math.hypot(x2 - x1, y2 - y1)
    assert vias == r["vias"] and abs(total - r["length_mm"]) < 1e-9
    assert report(pcb, nets=("/DATA-RB7",))["lines"] == rep["lines"]
