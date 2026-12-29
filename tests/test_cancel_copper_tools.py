"""Issue 730: cancelling a long copper report stops its child process, frees its memory, and never cuts off a write."""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import anyio
import pytest

import boardproof
from boardproof import _cancellable_child, copper_width
from tests import test_copper_width as w
from tests.test_copper_width import seg, smd, via
from tests._fixture_copy import copy_fixture

META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientInfo": {"name": "test-cancel", "version": "0"},
    "io.modelcontextprotocol/clientCapabilities": {},
}

EXTRA_WRITE_TOOL = '''
    @mcp.tool()
    def slow_write(seconds: float, path: str) -> dict:
        """Sleep, then write."""
        import time
        from pathlib import Path
        Path(path + ".started").write_text("started", encoding="utf-8")
        time.sleep(seconds)
        Path(path).write_text("written", encoding="utf-8")
        return {"status": "ok"}

    @mcp.tool()
    def list_toolsets('''


def _descendants(pid: int) -> list[tuple[int, str]]:
    """Return all descendant (pid, cmdline) pairs of ``pid``."""
    procs: dict[int, tuple[int, str]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        p = int(entry.name)
        try:
            stat = (entry / "stat").read_text().split()
            ppid = int(stat[3])
            cmd = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", "replace").strip()
            procs[p] = (ppid, cmd)
        except OSError:
            continue
    found: list[tuple[int, str]] = []
    frontier = [pid]
    while frontier:
        cur = frontier.pop()
        for p, (ppid, cmd) in procs.items():
            if ppid == cur and p != pid:
                found.append((p, cmd))
                frontier.append(p)
    return found


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            state = stat_path.read_text().split()[2]
            if state == "Z":
                return False
        except (OSError, IndexError):
            return False
    return True


class _Client:
    def __init__(self, src: Path) -> None:
        env = {**os.environ, "PYTHONPATH": str(src), "BOARDPROOF_USAGE_LOG": "off"}
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "boardproof.server"],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self.next_id = 0
        self.notifications: list[dict] = []
        self.lines: queue.Queue[bytes | None] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def send(self, method: str, params: dict | None = None, id_: int | None = None, meta: dict | None = None) -> None:
        msg: dict = {
            "jsonrpc": "2.0",
            "method": method,
            "params": {**(params or {}), "_meta": {**META, **(meta or {})}},
        }
        if id_ is not None:
            msg["id"] = id_
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False).encode() + b"\n")
        self.proc.stdin.flush()

    def start(self, method: str, params: dict | None = None, meta: dict | None = None) -> int:
        self.next_id += 1
        self.send(method, params, self.next_id, meta=meta)
        return self.next_id

    def wait_reply(self, id_: int, timeout: float = 60.0) -> dict:
        while True:
            line = self.lines.get(timeout=timeout)
            assert line is not None, "the server ended unexpectedly"
            msg = json.loads(line)
            if "method" not in msg and msg.get("id") == id_:
                return msg
            if "method" in msg:
                self.notifications.append(msg)

    def call(self, name: str, meta: dict | None = None, /, **arguments: object) -> dict:
        return self.wait_reply(self.start("tools/call", {"name": name, "arguments": arguments}, meta=meta))["result"]

    def close(self) -> None:
        for pid, _ in _descendants(self.proc.pid) if os.name != "nt" else []:
            try:
                os.kill(pid, 9)
            except OSError:
                pass
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()


def _synthetic_board(tmp_path: Path, *, complex_board: bool = False) -> Path:
    nodes: list[str] = []
    count = 6 if complex_board else 2
    for i in range(count):
        x = i * 8.0
        nodes.append(smd(f"J{i + 1}", x, 0.0, size=(3.0, 3.0) if complex_board else (1.0, 1.0)))
        if complex_board:
            nodes.append(smd(f"K{i + 1}", x, 20.0, size=(3.0, 3.0)))
            nodes.append(seg((x, 0.0), (x, 20.0), width=2.5, layer="F.Cu"))
            nodes.append(seg((x, 0.0), (x, 20.0), width=2.0, layer="B.Cu"))
            nodes.append(via(x, 0.0, size=1.0, drill=0.4))
            nodes.append(via(x, 20.0, size=1.0, drill=0.4))
        if i > 0:
            px = (i - 1) * 8.0
            nodes.append(seg((px, 0.0), (x, 0.0), width=2.5 if complex_board else 1.0, layer="F.Cu"))
            if complex_board:
                nodes.append(seg((px, 20.0), (x, 20.0), width=2.5, layer="F.Cu"))
                nodes.append(seg((px, 10.0), (x, 10.0), width=2.0, layer="B.Cu"))
                nodes.append(via(x, 10.0, size=1.0, drill=0.4))
    return w.board(tmp_path, *nodes)


@pytest.mark.skipif(os.name == "nt", reason="uses /proc to inspect live child processes")
@pytest.mark.parametrize(
    "tool,make_args,worker_marker",
    [
        (
            "compare_copper_width",
            lambda before, after: {
                "before_pcb_path": str(before),
                "after_pcb_path": str(after),
                "nets": ["VCC"],
                "resolution_mm": 0.005,
                "time_limit_s": 60.0,
            },
            "boardproof._width_compare_worker",
        ),
        (
            "report_copper_width",
            lambda before, _after: {
                "pcb_path": str(before),
                "nets": ["VCC"],
                "resolution_mm": 0.002,
            },
            "boardproof._width_worker",
        ),
        (
            "report_copper_resistance",
            lambda before, _after: {
                "pcb_path": str(before),
                "paths": [{"net": "VCC", "source": ["J1.1"], "sink": ["J6.1"], "current_a": 1.0}],
                "copper_um": 35.0,
                "tolerance_percent": 0.1,
                "time_limit_s": 60.0,
            },
            "boardproof._resistance_worker",
        ),
    ],
)
def test_cancel_stops_copper_child_and_keeps_server_alive(
    tmp_path: Path,
    tool: str,
    make_args,
    worker_marker: str,
) -> None:
    src = Path(boardproof.__file__).resolve().parents[1]
    before = _synthetic_board(tmp_path, complex_board=True)
    after = tmp_path / "after.kicad_pcb"
    shutil.copy2(before, after)

    client = _Client(src)
    try:
        client.call("load_toolset", name="verification")
        worker_pid = next(p for p, cmd in _descendants(client.proc.pid) if "--worker" in cmd)

        req_id = client.start("tools/call", {"name": tool, "arguments": make_args(before, after)})
        child_pid = None
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            kids = _descendants(client.proc.pid)
            hit = next((p for p, cmd in kids if worker_marker in cmd), None)
            if hit is not None:
                child_pid = hit
                break
            time.sleep(0.05)
        assert child_pid is not None, f"{tool} did not start {worker_marker} within 10 s"

        client.send("notifications/cancelled", {"requestId": req_id, "reason": "test"})

        end_deadline = time.monotonic() + 5.0
        while time.monotonic() < end_deadline and _pid_alive(child_pid):
            time.sleep(0.05)
        assert not _pid_alive(child_pid), f"{tool} child process {child_pid} survived cancel past 5 s"
        assert _pid_alive(worker_pid), "server --worker died after cancel"

        reply = client.call("list_toolsets")
        assert not reply.get("isError")
    finally:
        client.close()


def test_cancel_never_cuts_off_a_writing_tool(tmp_path: Path) -> None:
    pkg_src = tmp_path / "src" / "boardproof"
    copy_fixture(Path(boardproof.__file__).parent, pkg_src, ignore=shutil.ignore_patterns("__pycache__"))
    server_py = pkg_src / "server.py"
    text = server_py.read_text(encoding="utf-8")
    target = "    @mcp.tool()\n    def list_toolsets("
    assert target in text
    server_py.write_text(text.replace(target, EXTRA_WRITE_TOOL.lstrip("\n"), 1), encoding="utf-8")

    marker = tmp_path / "output.txt"
    client = _Client(tmp_path / "src")
    try:
        req_id = client.start("tools/call", {"name": "slow_write", "arguments": {"seconds": 1.0, "path": str(marker)}})
        started = tmp_path / "output.txt.started"
        deadline = time.monotonic() + 10.0
        while not started.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert started.is_file(), "slow_write did not start"

        client.send("notifications/cancelled", {"requestId": req_id, "reason": "test"})

        write_deadline = time.monotonic() + 5.0
        while not marker.is_file() and time.monotonic() < write_deadline:
            time.sleep(0.05)
        assert marker.is_file(), "a cancelled request cut off a writing tool before it wrote"
        assert marker.read_text(encoding="utf-8") == "written"

        reply = client.call("list_toolsets")
        assert not reply.get("isError")
    finally:
        client.close()


def test_copper_tools_emit_progress_notifications_when_requested(tmp_path: Path) -> None:
    src = Path(boardproof.__file__).resolve().parents[1]
    before = _synthetic_board(tmp_path, complex_board=False)
    after = tmp_path / "after.kicad_pcb"
    shutil.copy2(before, after)

    client = _Client(src)
    try:
        client.call("load_toolset", name="verification")
        cases = [
            ("compare_copper_width", "tok-cmp", {
                "before_pcb_path": str(before),
                "after_pcb_path": str(after),
                "nets": ["VCC"],
                "resolution_mm": 0.05,
                "time_limit_s": 30.0,
            }),
            ("report_copper_width", "tok-width", {
                "pcb_path": str(before),
                "nets": ["VCC"],
                "resolution_mm": 0.05,
            }),
            ("report_copper_resistance", "tok-res", {
                "pcb_path": str(before),
                "paths": [{"net": "VCC", "source": ["J1.1"], "sink": ["J2.1"], "current_a": 1.0}],
                "copper_um": 35.0,
                "tolerance_percent": 5.0,
                "time_limit_s": 30.0,
            }),
        ]
        for tool, token, args in cases:
            client.notifications.clear()
            result = client.call(tool, {"progressToken": token}, **args)
            assert not result.get("isError"), f"{tool} failed: {result}"
            progress = [
                n for n in client.notifications
                if n.get("method") == "notifications/progress" and n.get("params", {}).get("progressToken") == token
            ]
            assert progress, f"{tool} emitted no notifications/progress for token {token}"
    finally:
        client.close()


def test_run_cancellable_ignores_progress_callback_error() -> None:
    class BrokenContext:
        async def report_progress(self, *_args: object) -> None:
            raise RuntimeError("client rejected progress")

    async def exercise() -> str:
        return await _cancellable_child.run_cancellable(
            lambda _cancel, progress: (progress("hello") if progress else None, "ok")[1],
            BrokenContext(),
        )

    assert anyio.run(exercise) == "ok"


def test_wait_child_kills_the_child_on_cancel() -> None:
    cancel = threading.Event()
    cancel.set()
    # no stdin pipe, so nothing but the kill ends it; its own group, as the tools start their workers
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=os.name != "nt")
    try:
        assert _cancellable_child.wait_child(child, cancel=cancel) == (False, True)
        assert child.poll() is not None
    finally:
        child.kill()
        child.wait()


def test_a_cancel_is_answered_only_after_the_calculation_has_ended() -> None:
    ended = threading.Event()

    def calculate(cancel: threading.Event, _progress: object) -> None:
        cancel.wait(10)
        time.sleep(0.5)  # killing and reaping the child
        ended.set()

    async def exercise() -> bool:
        with anyio.move_on_after(0.2):
            await _cancellable_child.run_cancellable(calculate)
        return ended.is_set()

    assert anyio.run(exercise) is True


def test_parts_progress_reports_each_path_once_and_waits_for_the_whole_line(tmp_path: Path) -> None:
    parts, seen = tmp_path / "parts.jsonl", []
    check = _cancellable_child.parts_progress(parts, "t", seen.append)
    assert check is not None
    check()
    parts.write_text('{"parameters": {}}\n{"path": 0}\n{"path": 1', encoding="utf-8")
    check()
    assert seen == ["t: finished path 1"]
    parts.write_text('{"parameters": {}}\n{"path": 0}\n{"path": 1}\n{"path": 1}\n', encoding="utf-8")
    check()
    assert seen == ["t: finished path 1", "t: finished path 2"]


def test_the_width_worker_gives_the_same_report_as_the_call_in_this_process(tmp_path: Path) -> None:
    pcb = w.board(tmp_path, smd("J1", 100, 80), smd("J2", 120, 80), smd("J3", 110, 90),
                  seg((100, 80), (120, 80), width=2.0), seg((110, 80), (110, 90), width=1.0))
    args = (["VCC"], ["J1.1", "J2.1"], 0.05, True, [{"net": "VCC", "source": ["J1.1"], "sink": ["J2.1"]}])
    here = copper_width.report_copper_width(pcb, *args)
    there = copper_width.report_copper_width(pcb, *args, cancel=threading.Event())
    assert json.loads(json.dumps(here)) == there and there["cuts"]
