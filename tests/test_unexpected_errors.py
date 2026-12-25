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
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp import MCPError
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


# Issue 647: errors that reached the client with no reason at all.


def test_a_refusal_with_a_lone_surrogate_can_be_sent():
    # The stdio writer cannot encode a surrogate and dies with it: the whole server, not one call.
    result = _call(_raising(ToolError("no file a\udcff here")), "crash", {})
    # ascii(): a raw surrogate in a failure message cannot cross xdist, and the failure is lost
    assert result.is_error and ascii(_text(result)) == ascii("Error executing tool crash: no file a? here")
    result.model_dump_json()


def test_a_protocol_error_with_a_lone_surrogate_can_be_sent():
    error = MCPError(-32000, "no file a\udcff", {"files": ["b\udcff"]})
    with pytest.raises(MCPError) as caught:
        asyncio.run(_raising(error).call_tool("crash", {}))
    sent = caught.value.error
    assert ascii((sent.code, sent.message, sent.data)) == ascii((-32000, "no file a?", {"files": ["b?"]}))


def _sent(error: MCPError) -> str:
    """What leaves the server for ``error``, serialised as the stdio writer does it."""
    with pytest.raises(MCPError) as caught:
        asyncio.run(_raising(error).call_tool("crash", {}))
    return caught.value.error.model_dump_json(by_alias=True, exclude_unset=True)


_SELF: dict = {}
_SELF["me"] = _SELF


@pytest.mark.parametrize("value", [Path("b\udcff"), OSError("disk full"), _SELF], ids=["path", "exception", "itself"])
def test_protocol_error_data_that_cannot_be_sent_is_replaced_by_a_note(value):
    sent = json.loads(_sent(MCPError(-32000, "m", {"x": value})))
    assert sent == {"code": -32000, "message": "m", "data": "(the data could not be sent)"}


def test_a_protocol_error_without_data_stays_without():
    assert "data" not in json.loads(_sent(MCPError(-32000, "m")))


def test_an_empty_refusal_says_that_no_reason_was_given():
    assert "no reason was given" in _text(_call(_raising(ToolError("")), "crash", {}))


def test_an_empty_protocol_error_says_that_no_reason_was_given():
    with pytest.raises(MCPError) as caught:
        asyncio.run(_raising(MCPError(-32000, "  ")).call_tool("crash", {}))
    assert "no reason was given" in caught.value.error.message


def _through_wrapper(error):
    """The wrapper alone, around a call that raises ``error``."""
    async def original(name, arguments):
        raise error

    mcp = SimpleNamespace(call_tool=original)
    unexpected_errors.install(mcp)
    mcp.call_tool("crash", {}).send(None)


@pytest.mark.parametrize("error", [asyncio.CancelledError(), KeyboardInterrupt(), GeneratorExit(),
                                   BaseExceptionGroup("g", [asyncio.CancelledError()])],
                         ids=["cancel", "interrupt", "generator_exit", "group_with_a_cancel"])
def test_a_cancel_or_an_interrupt_passes_unchanged(error):
    with pytest.raises(BaseException) as caught:
        _through_wrapper(error)
    assert caught.value is error


def test_a_tool_that_exits_the_process_answers_with_its_reason():
    result = _call(_raising(SystemExit("a library gave up")), "crash", {})
    assert result.is_error
    assert _text(result).startswith("Error executing tool crash: SystemExit: a library gave up")
    assert NOT_CHECKED in _text(result)


def test_a_group_names_the_errors_inside_it():
    group = ExceptionGroup("g", [ExceptionGroup("inner", [OSError("disk full")]), KeyError("U1")])
    text = _text(_call(_raising(group), "crash", {}))
    assert "OSError: disk full" in text and "KeyError: 'U1'" in text


def test_a_large_group_names_five_and_counts_the_rest():
    group = ExceptionGroup("g", [KeyError(f"U{n}") for n in range(7)])
    text = _text(_call(_raising(group), "crash", {}))
    assert "KeyError: 'U4'" in text and "KeyError: 'U5'" not in text
    assert "2 more, not listed" in text
