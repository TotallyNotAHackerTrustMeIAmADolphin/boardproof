"""An unexpected exception in a tool answers with its type and message, not only the tool name (issue 586).

The MCP library answers every exception that is no ``ToolError``, ``ResourceError`` or ``MCPError`` with
``Error executing tool <name>`` and keeps the original in ``__cause__``. ``install`` wraps the server's
``call_tool`` once, for every tool (the seam ``argument_hints`` uses), and rewrites that text only: the
error stays an ``UnexpectedToolError`` with the same cause, so the call stays an error result and the
library still logs the traceback, which is never part of the answer. Everything else passes unchanged.

The answer always says that the files were not checked, for a read-only tool as well: this place cannot
know what the tool wrote before it failed. A tool that knows says so in its own refusal or message.

The message may hold a path. It goes to the local client only, as the paths in refusals do; the usage
log takes nothing from it (``usage_log.outcome_of`` records ``error``).
"""

from __future__ import annotations

import os
from typing import Any

from mcp.server.mcpserver.exceptions import UnexpectedToolError

PACKAGE_DIR = os.path.dirname(__file__)
MAX_MESSAGE = 1000
MAX_TYPE = 100

_NOT_CHECKED = (
    "This is no result and no verdict. The state of the files was not checked after the failure: "
    "if the tool writes files, look at them before you call it again."
)
_MIXED_CODE = (
    "The server may run a mix of old and new code, for example after an update of its checkout. "
    "Reconnect the server in the client, then try again."
)


def _message(exc: BaseException) -> str:
    try:
        text = str(exc)
    except Exception:  # noqa: BLE001 - an exception that cannot be printed still gets an answer
        return " (its message could not be read)."
    if not text.strip():
        return " (no message)."
    cut = f" [cut: the first {MAX_MESSAGE} of {len(text)} characters]" if len(text) > MAX_MESSAGE else ""
    # A lone surrogate (a file name that is not valid UTF-8) cannot be sent as JSON.
    return ": " + text[:MAX_MESSAGE].encode("utf-8", "replace").decode("utf-8") + cut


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
    lines = [f"Error executing tool {name}: {type(exc).__name__[:MAX_TYPE]}{_message(exc)}", _NOT_CHECKED]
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

    mcp.call_tool = call_tool
