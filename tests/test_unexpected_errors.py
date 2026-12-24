"""An unexpected exception in a tool answers with its type and message (issue 586).

The MCP library answers a crash with ``Error executing tool <name>`` alone. One wrapper in
``build_server`` (``unexpected_errors.install``) adds what happened; refusals, ``ToolError`` and the
answers for a missing argument stay as they are. ``tests/test_supervisor.py`` holds the same through
real server processes.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver.exceptions import UnexpectedToolError

from boardproof import unexpected_errors, usage_log
from boardproof.server import build_server
from tests.test_argument_hints import _call, _text

NOT_CHECKED = "The state of the files was not checked after the failure"
MIX = "a mix of old and new code"


def _raising(exc_or_fn, name="crash"):
    """The real server with one more tool, which raises."""
    server = build_server()

    def crash() -> dict:
        if isinstance(exc_or_fn, BaseException):
            raise exc_or_fn
        return exc_or_fn()

    server.add_tool(crash, name=name, description="Raises.")
    return server


def test_an_async_tool_is_covered_too():
    server = build_server()

    async def crash() -> dict:
        raise KeyError("U1")

    server.add_tool(crash, name="crash", description="Raises.")
    assert "Error executing tool crash: KeyError: 'U1'" in _text(_call(server, "crash", {}))


class _Unprintable(Exception):
    def __str__(self) -> str:
        raise ValueError("no text")


@pytest.mark.parametrize("exc, shown", [
    (_Unprintable(), "_Unprintable (its message could not be read)."),
])
def test_an_odd_exception_still_gets_an_answer(exc, shown):
    text = _text(_call(_raising(exc), "crash", {}))
    assert shown in text and NOT_CHECKED in text and len(text) < 1000


def _missing_attribute():
    from boardproof import write_layer

    return write_layer.a_name_only_newer_code_has()


@pytest.mark.parametrize("fn, kind", [(_missing_attribute, "AttributeError")])
def test_a_missing_name_raised_in_boardproof_hints_at_mixed_code(fn, kind, monkeypatch):
    here = _text(_call(_raising(fn), "crash", {}))
    assert kind in here and MIX not in here  # raised in this test file, which is not the package
    monkeypatch.setattr(unexpected_errors, "PACKAGE_DIR", unexpected_errors.os.path.dirname(__file__))
    inside = _text(_call(_raising(fn), "crash", {}))
    assert MIX in inside and "Reconnect the server in the client" in inside


def test_a_crash_without_a_cause_keeps_the_library_text():
    async def call_tool(name, arguments):
        raise UnexpectedToolError("bare")

    server = SimpleNamespace(call_tool=call_tool)
    unexpected_errors.install(server)
    with pytest.raises(UnexpectedToolError, match="^bare$"):
        asyncio.run(server.call_tool("crash", {}))


def test_the_exception_text_never_reaches_the_usage_log(tmp_path, monkeypatch):
    log = tmp_path / "usage.jsonl"
    monkeypatch.setenv(usage_log.ENV_VAR, str(log))
    text = _text(_call(_raising(FileNotFoundError(2, "No such file", "/secret-dir/board.kicad_pcb")), "crash", {}))
    assert "/secret-dir/board.kicad_pcb" in text  # the local client may see the path
    line = json.loads(log.read_text(encoding="utf-8"))
    assert line["tool"] == "crash" and line["outcome"] == "error"
    assert "secret" not in log.read_text(encoding="utf-8") and "FileNotFoundError" not in log.read_text(encoding="utf-8")
