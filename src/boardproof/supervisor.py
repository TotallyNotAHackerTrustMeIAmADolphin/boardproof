"""The process the client talks to: it passes stdio lines to a worker and replaces the worker when the source changed.

Python never re-reads a module, so a connected server kept its old code after an update of the
checkout, and only a reconnect in the client helped (issue 564). Now ``python -m boardproof.server``
runs this supervisor, and the server itself is its child (``--worker``).

Before a request other than ``initialize`` and ``server/discover`` is passed on, the package's ``*.py`` files are compared (path, size, mtime) with the
state the worker was started from. On a difference, with no other request running, a new worker is
started, brought to the old one's state (handshake, subscriptions, loaded toolsets) and only then put
in its place; if the source changed again meanwhile, that start is thrown away and repeated. The old
worker is never killed: its stdin is closed and it ends by itself, so a write is not cut off. A change
while it ends (a cancelled call may still be running) leads to another start. If the new code does not
start, or the source keeps changing past the time limit, the worker in place answers and every tool
result says so.

A pending proposal or gate verdict lives in the worker's memory and is gone with it: its
``revision_token`` is refused as unknown and the gate reads NOT_RUN.
"""

from __future__ import annotations

import io
import itertools
import json
import os
import queue
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from mcp.shared.dispatcher import as_request_id, coerce_request_id
from mcp.types import JSONRPCRequest, jsonrpc_message_adapter

from boardproof.toolsets.registry import startup_names

PACKAGE = Path(__file__).resolve().parent
START_TIMEOUT_S = 60
RETRY_S = 10  # how long a start is repeated while the source keeps changing, without the waits for an old worker's end
SUBSCRIPTION_KEY = "io.modelcontextprotocol/subscriptionId"
_OWN_ID = "boardproof-supervisor-"  # starts the ids of the supervisor's own requests to a worker
_LIST_CHANGED = "notifications/tools/list_changed"
_MOVING = "the source is still changing"


class WorkerFailed(Exception):
    """A new worker did not start or did not answer."""


def _source_state() -> frozenset:
    state = set()
    for path in PACKAGE.rglob("*.py"):
        try:
            stat = path.stat()
        except OSError:  # removed since the listing, e.g. by a running git checkout: a difference by its absence
            continue
        state.add((str(path), stat.st_size, stat.st_mtime_ns))
    return frozenset(state)


def _parse(line: bytes) -> dict:
    try:
        msg = json.loads(line)
    except ValueError:
        return {}
    return msg if isinstance(msg, dict) else {}


def _encode(msg: dict) -> bytes:
    return json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"


class _Worker:
    def __init__(self, supervisor: Supervisor) -> None:
        self.source = _source_state()  # read before the start: a later change then shows as a difference
        self.replies: queue.Queue[dict | None] = queue.Queue()
        self.errors: deque[str] = deque(maxlen=20)
        self.own_ids = (f"{_OWN_ID}{n}" for n in itertools.count())
        # UTF-8 mode: kicad_tools reads KiCad files and kicad-cli's output without naming an encoding, and a Windows
        # code page fails on them or misreads them (issue 627). Set here, so no client has to set it.
        self.proc = subprocess.Popen([sys.executable, "-P", "-m", "boardproof.server", "--worker"],
                                     env={**os.environ, "PYTHONUTF8": "1"},
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self._stderr = threading.Thread(target=self._read_errors, daemon=True)
        self._stderr.start()
        threading.Thread(target=self._read, args=(supervisor,), daemon=True).start()

    def _read(self, supervisor: Supervisor) -> None:
        for line in self.proc.stdout:
            supervisor.from_worker(self, line)
        self.replies.put(None)
        supervisor.worker_ended(self)

    def _read_errors(self) -> None:
        for line in self.proc.stderr:
            sys.stderr.buffer.write(line)
            sys.stderr.buffer.flush()
            if line.strip():
                self.errors.append(line.decode("utf-8", "replace").strip())

    def send(self, line: bytes) -> None:
        self.proc.stdin.write(line)
        self.proc.stdin.flush()

    def ask(self, method: str, params: dict) -> dict:
        """The result of one request of the supervisor's own."""
        own_id = next(self.own_ids)
        try:
            self.send(_encode({"jsonrpc": "2.0", "id": own_id, "method": method, "params": params}))
            reply = self.replies.get(timeout=START_TIMEOUT_S)
            while reply is not None and reply["id"] != own_id:  # a late answer to a request that timed out
                reply = self.replies.get(timeout=START_TIMEOUT_S)
        except OSError:
            reply = None
        except queue.Empty:
            raise WorkerFailed(f"no answer to {method} within {START_TIMEOUT_S} s") from None
        if reply is None:
            self._stderr.join(5)
            raise WorkerFailed(self.errors[-1] if self.errors else "it ended without a message")
        if "result" not in reply or reply["result"].get("isError"):
            raise WorkerFailed(f"{method} failed: {reply.get('error') or reply['result'].get('content')}")
        return reply["result"]


class Supervisor:
    def __init__(self) -> None:
        self.lock = threading.Lock()  # guards the client's stdout and ``running``
        self.running: dict[Any, str | None] = {}  # request id -> note for its result
        self.handshake: list[bytes] = []  # initialize and notifications/initialized of a pre-2026 client
        self.subscriptions: dict[Any, bytes] = {}
        self.acknowledged: set = set()
        self.latest: dict[Any, Any] = {}  # as in the SDK a cancel of 7 or "7" ends the latest request with either id
        self.failed: tuple[frozenset, str] | None = None  # the source that did not start, and why
        self.closing = False
        self.worker = _Worker(self)

    # -- worker to client (reader threads)

    def from_worker(self, worker: _Worker, line: bytes) -> None:
        msg = _parse(line)
        if "method" not in msg and str(msg.get("id")).startswith(_OWN_ID):
            worker.replies.put(msg)
            return
        with self.lock:
            if worker is not self.worker:
                return  # not in place yet, or replaced: nothing of it is for the client
            if msg.get("method") == "notifications/subscriptions/acknowledged":
                subscription = msg["params"]["_meta"][SUBSCRIPTION_KEY]
                if subscription in self.acknowledged:
                    return  # the replayed subscription; the client has its acknowledgement
                self.acknowledged.add(subscription)
            elif "method" not in msg and "id" in msg:
                self.subscriptions.pop(msg["id"], None)
                if "error" in msg and self.handshake and msg["id"] == _parse(self.handshake[0])["id"]:
                    self.handshake.clear()  # refused: the client opened with server/discover as well, which won
                note = self.running.pop(msg["id"], None)
                result = msg.get("result")
                if note and isinstance(result, dict) and isinstance(result.get("content"), list):
                    result["content"].append({"type": "text", "text": note})
                    if isinstance(result.get("structuredContent"), dict):  # a client may show the model only this
                        result["structuredContent"]["boardproof_note"] = note
                    line = _encode(msg)
            self._to_client(line)

    def _to_client(self, line: bytes) -> None:
        sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()

    def worker_ended(self, worker: _Worker) -> None:
        if worker is self.worker and not self.closing:
            os._exit(worker.proc.wait() or 1)  # the main thread is blocked on stdin; the client sees a failed server

    # -- client to worker (main thread)

    def from_client(self, line: bytes) -> None:
        try:
            msg = jsonrpc_message_adapter.validate_json(line, by_name=False)
        except ValueError:
            msg = None  # the server ignores such a line and never answers it, so it must not count as running
        method, params = getattr(msg, "method", None), getattr(msg, "params", None) or {}
        if isinstance(msg, JSONRPCRequest):
            self.latest[coerce_request_id(msg.id)] = msg.id
            if method == "subscriptions/listen":
                with self.lock:
                    self.subscriptions[msg.id] = line
                    self.acknowledged.discard(msg.id)
            else:
                if method == "initialize":
                    self.handshake = [line]
                    note = None
                else:
                    # Claude Code gives the server/discover after its subscriptions/listen 3 s. Held for a new worker,
                    # it restarted the server on the legacy handshake (issue 944). The next request gets the new code.
                    note = None if method == "server/discover" else self._refresh(params.get("_meta"))
                with self.lock:
                    self.running[msg.id] = note
        elif method == "notifications/initialized" and self.handshake:
            self.handshake.append(line)
        elif method == "notifications/cancelled" and (cancelled := as_request_id(params.get("requestId"))) is not None:
            cancelled = self.latest.get(coerce_request_id(cancelled))
            with self.lock:  # a cancelled request is never answered
                self.running.pop(cancelled, None)
                self.subscriptions.pop(cancelled, None)
        self.worker.send(line)

    def _refresh(self, meta: dict | None) -> str | None:
        """Put a new worker in place if the source changed; the note for the result when the old one answers."""
        source = _source_state()
        if self.failed and self.failed[0] != source:
            self.failed = None
        if source == self.worker.source:
            return None
        failure = "Boardproof: this answer comes from old code. The source changed, but the new code could not be started"
        if self.failed is None:
            if self.running:
                return ("Boardproof: this answer comes from old code. The source changed while another call is "
                        "running; the next call after it gets the new code.")
            try:
                toolsets = self._call(self.worker, meta, "list_toolsets", {})["structuredContent"]["result"]
            except WorkerFailed as exc:  # says nothing about the new code, e.g. a _meta that every worker refuses
                return (f"Boardproof: this answer comes from old code. The source changed, but the running server did "
                        f"not list its toolsets: {exc}. It is tried again at the next call.")
            deadline = time.monotonic() + RETRY_S
            while True:
                source = _source_state()
                try:
                    deadline += self._replace(meta, toolsets)
                    if _source_state() == self.worker.source:
                        return None
                    reason = _MOVING  # it changed while the old worker ended
                except WorkerFailed as exc:
                    reason = str(exc)
                if reason != _MOVING and _source_state() == source:
                    self.failed = (source, reason)
                    break
                if time.monotonic() > deadline:  # nothing is recorded: a moving source says nothing about any state
                    return f"{failure}: {reason}. It is tried again at the next call."
        return f"{failure}: {self.failed[1]}. It is tried again after the next change of the source."

    @staticmethod
    def _call(worker: _Worker, meta: dict | None, name: str, arguments: dict) -> dict:
        return worker.ask("tools/call", {"name": name, "arguments": arguments, **({"_meta": meta} if meta else {})})

    def _replace(self, meta: dict | None, toolsets: list[dict]) -> float:
        """Put a new worker in place; the seconds spent waiting for the old one to end."""
        new = _Worker(self)
        try:
            if self.handshake:
                new.ask("initialize", _parse(self.handshake[0])["params"])
                for line in self.handshake[1:]:
                    new.send(line)
            for line in self.subscriptions.values():
                new.send(line)
            self._call(new, meta, "list_toolsets", {})
            for toolset in toolsets:
                if toolset["loaded"]:
                    self._call(new, meta, "load_toolset", {"name": toolset["name"]})
                elif toolset["name"] in startup_names() and not toolset.get("unknown"):
                    # The new worker loaded it at its start, but the client had unloaded it.
                    self._call(new, meta, "unload_toolset", {"name": toolset["name"]})
            if _source_state() != new.source:
                raise WorkerFailed(_MOVING)  # it may hold a mixture, as in a running git checkout
        except (WorkerFailed, OSError) as exc:
            new.proc.kill()  # it has served no call
            new.proc.wait()
            raise exc if isinstance(exc, WorkerFailed) else WorkerFailed(str(exc)) from exc
        with self.lock:
            old, self.worker = self.worker, new
        old.proc.stdin.close()
        waiting_since = time.monotonic()
        try:
            old.proc.wait(START_TIMEOUT_S)  # a cancelled call may still be writing
        except subprocess.TimeoutExpired:
            pass  # left to finish by itself, like the server of another session
        waited = time.monotonic() - waiting_since
        with self.lock:
            for subscription in self.subscriptions:
                self._to_client(_encode({"jsonrpc": "2.0", "method": _LIST_CHANGED, "params": {"_meta": {SUBSCRIPTION_KEY: subscription}}}))
            if self.handshake:
                self._to_client(_encode({"jsonrpc": "2.0", "method": _LIST_CHANGED}))
        return waited

    def run(self) -> int:
        # The SDK's stdio_server reads its stdin this way; the lines and characters must be the ones the worker sees.
        for line in io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace"):
            self.from_client(line.encode())
        self.closing = True
        self.worker.proc.stdin.close()
        return self.worker.proc.wait()
