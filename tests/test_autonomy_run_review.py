"""Review round for ticket 06 at the CLI wiring: every argument the CLI hands the runner is
pinned by a test that goes red if it is dropped, and the "official" label cannot be reached
through a free-form rung, a foreign runs root or a missing refusal."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from boardproof import autonomy_run, rung_backends, rung_runner

from test_input_prep import _build_fixture
from tests._fixture_copy import copy_fixture

_EMPTY = {"violations": [], "unconnected_items": [], "schematic_parity": [], "ignored_checks": []}
OK_INFO = {"available": True, "reason": None, "versions": {}}


def _drc(path, **_kwargs):
    return _EMPTY


def _ok_backend(board, params, timeout_s, log):
    return {"status": "ok", "cause": None}


@pytest.fixture
def board(tmp_path):
    return _build_fixture(tmp_path / "proj")


def _measure(board, tmp_path, **kw):
    kwargs = dict(rung="fixture", backend_name="krt", board=board, runs_root=tmp_path / "runs",
                  parity="required", drc=_drc, availability=OK_INFO, backend=_ok_backend)
    kwargs.update(kw)
    return autonomy_run.run_measurement(**kwargs)


def _reasons(outcome):
    return outcome["report"]["unofficial_reasons"]


# --- arguments the CLI hands the runner ----------------------------------------------------------


def test_the_availability_probe_runs_once_per_measurement(board, tmp_path, monkeypatch):
    calls = []

    def probe(name):
        calls.append(name)
        return {"backend": name, "available": True, "reason": None, "versions": {}}

    monkeypatch.setattr(rung_backends, "availability", probe)
    monkeypatch.setattr(rung_backends, "krt_availability", lambda: probe("krt"))
    _measure(board, tmp_path, availability=None)
    assert calls == ["krt"]


# --- "official" cannot be reached through the rung label or the runs root --------------------------


@pytest.mark.parametrize("bad", ["../x", "a/b", "a\\b", "", "..", "x" * 80])
def test_a_rung_label_that_is_not_a_plain_name_is_refused_before_anything_is_written(board, tmp_path, bad):
    outcome = _measure(board, tmp_path, rung=bad)
    assert outcome["status"] == "SETUP_FAILED"
    assert "rung" in outcome["reason"]
    assert not list((tmp_path / "runs").rglob("manifest.json"))


def test_the_default_runs_root_is_anchored_to_the_repository_not_the_cwd():
    root = Path(rung_runner.__file__).resolve().parents[2]
    assert autonomy_run.DEFAULT_RUNS_ROOT == root / "runs"
    assert autonomy_run.DEFAULT_RUNS_ROOT.is_absolute()


# --- (6) a refusal is a setup status, not five failed attempts ---------------------------------------


def test_a_board_with_a_filled_pour_is_refused_not_scored(tmp_path):
    project = tmp_path / "zone"
    copy_fixture(Path(__file__).parent / "fixtures" / "zone_obstacle", project)
    outcome = _measure(project / "zone_obstacle.kicad_pcb", tmp_path, parity="not_applicable",
                       parity_reason="fixture has no schematic")
    assert outcome["status"] == "REFUSED"
    report = outcome["report"]
    assert (report["attempts_run"], report["attempts_planned"]) == (0, 5)
    assert not list((tmp_path / "runs").rglob("manifest.json"))
    lines = [json.loads(x) for x in (tmp_path / "runs" / "index.jsonl").read_text().splitlines()]
    assert [line["kind"] for line in lines] == ["refused"]
    assert autonomy_run._exit_code(outcome) == autonomy_run.EXIT_REFUSED


# --- (5) the input floor is visible everywhere -------------------------------------------------------------

_VIOLATION = {
    "type": "clearance", "severity": "error", "description": "Clearance violation",
    "items": [{"uuid": "u1", "description": "Track", "pos": {"x": 1.0, "y": 2.0}}],
}
