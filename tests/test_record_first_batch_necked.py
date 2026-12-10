"""Issue 29, item 6: the rung-2 batch record carries the necked fields of the runner's report."""

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("record_first_batch", ROOT / "evals" / "rung2" / "record_first_batch.py")
record_first_batch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(record_first_batch)


def _report(**extra):
    base = {"rung": "rung2", "backend": "krt", "protocol_version": "8", "run_dir": "r", "attempts": [],
            "attempts_passed": 2, "attempts_planned": 5, "input_fail_floor": False, "input_floor_reasons": [],
            "unofficial": False, "unofficial_reasons": [], "assisted": False, "autonomous_pass": True,
            "total_wall_s": 1.0, "tool_versions": {}}
    return {**base, **extra}


def test_the_record_carries_the_necked_count_and_the_pass_label():
    rec = record_first_batch.record(
        _report(attempts_passed_necked=2, autonomous_pass_label="PASS (necked)"), {}, None)
    assert rec["attempts_passed_necked"] == 2
    assert rec["autonomous_pass_label"] == "PASS (necked)"


def test_a_report_from_before_protocol_6_records_no_necked_pass():
    rec = record_first_batch.record(_report(), {}, None)
    assert rec["attempts_passed_necked"] == 0
    assert rec["autonomous_pass_label"] is None
