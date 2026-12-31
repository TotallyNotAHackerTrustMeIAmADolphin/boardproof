"""scripts/compare_answers.py (ticket 877): what it counts as the same answer."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

_SPEC = importlib.util.spec_from_file_location("compare_answers", Path(__file__).parents[1] / "scripts" / "compare_answers.py")
compare = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(compare)


def test_only_what_both_old_runs_give_alike_counts() -> None:
    old = {"status": "findings", "rows": [1, 2], "time": 3}
    assert compare.differences(old, {**old, "time": 4}, {**old, "time": 9}) == ([], ["$.time"])
    assert compare.differences(old, {**old, "time": 4}, {**old, "time": 9, "rows": [2, 1]})[0] == ["$.rows"]
    assert compare.differences(old, {**old, "time": 4}, {"status": "findings", "rows": [1, 2]})[0] == ["$ (keys)"]


def test_same_is_said_only_for_three_identical_texts(tmp_path: Path, monkeypatch, capsys) -> None:
    given = {"a": ("1", "1", "1"), "b": (None, None, "1"), "c": ("1", "1", "2"), "d": ('{"a": 1}', '{"b": 1}', '{"zz": 9}'),
             "e": ("1", "1", "1")}

    def run(_side, label, job, _boards, args, _code) -> bool:
        text = given[job[0]][("old1", "old2", "new").index(label)]
        if text is not None:
            (args.work / label / f"{job[0]}__{job[1]}.json").write_text(text, encoding="utf-8")
        return job[0] == "e"

    monkeypatch.setattr(compare, "_run", run)
    code_of = {"boardproof": "p", "commit": "c", "uncommitted": False}
    monkeypatch.setattr(compare, "_identity", lambda _side: dict(code_of))
    monkeypatch.setattr(compare, "_demo_boards", lambda: dict.fromkeys(given))
    for boards, code in (("a", 0), ("a,b", 2), ("a,d", 2), ("a,b,c,d", 1), ("e", 2)):
        assert compare.main([".", ".", str(tmp_path / boards), "--boards", boards, "--answers", "pads"]) == code
    out = capsys.readouterr().out
    assert "NOT COMPARED" in out and "UNSTABLE" in out
    for codes in ([code_of, code_of, {**code_of, "commit": "d"}, code_of], [{**code_of, "uncommitted": True}] * 2):
        seen = iter(codes)  # the new side committed during the run; then a side with uncommitted changes
        monkeypatch.setattr(compare, "_identity", lambda _side, seen=seen: dict(next(seen)))
        try:
            assert compare.main([".", ".", str(tmp_path / str(len(codes))), "--boards", "a", "--answers", "pads"]) == 2
        except SystemExit as refused:
            assert refused.code == 2
    monkeypatch.setattr(compare, "_identity", lambda _side: dict(code_of))
    monkeypatch.setattr(compare, "_demo_boards", dict)
    with pytest.raises(SystemExit):
        compare.main([".", ".", str(tmp_path / "none"), "--answers", "pads"])


def test_a_side_whose_code_is_not_named_is_refused(tmp_path: Path, monkeypatch) -> None:
    config = f"[core]\n\texcludesFile = {(tmp_path / 'no-ignore-file').as_posix()}\n"  # nor a user's ignore file
    (tmp_path / "gitconfig").write_text(config, encoding="utf-8")  # not the machine's git configuration
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    side = tmp_path.resolve() / "side"
    (side / "src" / "boardproof").mkdir(parents=True)
    with pytest.raises(SystemExit, match="holds no src"):
        compare._identity(tmp_path / "nowhere")
    package = side / "src" / "boardproof" / "__init__.py"
    package.write_text("", encoding="utf-8")
    compare._git(side, "init", "-q")
    compare._git(side, "add", "src")
    compare._git(side, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "t")
    package.write_text("x = 1", encoding="utf-8")
    assert compare._identity(side)["uncommitted"] is True
    inner = side / "inner"
    (inner / "src" / "boardproof").mkdir(parents=True)
    (inner / "src" / "boardproof" / "__init__.py").write_text("", encoding="utf-8")
    with pytest.raises(SystemExit, match="not the top"):
        compare._identity(inner)
    assert compare.main([str(tmp_path / "nowhere"), str(side), str(tmp_path / "refused"), "--answers", "tool_list"]) == 2
    compare._git(side, "add", "src")
    compare._git(side, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "t")
    code = compare._identity(side)
    assert code["boardproof"] == str(package) and len(code["commit"]) == 40

    # a worker that imported other code than its side's does not count
    def other(command, **_kw):
        out = Path(command[command.index("--worker") + 3])
        out.write_text("1", encoding="utf-8")
        out.with_suffix(".ran").write_text(json.dumps({**code, "commit": "0" * 40}), encoding="utf-8")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(compare.subprocess, "run", other)
    (tmp_path / "work" / "new").mkdir(parents=True)
    compare._run(side, "new", ("", "tool_list"), {}, SimpleNamespace(work=tmp_path / "work", without_largest=0, timeout=9), code)
    assert not (tmp_path / "work" / "new" / "__tool_list.json").exists()


def test_a_failure_of_the_script_is_no_difference(monkeypatch) -> None:
    def broken(_argv):
        raise ValueError("x")

    monkeypatch.setattr(compare, "_compare", broken)
    assert compare.main([]) == 2


def test_a_question_that_asks_nothing_is_not_answered(tmp_path: Path) -> None:
    pcb = Path(__file__).parent / "fixtures" / "simple_led.kicad_pcb"
    assert compare._without_largest(pcb, 0) is None
    with pytest.raises(SystemExit, match="no net is left"):
        compare._without_largest(pcb, 99)
    with pytest.raises(SystemExit, match="no uneven bundle"):
        compare._answer("pitch", pcb, tmp_path, 0)


def test_the_list_file_of_an_answer_is_part_of_it(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "list.json").write_text('{"rows": [1]}', encoding="utf-8")
    monkeypatch.setattr(compare, "_identity", lambda _checkout: {})
    monkeypatch.setattr(compare, "_answer", lambda *_a: {"full_lists": {"path": str(tmp_path / "list.json")}})
    compare._worker("collisions", "board", str(tmp_path / "out.json"), str(tmp_path), "0")
    assert json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))["list_file"] == {"rows": [1]}
