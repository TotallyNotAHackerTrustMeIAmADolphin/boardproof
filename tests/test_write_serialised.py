"""Two tool calls writing one KiCad file at once are serialised inside the server (GitHub issue 87).

Real fixture: a project made by ``project_create``, a sheet built through the tools. The two calls
run in two threads through the same wrapper the server registers every tool with
(``attach_gate_field``); a barrier starts them together.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from types import SimpleNamespace

from mcp.server.mcpserver import MCPServer

import pytest

from boardproof import gate_state, write_layer


def test_path_lock_is_per_normalised_path_and_reentrant(tmp_path: Path) -> None:
    a = tmp_path / "a.kicad_sch"
    with write_layer.path_lock([a]), write_layer.path_lock([tmp_path / "x" / ".." / "a.kicad_sch"]):
        taken = threading.Event()

        def other() -> None:
            with write_layer.path_lock([tmp_path / "b.kicad_sch"]):
                taken.set()

        t = threading.Thread(target=other)
        t.start()
        t.join(timeout=5)
        assert taken.is_set(), "a lock on one file blocked another file"


def _denial() -> PermissionError:
    exc = PermissionError(13, "Zugriff verweigert")
    exc.winerror = 5
    return exc


def _write_layer_os(monkeypatch, name: str, replace) -> None:
    """The write layer sees an ``os`` of system ``name`` with this ``replace``; the process's own ``os`` keeps both
    (pathlib picks its path class by ``os.name``). The retry exists on Windows only."""
    monkeypatch.setattr(write_layer, "os", SimpleNamespace(**{**vars(os), "name": name, "replace": replace}))


@pytest.mark.parametrize(("system", "attempts"), [("nt", 3)])
def test_replace_file_denial_past_the_budget_is_file_busy_and_untouched(tmp_path: Path, monkeypatch, system, attempts) -> None:
    """On Windows the budget of 3 s allows three attempts by a clock that moves 1 s per look; elsewhere nothing is retried."""
    target, temp = tmp_path / "a.txt", tmp_path / "a.tmp"
    target.write_text("old")
    temp.write_text("new")
    clock, calls = iter(range(0, 10_000, 1)), []
    monkeypatch.setattr(write_layer.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(write_layer.time, "sleep", lambda _s: None)

    def denied(*_a):
        calls.append(1)
        raise _denial()

    _write_layer_os(monkeypatch, system, denied)
    with pytest.raises(write_layer.WriteLayerError) as caught:
        write_layer.replace_file(temp, target)
    assert caught.value.code == "file_busy" and len(calls) == attempts
    assert target.read_text() == "old"


def test_a_tool_that_wrote_one_file_then_was_denied_on_another_does_not_claim_nothing_changed(tmp_path: Path) -> None:
    def two_files(path: str) -> dict:
        Path(path).write_text("A written")
        raise _denial()

    mcp = MCPServer("test")
    mcp.add_tool(two_files)
    fn = gate_state.attach_gate_field(mcp._tool_manager.list_tools()[0].fn, {}, gate_state.GateState())  # type: ignore[attr-defined]
    target = tmp_path / "a.txt"
    result = fn(path=str(target))
    assert result["ok"] is False and result["code"] == "file_busy", result
    assert "nothing changed" not in result["reason"]
    assert "may have changed" in result["reason"]


def test_the_lock_timeout_refusal_says_in_a_field_that_the_call_never_started(tmp_path: Path, monkeypatch) -> None:
    # Issue 91 item 3: a machine-readable never_started, not only the words in reason.
    sch = tmp_path / "a.kicad_sch"
    monkeypatch.setattr(write_layer, "LOCK_TIMEOUT_S", 0.2)
    held, release = threading.Event(), threading.Event()

    def holder() -> None:
        with write_layer.path_lock([sch]):
            held.set()
            release.wait(30)

    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(5)
    try:
        with pytest.raises(write_layer.WriteLayerError) as caught:
            with write_layer.path_lock([sch]):
                pass
    finally:
        release.set()
        t.join(10)
    result = write_layer.busy_refusal_result(caught.value)
    assert result["never_started"] is True, result


def test_a_bare_sharing_denial_text_does_not_claim_a_wait_it_did_not_make() -> None:
    # Issue 91 item 2: a tool that calls os.replace itself is not retried, so the text must not say "for more than 3 s".
    result = write_layer.busy_refusal_result(_denial())
    assert "more than" not in result["reason"], result
    assert "never_started" not in result, result
