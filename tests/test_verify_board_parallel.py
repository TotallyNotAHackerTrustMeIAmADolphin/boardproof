"""Issue 402: the gate DRC runs run at the same time, each on its own scratch copy. The
stability comparison is unchanged, and any failed or timed-out run means INCOMPLETE, never PASS."""

from __future__ import annotations

import threading
from pathlib import Path

from boardproof import kicad_cli
from boardproof import verify_board as gate

GOLDEN_PCB = Path(__file__).parent / "fixtures" / "golden_attiny1616_board" / "golden_attiny1616_board.kicad_pcb"


def _report() -> dict:
    return {"violations": [], "unconnected_items": [], "schematic_parity": [], "ignored_checks": []}


def _baseline() -> dict:
    # Pinned rules, so a clean set of runs would PASS and only the failed run can block it.
    return gate.snapshot_rules(GOLDEN_PCB, drc=lambda board, **_: _report())


def test_clean_parallel_runs_with_a_pinned_baseline_pass() -> None:
    result = gate.verify_board(GOLDEN_PCB, parity="required", baseline=_baseline(), drc=lambda board, **_: _report())
    assert result["verdict"] == "PASS"
    assert result["runs"] == gate.GATE_RUNS


def test_the_gate_runs_overlap_each_on_its_own_copy() -> None:
    barrier = threading.Barrier(gate.GATE_RUNS, timeout=30)  # breaks unless all runs are in flight at once
    boards: list[Path] = []

    def drc(board, *, refill_zones, schematic_parity) -> dict:
        boards.append(Path(board))
        barrier.wait()
        return _report()

    result = gate.verify_board(GOLDEN_PCB, parity="required", drc=drc)
    assert result["runs"] == gate.GATE_RUNS
    assert len({b.parent for b in boards}) == gate.GATE_RUNS
    assert [r["run"] for r in result["progress"]["runs"]] == [1, 2, 3]


def test_one_failed_run_among_parallel_runs_is_never_a_pass() -> None:
    lock, calls = threading.Lock(), []

    def drc(board, *, refill_zones, schematic_parity) -> dict:
        with lock:
            calls.append(board)
            n = len(calls)
        if n == 2:
            raise kicad_cli.KicadCliError("timed out")
        return _report()

    result = gate.verify_board(GOLDEN_PCB, parity="required", baseline=_baseline(), drc=drc)
    assert result["verdict"] == "INCOMPLETE"
    assert result["runs"] == gate.GATE_RUNS - 1
    assert any("could not complete a run" in r for r in result["incomplete_reasons"])
