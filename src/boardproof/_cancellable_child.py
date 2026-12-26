"""Run a child-process calculation so an MCP cancel ends it and frees its memory (issue 730)."""

from __future__ import annotations

import json
import queue
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

import anyio

T = TypeVar("T")
POLL_INTERVAL_S = 0.05


def wait_child(
    child: subprocess.Popen[Any],
    *,
    timeout: float | None = None,
    cancel: threading.Event | None = None,
    on_poll: Callable[[], None] | None = None,
) -> tuple[bool, bool]:
    """Wait for ``child`` while watching ``cancel`` and ``timeout``.

    Returns ``(timed_out, cancelled)``. Kills the full process tree on cancel, timeout, or exception.
    """
    from boardproof.routers.kicad_placer_tools import _kill_tree

    deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
    try:
        while True:
            if child.poll() is not None:
                if on_poll is not None:
                    on_poll()
                return False, False
            if cancel is not None and cancel.is_set():
                _kill_tree(child)
                child.wait()
                return False, True
            if on_poll is not None:
                on_poll()
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    _kill_tree(child)
                    child.wait()
                    return True, False
                wait = min(POLL_INTERVAL_S, remaining)
            else:
                wait = POLL_INTERVAL_S
            if cancel is not None:
                cancel.wait(wait)
            else:
                time.sleep(wait)
    except BaseException:
        _kill_tree(child)
        child.wait()
        raise


def parts_progress(parts_file: Path, label: str, progress: Callable[[str], None] | None) -> Callable[[], None] | None:
    """Return a poll callback that reports each completed path line written to ``parts_file``."""
    if progress is None:
        return None
    seen_lines = 0
    seen_paths: set[int] = set()

    def check() -> None:
        nonlocal seen_lines
        if not parts_file.is_file():
            return
        try:
            lines = parts_file.read_text(encoding="utf-8").splitlines(keepends=True)
        except OSError:
            return
        for line in lines[seen_lines:]:
            if not line.endswith("\n"):
                break
            seen_lines += 1
            try:
                part = json.loads(line)
            except ValueError:
                continue
            path_idx = part.get("path")
            if isinstance(path_idx, int) and path_idx not in seen_paths:
                seen_paths.add(path_idx)
                progress(f"{label}: finished path {path_idx + 1}")

    return check


async def run_cancellable(
    fn: Callable[[threading.Event, Callable[[str], None] | None], T],
    ctx: Any = None,
) -> T:
    """Run ``fn(cancel, progress)`` on a daemon thread, forwarding cancel and progress notifications.

    On cancellation, ``cancel`` is set and the coroutine waits (shielded) until ``fn`` finishes
    killing and reaping its child process before re-raising.
    """
    cancel = threading.Event()
    done = threading.Event()
    messages: queue.SimpleQueue[str] = queue.SimpleQueue()
    outcome: list[tuple[bool, Any]] = []
    sent = 0

    def emit(message: str) -> None:
        messages.put(message)

    async def flush_progress() -> None:
        nonlocal sent
        if ctx is None:
            return
        while True:
            try:
                message = messages.get_nowait()
            except queue.Empty:
                break
            try:
                await ctx.report_progress(sent, None, message)
                sent += 1
            except Exception:  # noqa: BLE001 - progress notifications never break a tool call
                pass

    def runner() -> None:
        try:
            outcome.append((True, fn(cancel, emit if ctx is not None else None)))
        except BaseException as exc:  # noqa: BLE001
            outcome.append((False, exc))
        finally:
            done.set()

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    try:
        while not done.is_set():
            await flush_progress()
            await anyio.sleep(POLL_INTERVAL_S)
        await flush_progress()
    except BaseException:
        cancel.set()
        with anyio.CancelScope(shield=True):
            while not done.is_set():
                await anyio.sleep(POLL_INTERVAL_S)
        raise
    ok, value = outcome[0]
    if ok:
        return value
    raise value
