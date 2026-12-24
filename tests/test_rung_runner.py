"""Rung runner, tested only at seam S3: manifest, report and index.

A fake backend and a fake gate boundary stand in for the router and
``verify_board``; every expected value is a literal from the protocol
(pivot-ladder ticket 6), not recomputed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from boardproof import rung_runner, write_layer

BOARD_TEXT = "fake board, version 1\n"
RULES_TEXT = "fake rules, version 1\n"

PASS = {"verdict": "PASS", "unconnected": [], "violations": [], "warnings": [],
        "unstable": False, "incomplete_reasons": []}


def fail_result(nets=("GND", "VCC"), violations=3):
    return {
        "verdict": "FAIL",
        "unconnected": [{"net": n, "items": [f"pad {n}-1", f"pad {n}-2"]} for n in nets],
        "violations": [{"type": "clearance", "description": f"v{i}"} for i in range(violations)],
        "warnings": [], "unstable": False, "incomplete_reasons": [],
    }


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


@pytest.fixture
def project(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "board.kicad_pcb").write_bytes(BOARD_TEXT.encode())
    (src / "board.kicad_dru").write_bytes(RULES_TEXT.encode())
    return src


def make_run(project, tmp_path, *, backend=None, gate=None, plan=None, clock=None, **kw):
    clock = clock or Clock()
    plan = plan if plan is not None else rung_runner.load_protocol()["backends"]["krt"]["plan"]

    def default_backend(board, params, timeout_s, log):
        clock.t += 10
        return {"status": "ok"}

    kwargs = dict(
        rung=2,
        backend_name="krt",
        board=project / "board.kicad_pcb",
        rule_files=[project / "board.kicad_dru"],
        plan=plan,
        backend=backend or default_backend,
        gate=gate or (lambda board: dict(PASS)),
        baseline={"rules": "pinned"},
        tool_versions={"kicad-cli": "9.0.0"},
        runs_root=tmp_path / "runs",
        repo_state=lambda: {"commit": "abc123", "dirty": False},
        clock=clock,
        protocol=rung_runner.load_protocol(),
        invariants=lambda board: {},
    )
    kwargs.update(kw)
    return rung_runner.run_rung(**kwargs), clock


def load(report):
    run_dir = Path(report["run_dir"])
    return (json.loads((run_dir / "manifest.json").read_text()),
            json.loads((run_dir / "report.json").read_text()))


def test_attempts_not_started_before_the_budget_expires_are_not_run_and_stay_in_the_denominator(
        project, tmp_path):
    clock = Clock()

    def backend(board, params, timeout_s, log):
        clock.t += 280
        return {"status": "ok"}

    def gate(board):
        clock.t += 400  # 680 s per attempt including grading
        return dict(PASS)

    report, _ = make_run(project, tmp_path, backend=backend, gate=gate, clock=clock)

    # Attempts start at 0, 680, 1360; the third finishes at 2040, past the 1800 s
    # budget (a failed attempt); then nothing more starts.
    assert (report["attempts_passed"], report["attempts_run"], report["attempts_planned"]) == (2, 3, 5)
    assert [a["status"] for a in report["attempts"]] == ["PASS", "PASS", "TIMEOUT"] + ["NOT_RUN"] * 2
    not_run = report["attempts"][3]
    assert not_run["index"] == 3 and not_run["lever"] == "ordering-inside-out" and not_run["gate"] is None
    assert report["budget_s"] == 1800
    assert report["total_wall_s"] == 2040


def test_an_incomplete_attempt_never_wins_best_attempt_on_empty_lists(project, tmp_path):
    results = iter([
        {"verdict": "INCOMPLETE", "unconnected": [], "violations": [], "warnings": [],
         "unstable": False, "incomplete_reasons": ["kicad-cli timed out"]},
        fail_result(("A",), 5),
    ])
    report, _ = make_run(project, tmp_path, gate=lambda b: next(results),
                         plan=[{"lever": "a", "parameters": {}}, {"lever": "b", "parameters": {}}])
    assert [a["status"] for a in report["attempts"]] == ["INCOMPLETE", "FAIL"]
    assert report["best_attempt"] == 1


def _assisted_after(project, tmp_path, tamper, **kw):
    """Run five attempts; ``tamper(attempt_index)`` fires inside attempt 2 (index 1)."""
    calls = {"n": 0}

    def backend(board, params, timeout_s, log):
        calls["n"] += 1
        if calls["n"] == 2:
            tamper()
        return {"status": "ok"}

    return make_run(project, tmp_path, backend=backend, **kw)[0]


def _index(tmp_path):
    path = tmp_path / "runs" / "index.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_every_invocation_appends_one_index_line_and_never_rewrites_earlier_ones(
        project, tmp_path):
    make_run(project, tmp_path)
    path = tmp_path / "runs" / "index.jsonl"
    first_bytes = path.read_bytes()
    assert [l["kind"] for l in _index(tmp_path)] == ["started", "batch"]

    make_run(project, tmp_path, gate=lambda b: fail_result())
    assert path.read_bytes().startswith(first_bytes)
    lines = [l for l in _index(tmp_path) if l["kind"] == "batch"]
    assert len(lines) == 2
    assert lines[0]["passed"] == 5 and lines[0]["planned"] == 5
    assert lines[1]["passed"] == 0 and lines[1]["planned"] == 5
    assert lines[0]["rung"] == 2 and lines[0]["backend"] == "krt"
    assert lines[0]["protocol_version"] == rung_runner.PROTOCOL_VERSION
    assert lines[0]["manifest_sha"] != lines[1]["manifest_sha"] or lines[0]["run_dir"] != lines[1]["run_dir"]


def gate_passing_first(n):
    """A gate that passes its first ``n`` calls and fails the rest."""
    calls = {"n": 0}

    def gate(board):
        calls["n"] += 1
        return dict(PASS) if calls["n"] <= n else fail_result()

    return gate


def test_a_batch_that_ran_no_attempt_is_not_scored(project, tmp_path):
    make_run(project, tmp_path, budget_s=0)           # nothing starts: run == 0
    make_run(project, tmp_path, gate=gate_passing_first(2))
    result = rung_runner.rung_result(tmp_path / "runs", rung=2, backend_name="krt")
    assert result["reported"]["passed"] == 2
    assert result["batches"] == 2
    assert result["summary"] == "passed in 1 of 1 official batches; reported batch: 2/5"


def test_backends_are_reported_separately_and_never_pooled(project, tmp_path):
    make_run(project, tmp_path, backend_name="krt", gate=lambda b: fail_result())
    make_run(project, tmp_path, backend_name="freerouting",
             plan=rung_runner.load_protocol()["backends"]["freerouting"]["plan"])

    results = rung_runner.rung_results(tmp_path / "runs", rung=2)
    assert set(results) == {"krt", "freerouting"}
    assert results["krt"]["reported"]["passed"] == 0
    assert results["freerouting"]["reported"]["passed"] == 5
    assert results["krt"]["batches"] == 1 and results["freerouting"]["batches"] == 1


def test_a_new_protocol_version_starts_a_fresh_count(project, tmp_path):
    make_run(project, tmp_path, gate=lambda b: fail_result(), protocol_version="1")
    make_run(project, tmp_path, protocol_version="2")
    v1 = rung_runner.rung_result(tmp_path / "runs", rung=2, backend_name="krt",
                                 protocol_version="1")
    v2 = rung_runner.rung_result(tmp_path / "runs", rung=2, backend_name="krt",
                                 protocol_version="2")
    # Neither label is the committed protocol version, so both are unofficial history; what
    # this pins is that the labels never pool.
    assert v1["batches"] == 1 and v1["unofficial_batches"][0]["passed"] == 0
    assert v2["batches"] == 1 and v2["unofficial_batches"][0]["passed"] == 5
    assert v1["reported"] is None and v2["reported"] is None


def test_re_running_an_unplanned_attempt_relabels_the_batch_assisted_and_is_indexed(
        project, tmp_path):
    report, clock = make_run(project, tmp_path, gate=lambda b: fail_result())
    assert report["assisted"] is False

    updated = rung_runner.rerun_attempt(
        report["run_dir"], 2,
        backend=lambda board, params, timeout_s, log: {"status": "ok"},
        gate=lambda b: dict(PASS), clock=clock)

    assert updated["assisted"] is True
    assert any("unplanned" in r for r in updated["assisted_reasons"])
    # The re-run does not change the scored count; it is listed beside it.
    assert (updated["attempts_passed"], updated["attempts_run"]) == (0, 5)
    assert updated["autonomous_pass"] is False
    assert updated["unplanned_reruns"][0]["index"] == 2
    assert updated["unplanned_reruns"][0]["status"] == "PASS"
    on_disk = json.loads((Path(report["run_dir"]) / "report.json").read_text())
    assert on_disk["assisted"] is True
    lines = _index(tmp_path)
    assert [l["kind"] for l in lines] == ["started", "batch", "rerun"]
    result = rung_runner.rung_result(tmp_path / "runs", rung=2, backend_name="krt")
    assert result["reported"]["assisted"] is True
    assert result["batches"] == 1


# --- review round: crash visibility, input tamper, gate validation, caps -------------


def test_a_backend_or_gate_exception_fails_the_attempt_and_the_run_completes(
        project, tmp_path):
    calls = {"n": 0}

    def backend(board, params, timeout_s, log):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("router segfault")
        return {"status": "ok"}

    def gate(board):
        if calls["n"] == 2:
            raise OSError("kicad-cli vanished")
        return dict(PASS)

    report, _ = make_run(project, tmp_path, backend=backend, gate=gate)
    statuses = [a["status"] for a in report["attempts"]]
    assert statuses == ["FAIL", "INCOMPLETE", "PASS", "PASS", "PASS"]
    assert report["attempts"][0]["cause"] == "router-failure"
    assert "router segfault" in report["attempts"][0]["detail"]
    assert "kicad-cli vanished" in " ".join(report["attempts"][1]["gate"]["incomplete_reasons"])
    assert report["attempts_run"] == 5 and report["attempts_passed"] == 3


def test_a_router_failure_never_turns_a_passing_gate_into_a_pass(project, tmp_path):
    report, _ = make_run(project, tmp_path,
                         backend=lambda b, p, t, l: {"status": "failure"},
                         plan=[{"lever": "grid", "parameters": {}}])
    assert report["attempts"][0]["status"] == "FAIL"
    assert report["attempts"][0]["cause"] == "router-failure"
    assert report["attempts_passed"] == 0


def test_tampering_with_the_frozen_copy_between_attempts_is_assisted(project, tmp_path):
    def tamper():
        frozen = next((tmp_path / "runs").rglob("frozen"))
        (frozen / "board.kicad_dru").write_bytes(b"(severity ignore)\n")

    report = _assisted_after(project, tmp_path, tamper)
    assert report["assisted"] is True
    assert any("frozen" in r and "board.kicad_dru" in r for r in report["assisted_reasons"])


@pytest.mark.parametrize("bad", [
    {**PASS, "incomplete_reasons": ["cap hit"]},
    {"verdict": "PASS"},
])
def test_a_malformed_or_self_contradicting_gate_result_is_incomplete_never_a_pass(
        project, tmp_path, bad):
    report, _ = make_run(project, tmp_path, gate=lambda b: bad,
                         plan=[{"lever": "grid", "parameters": {}}])
    attempt = report["attempts"][0]
    assert attempt["status"] == "INCOMPLETE"
    assert attempt["gate"]["verdict"] == "INCOMPLETE"
    assert attempt["gate"]["incomplete_reasons"]
    assert report["attempts_passed"] == 0


@pytest.mark.parametrize("kw", [
    {"attempt_timeout_s": 60},
])
def test_a_run_off_the_protocol_constants_is_unofficial_and_not_an_autonomous_pass(
        project, tmp_path, kw):
    report, _ = make_run(project, tmp_path, **kw)
    assert report["unofficial"] is True
    assert report["unofficial_reasons"]
    assert report["autonomous_pass"] is False
    assert report["attempts_passed"] >= 1


# --- round 2: what the gate reads, vanished output, orphans, caps -------------------------


@pytest.mark.parametrize("new_file", [
    "lib.pretty/part.txt",
])
def test_a_new_file_the_gate_would_read_in_an_attempt_copy_is_assisted_and_named(
        project, tmp_path, new_file):
    def backend(board, params, timeout_s, log):
        target = board.parent / new_file
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"planted by the backend\n")
        return {"status": "ok"}

    report, _ = make_run(project, tmp_path, backend=backend)
    assert report["assisted"] is True
    assert report["autonomous_pass"] is False
    assert any(Path(new_file).name in r for r in report["assisted_reasons"])


def test_a_backend_that_deletes_its_output_board_fails_that_attempt_not_the_batch(
        project, tmp_path):
    calls = {"n": 0}

    def backend(board, params, timeout_s, log):
        calls["n"] += 1
        if calls["n"] == 2:
            board.unlink()
        return {"status": "ok"}

    report, _ = make_run(project, tmp_path, backend=backend)
    statuses = [a["status"] for a in report["attempts"]]
    assert statuses == ["PASS", "INCOMPLETE", "PASS", "PASS", "PASS"]
    assert "board" in report["attempts"][1]["detail"]
    assert report["attempts"][1]["output_board_sha256"] is None
    assert report["attempts_run"] == 5 and report["attempts_passed"] == 4


@pytest.mark.parametrize("warnings", [None])
def test_a_gate_result_without_a_list_of_warnings_is_incomplete(project, tmp_path, warnings):
    report, _ = make_run(project, tmp_path, gate=lambda b: {**PASS, "warnings": warnings},
                         plan=[{"lever": "grid", "parameters": {}}])
    assert report["attempts"][0]["status"] == "INCOMPLETE"
    assert any("warnings" in r for r in report["attempts"][0]["gate"]["incomplete_reasons"])


@pytest.mark.parametrize("flag", ["false"])
def test_an_incomplete_result_carries_warnings_unstable_from_a_malformed_gate_result(flag):
    """Issue 281: _incomplete kept `unstable` but dropped issue 278's warnings_unstable.
    The flag is informational: the verdict stays INCOMPLETE either way."""
    malformed = {**PASS, "warnings": "not a list"}
    if flag is not None:
        malformed["warnings_unstable"] = flag
    out = rung_runner._validate_gate_result(malformed)
    assert out["verdict"] == "INCOMPLETE"
    assert out["warnings_unstable"] is (flag is True)


@pytest.mark.parametrize("entry", [
    {"index": 4, "lever": "grid", "parameters": {}},
])
def test_an_unplanned_attempt_log_entry_is_assisted(project, tmp_path, entry):
    def tamper():
        log = next((tmp_path / "runs").rglob("attempt_log.jsonl"))
        with log.open("a") as fh:
            fh.write(json.dumps(entry) + "\n")

    report = _assisted_after(project, tmp_path, tamper)
    assert report["assisted"] is True
    assert any("unplanned" in r for r in report["assisted_reasons"])


# --- GitHub issue 68: KiCad holds a lock file in the project being graded ------------------


def _kicad_lock(target: Path) -> Path:
    lock = target.with_name(f"~{target.name}.lck")
    lock.write_bytes(b'{"hostname":"SOMEONE-ELSES-PC","username":"someone"}')
    return lock


@pytest.mark.parametrize("name", ["board.kicad_pcb"])
def test_a_run_on_a_board_open_in_kicad_is_refused_before_any_attempt(project, tmp_path, name):
    write_layer.save_project({}, project / "board.kicad_pro")
    lock = _kicad_lock(project / name)
    ran: list = []

    def backend(board, params, timeout_s, log):
        ran.append(board)
        return {"status": "ok"}

    report, _ = make_run(project, tmp_path, backend=backend)
    assert report["status"] == "REFUSED"
    assert str(lock) in report["reason"] and "KiCad" in report["reason"]
    assert report["code"] == "file_open_in_kicad" and report["lock_file"] == str(lock)
    assert ran == [] and report["attempts_run"] == 0 and report["attempts"] == []
    assert not any(str(p).endswith("project") for p in (tmp_path / "runs").rglob("*") if p.is_dir()), \
        "no scratch copy of the project was made"
    assert lock.exists(), "the lock is left where it is"
