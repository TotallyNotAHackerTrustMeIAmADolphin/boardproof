"""Delta review of ticket 06 at the CLI: injected seams, whole-project rung pin, setup
failures in the index, superscript-safe rung parsing, policy counts in the summary."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from boardproof import autonomy_run, rung_runner

from test_autonomy_run_review import OK_INFO, _drc, _measure, _ok_backend, board  # noqa: F401
from test_input_prep import GOLDEN_DIR, GOLDEN_NAME


def _reasons(outcome):
    return outcome["report"]["unofficial_reasons"]


def test_setup_failures_are_written_to_the_index(board, tmp_path):  # noqa: F811
    outcome = _measure(board, tmp_path, rung="../x")
    assert outcome["status"] == "SETUP_FAILED"
    lines = [json.loads(x) for x in (tmp_path / "runs" / "index.jsonl").read_text().splitlines()]
    assert [line["kind"] for line in lines] == ["setup_failed"]
    assert "rung" in lines[0]["reason"]
    assert lines[0]["backend"] == "krt" and lines[0]["protocol_sha256"]
    assert not list((tmp_path / "runs").rglob("manifest.json"))
    result = rung_runner.rung_result(tmp_path / "runs", "../x", "krt")
    assert result["batches"] == 0


def test_a_missing_board_is_a_setup_failure_line(tmp_path):
    code = autonomy_run.main([
        "--rung", "2", "--backend", "krt", "--board", str(tmp_path / "nope.kicad_pcb"),
        "--runs-root", str(tmp_path / "runs"), "--parity", "required",
    ])
    assert code == autonomy_run.EXIT_SETUP
    lines = [json.loads(x) for x in (tmp_path / "runs" / "index.jsonl").read_text().splitlines()]
    assert lines[0]["kind"] == "setup_failed" and "board not found" in lines[0]["reason"]


@pytest.mark.parametrize("label", ["²", "٣", "1²"])
def test_a_non_ascii_digit_rung_is_a_setup_failure_not_a_crash(board, tmp_path, label):  # noqa: F811
    code = autonomy_run.main([
        "--rung", label, "--backend", "krt", "--board", str(board),
        "--runs-root", str(tmp_path / "runs"), "--parity", "required",
    ])
    assert code == autonomy_run.EXIT_SETUP


def test_an_outline_only_pour_is_measured_and_recorded_in_the_manifest(tmp_path):
    from test_rung_backends_pour import _zone_board

    board = _zone_board(tmp_path, "poured", strip_fill=True)
    outcome = _measure(board, tmp_path, parity="not_applicable", parity_reason="fixture has no schematic")
    assert outcome["status"] == "RAN"
    manifest = json.loads((Path(outcome["report"]["run_dir"]) / "manifest.json").read_text())
    zones = manifest["setup"]["pour_zones"]
    assert [(z["net"], z["filled_in_file"]) for z in zones] == [("GND", False)]
