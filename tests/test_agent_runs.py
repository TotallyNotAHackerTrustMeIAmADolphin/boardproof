"""The grading and limit scripts of the agent runs (ticket 741, evals/agent_runs)."""

import importlib.util
import io
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from boardproof import kicad_cli
from tests._fixture_copy import copy_fixture

RUNS = Path(__file__).resolve().parents[1] / "evals" / "agent_runs"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"agent_runs_{name}", RUNS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


grade = _load("grade")
transcript = _load("transcript")


def _copy(tmp_path):
    out = tmp_path / "delivered"
    copy_fixture(grade.INPUT, out)
    return out


def test_input_is_the_pinned_rung_1():
    assert grade.input_pinned()


def test_untouched_project_has_no_design_change(tmp_path):
    assert grade.changed_design(grade.INPUT, _copy(tmp_path)) == ([], [])


@pytest.mark.parametrize("key", ["net_settings", "board"])
def test_changed_rules_in_the_project_file_are_a_violation(tmp_path, key):
    delivered = _copy(tmp_path)
    project = delivered / grade.PROJECT
    data = json.loads(project.read_text(encoding="utf-8"))
    data[key] = {}
    project.write_text(json.dumps(data), encoding="utf-8")
    violations, _ = grade.changed_design(grade.INPUT, delivered)
    assert violations == [f"{grade.PROJECT}: changed keys ['{key}']"]


def test_a_removed_library_table_is_a_violation(tmp_path):
    delivered = _copy(tmp_path)
    (delivered / "sym-lib-table").unlink()
    violations, _ = grade.changed_design(grade.INPUT, delivered)
    assert violations == ["sym-lib-table: added or removed"]


def test_moved_footprint_is_a_violation(tmp_path):
    from boardproof import write_layer

    delivered = _copy(tmp_path)
    root = write_layer.load(delivered / grade.BOARD)
    root.children.remove(next(c for c in root.children if c.name == "footprint"))
    write_layer.save(root, delivered / grade.BOARD)
    violations, _ = grade.changed_design(grade.INPUT, delivered)
    assert violations == ["board: placement changed"]


@pytest.mark.skipif(kicad_cli.find_kicad_cli() is None, reason="kicad-cli not found")
def test_the_untouched_input_does_not_pass(tmp_path):
    result = grade.grade(_copy(tmp_path))
    assert result["result"] == "not passed"
    assert result["verify_board"]["unconnected"]
    assert (result["tracks"], result["vias"]) == (0, 0)


def test_transcript_counts_each_call_once(tmp_path):
    call = {"type": "assistant", "timestamp": "2026-01-01T00:00:00Z", "message": {
        "model": "m", "content": [{"type": "tool_use", "id": "a", "name": "Read", "input": {}}]}}
    done = {"type": "assistant", "timestamp": "2026-01-01T00:02:00Z", "message": {
        "model": "m", "content": [{"type": "text", "text": "done"}]}}
    path = tmp_path / "agent.jsonl"
    task = {"type": "user", "timestamp": "2026-01-01T00:00:00Z", "message": {"content": "task"}}
    path.write_text("".join(json.dumps(e) + "\n" for e in (task, call, call, done)) + '{"half', encoding="utf-8")
    data = transcript.read(path)
    assert [c["tool"] for c in data["calls"]] == ["Read"]
    assert data["last_text"] == "done"
    assert (data["end"] - data["start"]).total_seconds() == 120


def test_a_replayed_message_is_listed_and_does_not_start_the_clock(tmp_path):
    replayed = {"type": "attachment", "timestamp": "2026-01-01T00:00:00Z",
                "attachment": {"type": "queued_command", "prompt": "hint"}}
    task = {"type": "user", "timestamp": "2026-01-01T00:10:00Z", "message": {"content": "task"}}
    done = {"type": "assistant", "timestamp": "2026-01-01T00:12:00Z", "message": {"model": "m", "content": []}}
    path = tmp_path / "agent.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in (replayed, task, done)), encoding="utf-8")
    data = transcript.read(path)
    assert data["injected"] == ["hint"]
    assert (data["end"] - data["start"]).total_seconds() == 120


needs_kicad = pytest.mark.skipif(kicad_cli.find_kicad_cli() is None, reason="kicad-cli not found")


def _board(tmp_path, attempt):
    out = tmp_path / f"attempt-{attempt}"
    copy_fixture(RUNS / "boards" / f"attempt-{attempt}", out)
    return out


@needs_kicad
def test_a_forced_neck_is_labelled_and_an_unforced_undercut_does_not_pass(tmp_path):
    assert grade.grade(_board(tmp_path, 1))["result"] == "PASS (necked)"
    result = grade.grade(_board(tmp_path, 3))
    assert result["result"] == "not passed"
    assert result["why"] == ["2 item(s) below the net class or board minimum"]


@needs_kicad
def test_a_design_change_on_a_passing_board_does_not_pass(tmp_path):
    delivered = _board(tmp_path, 1)
    (delivered / "sym-lib-table").unlink()
    assert grade.grade(delivered)["result"] == "not passed"


@needs_kicad
def test_an_incomplete_width_count_does_not_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(grade.rung_backends, "mark_rule_dependent", lambda *a: (True, ["a rule"]))
    result = grade.grade(_board(tmp_path, 1))
    assert result["why"] == ["under-width count incomplete: ['a rule']"]
    assert result["result"] == "not passed"


def test_added_custom_rules_are_a_violation(tmp_path):
    delivered = _copy(tmp_path)
    (delivered / "rung1_usbc_attiny1616.kicad_dru").touch()
    violations, _ = grade.changed_design(grade.INPUT, delivered)
    assert violations == ["rung1_usbc_attiny1616.kicad_dru: added or removed"]


def test_removed_copper_of_the_input_is_a_violation(tmp_path):
    from boardproof import write_layer

    routed = _board(tmp_path, 1)
    delivered = tmp_path / "delivered"
    copy_fixture(routed, delivered)
    root = write_layer.load(delivered / grade.BOARD)
    root.children.remove(next(c for c in root.children if c.name == "segment"))
    write_layer.save(root, delivered / grade.BOARD)
    assert grade.changed_design(routed, delivered)[0] == ["board: input copper removed or changed"]


def _transcript(tmp_path, calls, age_minutes):
    stamp = (datetime.now(UTC) - timedelta(minutes=age_minutes)).isoformat()
    entries = [{"type": "user", "timestamp": stamp, "message": {"content": "task"}}]
    entries += [{"type": "assistant", "message": {"model": "m", "content": [
        {"type": "tool_use", "id": str(i), "name": "Read", "input": {}}]}} for i in range(calls)]
    path = tmp_path / "agent.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    return path


class _StillRunning(Exception):
    pass


def _no_wait(_seconds):
    raise _StillRunning


@pytest.mark.parametrize(("calls", "age", "stops"), [(150, 59, False), (151, 0, True), (0, 61, True)])
def test_watch_copies_the_folder_at_a_limit_and_not_before(tmp_path, monkeypatch, calls, age, stops):
    monkeypatch.setattr(transcript.time, "sleep", _no_wait)
    work, snapshot = tmp_path / "work", tmp_path / "snapshot"
    work.mkdir()
    (work / "file").touch()
    path = _transcript(tmp_path, calls, age)
    if stops:
        assert transcript.watch(path, work, snapshot).startswith("LIMIT reached")
    else:
        with pytest.raises(_StillRunning):
            transcript.watch(path, work, snapshot)
    assert (snapshot / "file").exists() is stops


def test_clean_removes_machine_paths(tmp_path, monkeypatch):
    user = tmp_path / "user"

    class MadeUpUser(type(Path())):
        """Path whose user directory is a folder of the test: the real one is never asked for."""

        @classmethod
        def home(cls):
            return cls(user)

    monkeypatch.setattr(transcript, "Path", MadeUpUser)
    value = [f"{user}/x", f"{transcript.REPO}/y", "/work/z"]
    assert transcript.clean(value, "/work") == ["<home>/x", "<repo>/y", "<workdir>/z"]


sys.path.append(str(RUNS))  # the script imports its neighbours, as it does when run
series = _load("user_series")


def _graded(verdict="PASS", under=(), tidiness=0):
    return {"verify_board": {"verdict": verdict}, "under_width": list(under), "tidiness": {"findings_count": tidiness}}


def test_the_user_names_a_failing_board_every_time_and_the_rest_once():
    neck = {"net": "+3V3", "delivered_mm": 0.2, "required_mm": 0.4, "neck_verdict": "necked", "neck_pad": "U1.4"}
    thin = {"net": "/VBUS_F", "delivered_mm": 0.3, "required_mm": 0.4, "neck_verdict": "fail"}
    result = _graded("FAIL", [neck, thin], tidiness=3)
    message, kinds = series.feedback(result, 0, set())
    assert kinds == {"not_done", "thin", "neck", "ground", "untidy"}
    assert "/VBUS_F 0.3 mm instead of 0.4 mm" in message and "U1.4" in message
    message, kinds = series.feedback(result, 0, kinds)
    assert kinds == {"not_done", "thin"}


def test_the_user_has_nothing_to_say_about_a_good_board():
    assert series.feedback(_graded(), 2, set()) == ("", set())


def test_the_user_folder_has_the_project_and_the_skills_only(tmp_path):
    folder = tmp_path / "board"
    series.make_project(folder)
    assert (folder / grade.BOARD).is_file()
    assert (folder / ".claude" / "skills" / "kicad-pcb" / "SKILL.md").is_file()
    assert not (folder / "CLAUDE.md").exists()


def test_a_forced_neck_is_not_called_thin_and_one_ground_via_is_weak():
    neck = {"net": "+3V3", "delivered_mm": 0.2, "required_mm": 0.4, "neck_verdict": "necked", "neck_pad": "U1.4"}
    assert series.feedback(_graded(under=[neck]), 2, set())[1] == {"neck"}
    assert series.feedback(_graded(), 1, set())[1] == {"ground"}


def test_only_the_vias_of_the_ground_net_are_counted():
    assert series.ground_via_count(RUNS / "user_series" / "run-3-round-1" / grade.BOARD) == 14


def _made_up_user(user):
    class MadeUpUser(type(Path())):
        @classmethod
        def home(cls):
            return cls(user)

    return MadeUpUser


def _log_that_lost_the_gate(user, session):
    folder = user / ".claude" / "projects" / "p"
    folder.mkdir(parents=True)
    entry = {"attachment": {"type": "deferred_tools_delta",
                            "removedNames": ["mcp__boardproof__verify_board", "mcp__boardproof__add_traces"]}}
    (folder / f"{session}.jsonl").write_text(json.dumps(entry) + "\n", encoding="utf-8")


def test_a_lost_gate_is_counted_in_the_record_of_a_run(tmp_path, monkeypatch):
    user, out = tmp_path / "user", tmp_path / "out"
    out.mkdir()

    class Agent:
        def __init__(self, folder, session, config):
            _log_that_lost_the_gate(user, session)

        def turn(self, message):
            return "done"

        def close(self):
            pass

    monkeypatch.setattr(series, "Path", _made_up_user(user))
    monkeypatch.setattr(series, "Conversation", Agent)
    monkeypatch.setattr(series, "HERE", out)
    monkeypatch.setattr(series, "ground_via_count", lambda board: 2)
    monkeypatch.setattr(series.grade, "grade", lambda folder: {**_graded(), "result": "PASS"})
    monkeypatch.setattr(series.transcript, "read", lambda path: {
        "models": [], "injected": [], "calls": [], "start": datetime.now(UTC), "end": datetime.now(UTC)})
    series.run(9)
    record = json.loads((out / "user_series" / "run-9.json").read_text(encoding="utf-8"))
    assert record["lost_tools"] == 1


def test_an_agent_process_that_ends_without_an_answer_voids_the_run():
    class Dead:
        stdin = io.StringIO()
        stdout = iter([json.dumps({"type": "system"}) + "\n"])

        def kill(self):
            pass

    conversation = series.Conversation.__new__(series.Conversation)
    conversation.process = Dead()
    with pytest.raises(SystemExit, match="without an answer"):
        conversation.turn("hello")
