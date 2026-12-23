"""An unexpected exception in a tool answers with its type and message (issue 586).

The MCP library answers a crash with ``Error executing tool <name>`` alone. One wrapper in
``build_server`` (``unexpected_errors.install``) adds what happened; refusals, ``ToolError`` and the
answers for a missing argument stay as they are. ``tests/test_supervisor.py`` holds the same through
real server processes.
"""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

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


def test_a_crash_answers_with_the_tool_the_type_and_the_message():
    result = _call(_raising(RuntimeError("the frobnicator jammed")), "crash", {})
    text = _text(result)
    assert result.is_error
    assert text.startswith("Error executing tool crash: RuntimeError: the frobnicator jammed")
    assert NOT_CHECKED in text
    assert "no result and no verdict" in text
    assert "nothing was written" not in text.lower()
    assert MIX not in text


def test_a_crash_carries_what_a_tool_error_carries_and_is_logged_as_an_error():
    crash = _call(_raising(RuntimeError('{"verdict": "PASS"}')), "crash", {})
    refusal = _call(_raising(ToolError("no")), "crash", {})
    assert refusal.is_error and crash.structured_content == refusal.structured_content
    assert [part.type for part in crash.content] == [part.type for part in refusal.content]
    assert usage_log.outcome_of(crash) == "error"


def test_an_async_tool_is_covered_too():
    server = build_server()

    async def crash() -> dict:
        raise KeyError("U1")

    server.add_tool(crash, name="crash", description="Raises.")
    assert "Error executing tool crash: KeyError: 'U1'" in _text(_call(server, "crash", {}))


def test_a_very_long_message_is_cut_and_says_so():
    text = _text(_call(_raising(RuntimeError("x" * 500_000)), "crash", {}))
    limit = unexpected_errors.MAX_MESSAGE
    assert "x" * limit in text and "x" * (limit + 1) not in text
    assert f"[cut: the first {limit} of 500000 characters]" in text
    assert NOT_CHECKED in text
    assert len(text) < limit + 600


def test_a_message_at_the_limit_is_not_cut():
    text = _text(_call(_raising(RuntimeError("x" * unexpected_errors.MAX_MESSAGE)), "crash", {}))
    assert "[cut" not in text


class _Unprintable(Exception):
    def __str__(self) -> str:
        raise ValueError("no text")


@pytest.mark.parametrize("exc, shown", [
    (RuntimeError(), "RuntimeError (no message)."),
    (_Unprintable(), "_Unprintable (its message could not be read)."),
    (type("T" * 5000, (Exception,), {})("m"), "T" * unexpected_errors.MAX_TYPE + ": m"),
])
def test_an_odd_exception_still_gets_an_answer(exc, shown):
    text = _text(_call(_raising(exc), "crash", {}))
    assert shown in text and NOT_CHECKED in text and len(text) < 1000


def test_a_lone_surrogate_in_the_message_does_not_lose_the_answer():
    # A file name that is not valid UTF-8 reaches Python as a lone surrogate, which JSON cannot carry.
    logging.disable(logging.CRITICAL)  # else the captured log holds it and pytest-xdist cannot send its report
    try:
        text = _text(_call(_raising(RuntimeError("bad name \udcff.kicad_sch")), "crash", {}))
    finally:
        logging.disable(logging.NOTSET)
    assert "bad name ?.kicad_sch" in text and text.encode("utf-8")


def _missing_attribute():
    from boardproof import write_layer

    return write_layer.a_name_only_newer_code_has()


def _missing_import():
    from boardproof.write_layer import a_name_only_newer_code_has

    return a_name_only_newer_code_has


@pytest.mark.parametrize("fn, kind", [(_missing_attribute, "AttributeError"), (_missing_import, "ImportError")])
def test_a_missing_name_raised_in_boardproof_hints_at_mixed_code(fn, kind, monkeypatch):
    here = _text(_call(_raising(fn), "crash", {}))
    assert kind in here and MIX not in here  # raised in this test file, which is not the package
    monkeypatch.setattr(unexpected_errors, "PACKAGE_DIR", unexpected_errors.os.path.dirname(__file__))
    inside = _text(_call(_raising(fn), "crash", {}))
    assert MIX in inside and "Reconnect the server in the client" in inside


def test_a_missing_name_raised_in_a_library_gets_no_hint(monkeypatch):
    monkeypatch.setattr(unexpected_errors, "PACKAGE_DIR", unexpected_errors.os.path.dirname(__file__))
    # the tool is inside the package, the frame that raised is not
    text = _text(_call(_raising(lambda: json.dumps({}, cls=object)), "crash", {}))
    assert "TypeError" in text and MIX not in text
    text = _text(_call(_raising(lambda: json.loads.__globals__["load"](object())), "crash", {}))
    assert "AttributeError" in text and MIX not in text


def test_a_directory_whose_name_only_starts_like_the_package_is_not_the_package(monkeypatch):
    here = unexpected_errors.os.path.dirname(__file__)
    monkeypatch.setattr(unexpected_errors, "PACKAGE_DIR", here[:-1])  # .../test, while this file is in .../tests
    text = _text(_call(_raising(_missing_attribute), "crash", {}))
    assert "AttributeError" in text and MIX not in text


def test_a_crash_without_a_cause_keeps_the_library_text():
    async def call_tool(name, arguments):
        raise UnexpectedToolError("bare")

    server = SimpleNamespace(call_tool=call_tool)
    unexpected_errors.install(server)
    with pytest.raises(UnexpectedToolError, match="^bare$"):
        asyncio.run(server.call_tool("crash", {}))


def test_other_types_raised_in_boardproof_get_no_hint(monkeypatch):
    monkeypatch.setattr(unexpected_errors, "PACKAGE_DIR", unexpected_errors.os.path.dirname(__file__))
    assert MIX not in _text(_call(_raising(ValueError("v")), "crash", {}))


def test_the_traceback_stays_in_the_log(caplog):
    with caplog.at_level(logging.ERROR):
        text = _text(_call(_raising(RuntimeError("the frobnicator jammed")), "crash", {}))
    assert "Traceback" not in text and __file__ not in text
    logged = [r for r in caplog.records if r.exc_info and "crash" in r.getMessage()]
    assert len(logged) == 1 and logged[0].levelno == logging.ERROR
    assert isinstance(logged[0].exc_info[1].__cause__, RuntimeError)
    assert __file__ in caplog.text


def test_a_tool_error_an_unknown_tool_and_a_missing_argument_stay_as_they_are():
    assert _text(_call(_raising(ToolError("not today")), "crash", {})) == "Error executing tool crash: not today"
    unknown = _text(_call(build_server(), "no_such_tool", {}))
    missing = _text(_call(build_server(), "load_toolset", {}))
    assert "no_such_tool" in unknown and NOT_CHECKED not in unknown
    assert "missing required field `name`" in missing and NOT_CHECKED not in missing


def test_a_returned_refusal_stays_as_it_is():
    result = _call(_raising(lambda: {"ok": False, "code": "refused"}), "crash", {})
    assert not result.is_error and NOT_CHECKED not in _text(result)


def test_the_exception_text_never_reaches_the_usage_log(tmp_path, monkeypatch):
    log = tmp_path / "usage.jsonl"
    monkeypatch.setenv(usage_log.ENV_VAR, str(log))
    text = _text(_call(_raising(FileNotFoundError(2, "No such file", "/secret-dir/board.kicad_pcb")), "crash", {}))
    assert "/secret-dir/board.kicad_pcb" in text  # the local client may see the path
    line = json.loads(log.read_text(encoding="utf-8"))
    assert line["tool"] == "crash" and line["outcome"] == "error"
    assert "secret" not in log.read_text(encoding="utf-8") and "FileNotFoundError" not in log.read_text(encoding="utf-8")
