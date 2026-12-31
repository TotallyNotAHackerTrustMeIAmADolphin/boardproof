"""scripts/compare_answers.py (ticket 877): what it counts as the same answer."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location("compare_answers", Path(__file__).parents[1] / "scripts" / "compare_answers.py")
compare = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(compare)


def test_only_what_both_old_runs_give_alike_counts() -> None:
    old = {"status": "findings", "rows": [1, 2], "time": 3}
    assert compare.differences(old, {**old, "time": 4}, {**old, "time": 9}) == ([], ["$.time"])
    assert compare.differences(old, {**old, "time": 4}, {**old, "time": 9, "rows": [2, 1]})[0] == ["$.rows"]
    assert compare.differences(old, {**old, "time": 4}, {"status": "findings", "rows": [1, 2]})[0] == ["$ (keys)"]


def test_an_answer_the_old_side_did_not_give_is_not_the_same(tmp_path: Path, monkeypatch, capsys) -> None:
    given = {"a": {"old1": "1", "old2": "1", "new": "1"}, "b": {"new": "1"}, "c": {"old1": "1", "old2": "1", "new": "2"}}

    def run(_side, label, job, _boards, args) -> None:
        if label in given[job[0]]:
            (args.work / label / f"{job[0]}__{job[1]}.json").write_text(json.dumps(given[job[0]][label]), encoding="utf-8")

    monkeypatch.setattr(compare, "_run", run)
    monkeypatch.setattr(compare, "_demo_boards", lambda: dict.fromkeys(given))
    for boards, code in (("a", 0), ("a,b", 2), ("a,b,c", 1)):
        assert compare.main([".", ".", str(tmp_path / boards), "--boards", boards, "--answers", "pads"]) == code
    assert "NOT COMPARED" in capsys.readouterr().out
