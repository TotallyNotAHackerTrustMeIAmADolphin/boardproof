"""The one way a tool that runs on a worker thread sends an MCP progress notification (issue 865).

A sync tool runs on an AnyIO worker thread, and work it starts may report from further threads that AnyIO did not
start (the gate's parallel DRC runs, issue 402). ``anyio.from_thread.run`` knows the event loop only on the former,
so the loop's token is taken once, on the tool's thread, and passed with every message."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

import anyio.from_thread
import anyio.lowlevel


def sender(ctx: Any) -> Callable[[str], None] | None:
    """A callable that sends one message as a progress notification of ``ctx``'s request, or None without ``ctx``.

    Call this on an AnyIO worker thread; what it returns may be called from any thread. The progress value counts
    the messages sent. The MCP session sends nothing when the client asked for no progress. A failure to send is
    raised: the caller records it."""
    if ctx is None:
        return None
    token = anyio.from_thread.run_sync(anyio.lowlevel.current_token)
    lock = threading.Lock()
    sent = 0

    def send(message: str) -> None:
        nonlocal sent
        with lock:  # the values a client receives only increase
            anyio.from_thread.run(ctx.report_progress, sent, None, message, token=token)
            sent += 1

    return send
