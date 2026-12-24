"""The measurement CLI: setup order, availability and exit codes, at the S3 seam.

The kicad-cli boundary and the router are fakes here; the real router and gate run in
tests/test_rung_backends.py. Expected values are literals of the fixture build
(tests/test_input_prep.py adds two copper-layer texts and one silkscreen text).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from boardproof import autonomy_run, rung_backends

from test_input_prep import _build_fixture

@pytest.fixture
def board(tmp_path):
    return _build_fixture(tmp_path / "proj")


def test_main_exit_codes_and_json_summary(board, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("FREEROUTING_JAR_PATH", raising=False)
    monkeypatch.setattr(rung_backends.routing_toolset, "find_java", lambda: Path("java"))  # issue 189
    code = autonomy_run.main([
        "--rung", "fixture", "--backend", "freerouting", "--board", str(board),
        "--runs-root", str(tmp_path / "runs"), "--parity", "required",
    ])
    assert code == autonomy_run.EXIT_UNAVAILABLE == 3
    summary = json.loads(capsys.readouterr().out)
    assert summary["status"] == "UNAVAILABLE"
    assert summary["backend"] == "freerouting"
    assert "FREEROUTING_JAR_PATH" in summary["reason"]


def test_main_refuses_a_missing_board_without_writing_anything(tmp_path, capsys):
    code = autonomy_run.main([
        "--rung", "fixture", "--backend", "krt", "--board", str(tmp_path / "nope.kicad_pcb"),
        "--runs-root", str(tmp_path / "runs"), "--parity", "required",
    ])
    assert code == autonomy_run.EXIT_SETUP == 2
    assert not list((tmp_path / "runs").rglob("manifest.json"))  # only an index line, no run
