"""Build ticket 109, limit 4 of the owner's decision (ticket 108): a necked result is counted and
labelled "PASS (necked)", never a plain PASS; a plain PASS stays plain.

The runner reads the shared under-width check's verdicts (``rung_backends.classify_necks``) from the
attempt's facts. An item without a ``neck_verdict`` is a policy hit like before protocol 6.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import autonomy_run, rung_runner, write_layer

from test_rung_runner import make_run as _make_run

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def workspace(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_prl"):
        shutil.copy(FIXTURES / f"krt_stress_congestion{suffix}", src)
    return src


def make_run(workspace, tmp_path, **kw):
    return _make_run(workspace, tmp_path, board=workspace / "krt_stress_congestion.kicad_pcb",
                     rule_files=[workspace / "krt_stress_congestion.kicad_pro"], **kw)


NECKED = {"net": "+3V3", "kind": "track", "dimension": "width", "delivered_mm": 0.15, "required_mm": 0.4,
          "neck_verdict": "necked", "neck_reason": "forced_neck", "neck_pad": "U1.4", "length_mm": 0.6972,
          "neck_distance_mm": 0.3, "start": [151.55, 107.9], "end": [150.8528, 107.9]}
FAILED = {**NECKED, "neck_verdict": "fail", "neck_reason": "neck_longer_than_bound", "delivered_mm": 0.127}


def _backend_with(facts):
    def backend(board, params, timeout_s, log):
        return {"status": "ok", "cause": None, "facts": facts}

    return backend


def test_a_necked_item_next_to_a_failing_item_is_still_a_fail(workspace, tmp_path):
    report, _ = make_run(workspace, tmp_path, backend=_backend_with(
        {"delivered_below_requested": [NECKED, FAILED]}))
    attempt = report["attempts"][0]
    assert (attempt["status"], attempt["cause"]) == ("FAIL", "delivered-below-requested")
    assert attempt["status_label"] == "FAIL"
    assert report["attempts_passed"] == 0 and report["autonomous_pass"] is False
    assert report["autonomous_pass_label"] is None


def test_an_item_without_a_verdict_is_a_policy_hit_as_before(workspace, tmp_path):
    bare = {k: v for k, v in NECKED.items() if not k.startswith("neck")}
    report, _ = make_run(workspace, tmp_path, backend=_backend_with({"delivered_below_requested": [bare]}))
    assert report["attempts"][0]["status"] == "FAIL"


def test_a_krt_strict_sizes_violation_is_not_forgiven_by_a_neck(workspace, tmp_path):
    report, _ = make_run(workspace, tmp_path, backend=_backend_with(
        {"delivered_below_requested": [NECKED], "strict_sizes_violated": True}))
    assert report["attempts"][0]["status"] == "FAIL"


def test_the_best_attempt_prefers_a_plain_pass_over_a_necked_one():
    gate = {"unconnected": [], "violations": []}
    ran = [{"index": 0, "status": "PASS", "necked_count": 3, "gate": gate},
           {"index": 1, "status": "PASS", "necked_count": 0, "gate": gate}]
    assert rung_runner._best_attempt(ran) == 1
    assert rung_runner._best_attempt([ran[0]]) == 0


def test_the_autonomy_run_summary_carries_the_label(workspace, tmp_path):
    report, _ = make_run(workspace, tmp_path, backend=_backend_with({"delivered_below_requested": [NECKED]}))
    summary = autonomy_run._summary({"status": "DONE", "report": report,
                                     "result": {"summary": "x"}}, 2, "krt")
    assert summary["autonomous_pass_label"] == "PASS (necked)" and summary["autonomous_pass_necked"] is True
    assert summary["attempt_status_labels"][0] == "PASS (necked)"
    line = autonomy_run._under_width_line(NECKED)
    assert "forced neck at U1.4" in line
    assert "forced neck" not in autonomy_run._under_width_line(FAILED)  # a fail line is unchanged


# --- end to end through the shared check, on the rung-1 board ------------------------------------

PASS_GATE = {"verdict": "PASS", "unconnected": [], "violations": [], "warnings": [],
             "unstable": False, "incomplete_reasons": []}


def _router_adding(segments):
    def backend(board, params, timeout_s, log):
        root = write_layer.load(board)
        for (sx, sy), (ex, ey), width in segments:
            root.children.append(parse_string(
                f'(segment (start {sx} {sy}) (end {ex} {ey}) (width {width}) (layer "F.Cu") (net 1) '
                f'(uuid "00000000-0000-4000-8000-{len(root.children):012d}"))'))
        write_layer.save(root, board)
        return {"status": "ok", "cause": None, "facts": {}}

    return backend


def test_the_cli_summary_never_shows_a_necked_pass_as_a_plain_pass(workspace, tmp_path):
    """Review FOLLOW-UP C: a consumer reading only the status list or the passed counts sees the difference."""
    report, _ = make_run(workspace, tmp_path, backend=_backend_with({"delivered_below_requested": [NECKED]}))
    outcome = {"status": "RAN", "report": report,
               "result": {"summary": "x"}}
    summary = autonomy_run._summary(outcome, "fixture", "krt")
    assert set(summary["attempt_statuses"]) == {"PASS (necked)"}
    assert "PASS" not in summary["attempt_statuses"]
    n = summary["attempts_passed"]
    assert n >= 1 and (summary["attempts_passed_necked"], summary["attempts_passed_plain"]) == (n, 0)
