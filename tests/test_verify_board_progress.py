"""Issue 323: verify_board states its planned kicad-cli runs before the first one and reports
each run (n of m, finished or failed), through a callback (MCP progress notifications on the
server) and in the result. Reporting only: the verdict and the runs are unchanged.
pin_rule_baseline (issue 326 item 3) no longer refills zones for a run that only reads
ignored_checks, a setting the refill cannot change."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from boardproof import kicad_cli
from boardproof import verify_board as gate

FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN_PCB = FIXTURES / "golden_attiny1616_board" / "golden_attiny1616_board.kicad_pcb"


def _report() -> dict:
    return {"violations": [], "unconnected_items": [], "schematic_parity": [], "ignored_checks": []}


class _Drc:
    def __init__(self, fail_on: int | None = None) -> None:
        self.calls = 0
        self.fail_on = fail_on
        self.messages_at_call: list[int] = []
        self.log: list[str] | None = None

    def __call__(self, board, *, refill_zones, schematic_parity) -> dict:
        self.calls += 1
        if self.log is not None:
            self.messages_at_call.append(len(self.log))
        if self.calls == self.fail_on:
            raise kicad_cli.KicadCliError("boom")
        return _report()


def test_snapshot_rules_does_not_refill() -> None:
    calls = []

    def drc(board, *, refill_zones, schematic_parity):
        calls.append(refill_zones)
        return _report()

    gate.snapshot_rules(GOLDEN_PCB, drc=drc)
    assert calls == [False]


def test_snapshot_rules_runs_exactly_one_drc_without_refill(tmp_path) -> None:
    board = tmp_path / "simple_led.kicad_pcb"
    shutil.copy(FIXTURES / "simple_led.kicad_pcb", board)
    calls = []

    def fake_drc(path, **kwargs):
        calls.append(kwargs)
        return {"ignored_checks": []}

    gate.snapshot_rules(board, drc=fake_drc)
    assert len(calls) == 1
    assert calls[0]["refill_zones"] is False


def test_progress_is_kept_when_the_copy_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_a, **_k):
        raise OSError("no copy")

    monkeypatch.setattr(gate, "_copy_project", broken)
    result = gate.verify_board(GOLDEN_PCB, parity="required", drc=_Drc())
    assert result["verdict"] == "INCOMPLETE"
    assert result["progress"]["planned_runs"] == 3 and result["progress"]["plan"]


_ZONE = {"uuid": "z", "filled_layers": ["F.Cu"], "intended_layers": ["F.Cu"]}


@pytest.mark.parametrize(
    "stored",
    [
        {"status": "ok", "zones": [dict(_ZONE)]},
    ],
)
def test_the_plan_and_the_comparison_agree_on_the_refill(stored: dict) -> None:
    called: list[Path] = []
    gate.stored_fill_comparison(GOLDEN_PCB, stored, called.append)
    assert bool(called) == gate._refill_runs(stored, called.append)
    assert gate._refill_runs(stored, None) is False
