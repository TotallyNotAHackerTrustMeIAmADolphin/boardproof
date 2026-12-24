"""Review round for ticket 06: bypasses of "official" and "first scored batch",
refusals, router-versus-adapter time, repository state and superset invariants."""

from __future__ import annotations

import pytest

from boardproof import rung_runner

from test_rung_runner import Clock, make_run, project  # noqa: F401
from tests._hermetic_git import run_git


def _plan():
    return rung_runner.load_protocol()["backends"]["krt"]["plan"]


# --- (3d, 3e) "official" cannot be reached by omitting or injecting things --------------------


def test_omitting_invariants_makes_the_run_unofficial(project, tmp_path):  # noqa: F811
    report, _ = make_run(project, tmp_path, invariants=None)
    assert report["unofficial"] is True
    assert any("invariants" in r for r in report["unofficial_reasons"])
    assert report["autonomous_pass"] is False


def test_omitting_the_protocol_makes_the_run_unofficial(project, tmp_path):  # noqa: F811
    report, _ = make_run(project, tmp_path, protocol=None)
    assert report["unofficial"] is True
    assert any("protocol was not supplied" in r for r in report["unofficial_reasons"])


def test_an_injected_protocol_cannot_launder_a_custom_plan(project, tmp_path):  # noqa: F811
    protocol = rung_runner.load_protocol()
    custom = [{"lever": "grid", "parameters": {"grid_step_mm": 0.05}}] * 5
    protocol["backends"]["krt"]["plan"] = custom  # the injected table agrees with the plan...
    report, _ = make_run(project, tmp_path, plan=custom, protocol=protocol)
    assert report["unofficial"] is True  # ...but the committed file does not
    assert any("committed" in r for r in report["unofficial_reasons"])


def test_an_injected_budget_that_differs_from_the_committed_file_is_unofficial(project, tmp_path):  # noqa: F811
    protocol = rung_runner.load_protocol()
    protocol["budget_s"] = 99999
    report, _ = make_run(project, tmp_path, protocol=protocol)
    assert report["unofficial"] is True
    assert any("protocol" in r and "committed" in r for r in report["unofficial_reasons"])


# --- (7) the router cap is charged against router time, not adapter overhead ------------------


def test_adapter_overhead_does_not_turn_a_fast_router_into_a_timeout(project, tmp_path):  # noqa: F811
    clock = Clock()

    def backend(board, params, timeout_s, log):
        clock.t += 400  # routing 10 s plus 390 s of loading and diffing
        return {"status": "ok", "router_elapsed_s": 10.0}

    report, _ = make_run(project, tmp_path, backend=backend, clock=clock, plan=_plan()[:1])
    attempt = report["attempts"][0]
    assert attempt["status"] == "PASS"
    assert attempt["router_wall_s"] == 10.0
    assert attempt["backend_wall_s"] == 400.0
    assert attempt["adapter_overhead_s"] == 390.0


def test_a_router_that_really_ran_past_the_cap_is_still_a_timeout(project, tmp_path):  # noqa: F811
    clock = Clock()

    def backend(board, params, timeout_s, log):
        clock.t += 310
        return {"status": "ok", "router_elapsed_s": 305.0}

    report, _ = make_run(project, tmp_path, backend=backend, clock=clock)
    assert report["attempts"][0]["status"] == "TIMEOUT"
    assert report["attempts"][0]["cause"] == "router-timeout"


# --- (4) the repository state ignores the runner's own files ------------------------------------


def _git(cwd, *args):
    run_git(*args, cwd=cwd)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    (root / "tracked.txt").write_text("x\n")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    return root


# --- (8) invariants may be "must still contain" sets -----------------------------------------------


# --- (5) the input floor is visible and labels the rung ----------------------------------------------

_DIRTY = {"grading_status": "FAIL", "certified": False, "error_count": 2, "unconnected_nets": 11,
          "unhandled": [], "router_text_check_ok": True}
_CLEAN = {"grading_status": "PASS", "certified": False, "error_count": 0, "unconnected_nets": 0,
          "unhandled": [], "router_text_check_ok": True}


def test_a_clean_input_floor_is_not_labelled(project, tmp_path):  # noqa: F811
    report, _ = make_run(project, tmp_path, setup={"input_floor": _CLEAN})
    assert report["input_fail_floor"] is False


def test_unhandled_copper_text_labels_the_floor_even_when_it_grades_clean(project, tmp_path):  # noqa: F811
    floor = {**_CLEAN, "unhandled": [{"kind": "gr_text_box"}], "router_text_check_ok": False}
    report, _ = make_run(project, tmp_path, setup={"input_floor": floor})
    assert report["input_fail_floor"] is True
