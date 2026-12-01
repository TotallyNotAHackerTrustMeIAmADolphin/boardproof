"""verify_board keeps distinct kicad-cli markers that share type, description and position."""

from __future__ import annotations

from pathlib import Path

from boardproof.verify_board import _classify, _unconnected, _union, verify_board

GOLDEN_PCB = Path(__file__).parent / "fixtures" / "golden_attiny1616_board" / "golden_attiny1616_board.kicad_pcb"


def _silk(n: int) -> dict:
    items = [{"description": "Footprint R1", "pos": {"x": 1.0, "y": 2.0}, "uuid": f"u{n}"}]
    return {"type": "silk_overlap", "severity": "warning", "items": items}


def _report(count: int) -> dict:
    return {"violations": [_silk(i) for i in range(count)], "unconnected_items": [], "schematic_parity": []}


def test_identical_silk_overlaps_are_all_counted() -> None:
    _, warnings, _ = _classify(_report(3))
    assert len(warnings) == 3


def test_union_across_runs_counts_each_marker_once() -> None:
    runs = [_classify(_report(3))[1], _classify(_report(3))[1], _classify(_report(2))[1]]
    assert len(_union(runs)) == 3


def _unconnected_entry() -> dict:
    items = [{"description": "Pad 1 [N] of R1", "pos": {"x": 1.0, "y": 2.0}}]
    return {"type": "unconnected_items", "severity": "error", "items": items}


def test_identical_unconnected_entries_are_all_counted() -> None:
    report = {"unconnected_items": [_unconnected_entry() for _ in range(3)]}
    assert len(_unconnected(report)) == 3


def test_unequal_runs_through_verify_board_count_the_most_and_flag_unstable() -> None:
    """Three runs with 3, 3 and 2 identical markers: the merged count is 3, flagged unstable."""
    error = {**_silk(0), "severity": "error"}
    reports = [
        {"violations": [error] * n, "unconnected_items": [], "schematic_parity": [], "ignored_checks": []}
        for n in (3, 3, 2)
    ]
    calls: list[int] = []

    def fake(board, *, refill_zones, schematic_parity) -> dict:
        calls.append(1)
        return reports[len(calls) - 1]

    result = verify_board(GOLDEN_PCB, parity="required", drc=fake)
    assert len(result["violations"]) == 3
    assert result["unstable"] is True
