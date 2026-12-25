"""An unexpected exception in a tool answers with its type and message, not only the tool name (issue 586).

The MCP library answers every exception that is no ``ToolError``, ``ResourceError`` or ``MCPError`` with
``Error executing tool <name>`` and keeps the original in ``__cause__``. ``install`` wraps the server's
``call_tool`` once, for every tool (the seam ``argument_hints`` uses), and rewrites that text only: the
error stays an ``UnexpectedToolError`` with the same cause, so the call stays an error result and the
library still logs the traceback, which is never part of the answer. Everything else passes unchanged.

The answer always says that the files were not checked, for a read-only tool as well: this place cannot
know what the tool wrote before it failed. A tool that knows says so in its own refusal or message.

Issue 647: three errors reached the client with no reason. A lone surrogate (a file name that is not valid
UTF-8) in the text of a deliberate refusal ends the library's stdout writer, and a ``BaseException`` that is
no ``Exception`` (``SystemExit`` from a library) ends its event loop: the whole server, with no answer. So
the text of a ``ToolError`` and the message of an ``MCPError`` are made sendable here (its data too, or
replaced by a note when it still cannot be serialised), an empty one
says that no reason was given, and such an exception is answered like a crash. A cancel,
``KeyboardInterrupt`` and ``GeneratorExit`` pass, also out of a tool that raised one itself, which then still
ends the server. An ``ExceptionGroup`` names only its count, so the answer lists what is inside.

The message may hold a path. It goes to the local client only, as the paths in refusals do; the usage
log takes nothing from it (``usage_log.outcome_of`` records ``error``).
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

from mcp import MCPError
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

PACKAGE_DIR = os.path.dirname(__file__)
MAX_MESSAGE = 1000
MAX_TYPE = 100
MAX_INNER = 5  # errors named from an exception group

_NO_REASON = "(no reason was given)"
_NO_DATA = "(the data could not be sent)"
_PASSED_ON = (asyncio.CancelledError, KeyboardInterrupt, GeneratorExit)

_NOT_CHECKED = (
    "This is no result and no verdict. The state of the files was not checked after the failure: "
    "if the tool writes files, look at them before you call it again."
)
_MIXED_CODE = (
    "The server may run a mix of old and new code, for example after an update of its checkout. "
    "Reconnect the server in the client, then try again."
)


def _sendable(text: str) -> str:
    """``text`` without lone surrogates, which cannot be sent as JSON."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _sendable_data(value: Any) -> Any:
    if isinstance(value, str):
        return _sendable(value)
    if isinstance(value, dict):
        return {_sendable_data(k): _sendable_data(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sendable_data(v) for v in value]
    return value


def _message(exc: BaseException) -> str:
    try:
        text = str(exc)
    except Exception:  # noqa: BLE001 - an exception that cannot be printed still gets an answer
        return " (its message could not be read)."
    if not text.strip():
        return " (no message)."
    cut = f" [cut: the first {MAX_MESSAGE} of {len(text)} characters]" if len(text) > MAX_MESSAGE else ""
    return ": " + _sendable(text[:MAX_MESSAGE]) + cut


def _leaves(exc: BaseException) -> list[BaseException]:
    """The errors inside an exception group, nested groups opened; empty for anything else."""
    if not isinstance(exc, BaseExceptionGroup):
        return []
    return [leaf for inner in exc.exceptions for leaf in (_leaves(inner) or [inner])]


def _raised_in_package(exc: BaseException) -> bool:
    """Whether the innermost frame is a file of this package. By file, not by module name: the
    server's own module runs as ``__main__``."""
    frame = exc.__traceback__
    if frame is None:
        return False
    while frame.tb_next is not None:
        frame = frame.tb_next
    return frame.tb_frame.f_code.co_filename.startswith(PACKAGE_DIR + os.sep)


def answer(name: str, exc: BaseException) -> str:
    """The text for a call of ``name`` that ended with the unexpected ``exc``."""
    lines = [f"Error executing tool {name}: {type(exc).__name__[:MAX_TYPE]}{_message(exc)}"]
    leaves = _leaves(exc)
    lines += [f"Inside it: {type(leaf).__name__[:MAX_TYPE]}{_message(leaf)}" for leaf in leaves[:MAX_INNER]]
    if len(leaves) > MAX_INNER:
        lines.append(f"Inside it: {len(leaves) - MAX_INNER} more, not listed.")
    lines.append(_NOT_CHECKED)
    if isinstance(exc, (AttributeError, ImportError)) and _raised_in_package(exc):
        lines.append(_MIXED_CODE)
    return "\n".join(lines)


def install(mcp: Any) -> None:
    """Wrap ``mcp.call_tool`` so a crash carries ``answer`` (once, for every tool)."""
    original = mcp.call_tool

    async def call_tool(name, arguments, *args, **kwargs):
        try:
            return await original(name, arguments, *args, **kwargs)
        except UnexpectedToolError as exc:
            cause = exc.__cause__
            if cause is None:
                raise
            raise UnexpectedToolError(answer(name, cause)) from cause
        except ToolError as exc:
            text = str(exc)
            clean = _sendable(text)
            if clean.strip() in ("", f"Error executing tool {name}:"):
                clean = f"Error executing tool {name}: {_NO_REASON}"
            if clean == text:
                raise
            raise ToolError(clean) from exc.__cause__
        except _PASSED_ON:
            raise
        except MCPError as exc:
            exc.error.message = _sendable(exc.error.message) if exc.error.message.strip() else _NO_REASON
            if exc.error.data is not None:  # assigning None would add "data": null to the answer
                try:
                    exc.error.data = _sendable_data(exc.error.data)
                    exc.error.model_dump_json(by_alias=True, exclude_unset=True)  # as the stdio writer does
                except Exception:  # noqa: BLE001 - whatever it is, it would end the writer
                    exc.error.data = _NO_DATA
            raise
        except Exception:
            raise
        except BaseException as exc:
            if isinstance(exc, BaseExceptionGroup) and exc.subgroup(_PASSED_ON) is not None:
                raise
            raise UnexpectedToolError(answer(name, exc)) from exc

    mcp.call_tool = call_tool
