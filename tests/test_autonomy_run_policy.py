"""Delta review of ticket 06 at the CLI: injected seams, whole-project rung pin, setup
failures in the index, superscript-safe rung parsing, policy counts in the summary."""

from __future__ import annotations

import json

from boardproof import autonomy_run, rung_runner

from test_autonomy_run_review import _measure, board  # noqa: F401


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
