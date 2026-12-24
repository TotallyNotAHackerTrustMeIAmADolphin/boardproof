"""Issue 403: the refill-and-save run's report counts as gate run 1, so only 2 more DRCs run.

Pinned on ``verify_pass_base`` (its GND zone stores a fill), with real kicad-cli on a copy.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import kicad_cli
from boardproof import verify_board as gate
from tests._fixture_copy import copy_fixture

pytestmark = pytest.mark.usefixtures("empty_kicad_config")  # issue 623

BASE = Path(__file__).parent / "fixtures" / "verify_pass_base"


def _board(tmp_path: Path, name: str) -> Path:
    copy_fixture(BASE, tmp_path / name)
    return tmp_path / name / "verify_pass_base.kicad_pcb"


def _keys(report: dict) -> tuple[set, set, set]:
    errors, warnings, _ = gate._classify(report)
    return set(errors), set(warnings), set(gate._unconnected(report))


def test_the_refill_report_equals_a_plain_refill_drc(tmp_path: Path) -> None:
    saved = gate.kicad_refill_in_place(_board(tmp_path, "save"))
    plain = kicad_cli.run_drc(_board(tmp_path, "plain"), refill_zones=True, schematic_parity=False)
    assert _keys(saved) == _keys(plain)


def test_verify_board_runs_two_more_drcs_after_the_refill(tmp_path: Path, monkeypatch) -> None:
    calls = []
    real = kicad_cli._run_report

    def counting(subcommand, *args, **kwargs):
        calls.append(kwargs.get("report_name"))
        return real(subcommand, *args, **kwargs)

    monkeypatch.setattr(kicad_cli, "_run_report", counting)
    result = gate.verify_board(_board(tmp_path, "b"), parity="not_applicable", parity_reason="fixture")
    # issue 480: the third drc_report.json is the run on the stored fill
    assert sorted(calls) == ["drc_report.json"] * 3 + ["refill_report.json"]
    assert result["stored_fill"]["comparison"]["status"] == "matches"


def test_a_refill_report_without_unconnected_items_is_not_reused(tmp_path: Path, monkeypatch) -> None:
    pcb = _board(tmp_path, "b")
    baseline = gate.snapshot_rules(pcb)  # real kicad-cli, before the stub: a pinned baseline
    real = kicad_cli._run_report
    calls = []
    gap = {"items": [{"description": "x", "pos": {"x": 1, "y": 1}, "uuid": "u1"},
                     {"description": "y", "pos": {"x": 2, "y": 2}, "uuid": "u2"}]}

    def stub(subcommand, input_path, *, report_name, **kwargs):
        calls.append(report_name)
        report = real(subcommand, input_path, report_name=report_name, **kwargs)
        if report_name == "refill_report.json":
            report.pop("unconnected_items")  # not read as clean, so never a gate run
        else:
            report["unconnected_items"] = [gap]
        return report

    monkeypatch.setattr(kicad_cli, "_run_report", stub)
    result = gate.verify_board(pcb, parity="not_applicable", parity_reason="fixture", baseline=baseline)
    assert calls.count("drc_report.json") == gate.GATE_RUNS + 1  # issue 480: and the stored fill
    assert result["verdict"] != "PASS"
    assert result["progress"]["planned_runs"] == len(result["progress"]["runs"]) == gate.GATE_RUNS + 2
