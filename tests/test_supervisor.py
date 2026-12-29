"""Issue 564: a running server picks up changed source without a reconnect, on real server processes.

Each test starts ``python -m boardproof.server`` from its own copy of the package, talks to it over
stdio like a client and edits the copy while it runs.
"""

import io
import itertools
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import boardproof
from boardproof import supervisor
from tests._fixture_copy import copy_fixture

META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "0"},
    "io.modelcontextprotocol/clientCapabilities": {},
}
OLD_TEXT = "List available KiCad tool groups"
NEW_TEXT = "NEWCODE lists the tool groups"
# Two extra tools in the copied package: one that runs for a while and then writes, one that dies.
EXTRA_TOOLS = '''
    @mcp.tool()
    def slow_write(seconds: float, path: str) -> dict:
        """Sleep, then write."""
        import time
        open(path + ".started", "w").close()
        time.sleep(seconds)
        open(path, "w").close()
        return {"status": "ok"}

    @mcp.tool()
    def encodings() -> dict:
        """The default encoding here and in a child process."""
        import subprocess
        code = "import os; print(open(os.devnull).encoding)"
        child = subprocess.run([sys.executable, "-c", code], capture_output=True).stdout.decode()
        return {"worker": open(os.devnull).encoding.lower(), "child": child.strip().lower(), "pid": os.getpid()}

    @mcp.tool()
    def die() -> dict:
        """End the process."""
        import os
        os._exit(7)

    @mcp.tool()
    def list_toolsets('''


class Client:
    def __init__(self, src: Path, *args: str, modern: bool = True, **variables: str):
        by_hand = {"PYTHONUTF8": "1"} if "--worker" in args else {}  # the supervisor sets it, a hand-started worker ends without it
        env = {**os.environ, "PYTHONPATH": str(src), "BOARDPROOF_USAGE_LOG": "off", **by_hand, **variables}
        self.proc = subprocess.Popen([sys.executable, "-m", "boardproof.server", *args], env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.modern, self.next_id, self.other = modern, 0, []
        self.lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.proc.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def send(self, method, params=None, id_=None):
        msg = {"jsonrpc": "2.0", "method": method, "params": {**(params or {}), **({"_meta": META} if self.modern else {})}}
        if id_ is not None:
            msg["id"] = id_
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False).encode() + b"\n")
        self.proc.stdin.flush()

    def start(self, method, params=None):
        self.next_id += 1
        self.send(method, params, self.next_id)
        return self.next_id

    def answer_line(self, id_):
        while True:
            line = self.lines.get(timeout=90)
            assert line is not None, "the server ended"
            msg = json.loads(line)
            if "method" not in msg and msg.get("id") == id_:
                return line
            self.other.append(msg)

    def request(self, method, params=None):
        return json.loads(self.answer_line(self.start(method, params)))["result"]

    def call(self, name, /, **arguments):
        return self.request("tools/call", {"name": name, "arguments": arguments})

    def loaded(self):
        result = self.call("list_toolsets")
        return {t["name"] for t in result["structuredContent"]["result"] if t["loaded"]}, result

    def description(self):
        tools = {t["name"]: t for t in self.request("tools/list")["tools"]}
        return tools["list_toolsets"]["description"], set(tools)

    def methods(self):
        return [m["method"] for m in self.other if "method" in m]


@pytest.fixture
def src(tmp_path):
    copy_fixture(Path(boardproof.__file__).parent, tmp_path / "src" / "boardproof", ignore=shutil.ignore_patterns("__pycache__"))
    edit(tmp_path / "src", "    @mcp.tool()\n    def list_toolsets(", EXTRA_TOOLS.lstrip("\n"))
    return tmp_path / "src"


@pytest.fixture
def connect(src):
    clients = []

    def _connect(*args, **kwargs):
        clients.append(Client(src, *args, **kwargs))
        return clients[-1]

    yield _connect
    for client in clients:
        client.proc.stdin.close()
        client.proc.wait(60)


def edit(src: Path, old: str, new: str):
    path = src / "boardproof" / "server.py"
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1
    path.write_text(text.replace(old, new), encoding="utf-8")


def wait_for(client, path: Path):
    while not path.exists():
        assert client.proc.poll() is None
        time.sleep(0.01)


def listen(client):
    client.send("subscriptions/listen", {"notifications": {"toolsListChanged": True}}, "listen:0")


def test_changed_source_answers_the_next_call_with_the_same_toolsets(src, connect):
    client = connect()
    listen(client)
    client.call("load_toolset", name="simulation")
    client.other.clear()
    edit(src, OLD_TEXT, NEW_TEXT)
    loaded, _ = client.loaded()
    assert loaded == {"project", "simulation"}
    description, names = client.description()
    assert description.startswith(NEW_TEXT)
    assert "run_spice_simulation" in names
    changed = [m for m in client.other if m.get("method") == "notifications/tools/list_changed"]
    assert changed and all(m["params"]["_meta"]["io.modelcontextprotocol/subscriptionId"] == "listen:0" for m in changed)
    # the replayed subscription still works, and neither its second acknowledgement nor the old one's end is shown
    client.call("load_toolset", name="library")
    assert client.methods().count("notifications/tools/list_changed") > len(changed)
    assert "notifications/subscriptions/acknowledged" not in client.methods()
    assert all("method" in m for m in client.other)


def test_a_startup_toolset_stays_unloaded_after_a_source_change(src, connect):
    """Issue 724: the new worker loads BOARDPROOF_TOOLSETS itself; what the client unloaded stays unloaded."""
    client = connect(BOARDPROOF_TOOLSETS="simulation,library,nothing")
    assert client.loaded()[0] == {"project", "simulation", "library"}
    client.call("unload_toolset", name="simulation")
    edit(src, OLD_TEXT, NEW_TEXT)
    loaded, result = client.loaded()
    assert loaded == {"project", "library"}
    assert "old code" not in result["content"][-1]["text"]
    description, names = client.description()
    assert description.startswith(NEW_TEXT) and "run_spice_simulation" not in names


def test_handshake_client_gets_the_new_code_too(src, connect):
    client = connect(modern=False)
    client.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}})
    client.send("notifications/initialized")
    client.call("load_toolset", name="simulation")
    edit(src, OLD_TEXT, NEW_TEXT)
    assert client.loaded()[0] == {"project", "simulation"}
    assert client.description()[0].startswith(NEW_TEXT)
    assert "notifications/tools/list_changed" in client.methods()


def test_a_refused_handshake_is_not_replayed(src, connect):
    """Claude Code 2.1 sends both openings at once; the server takes the first and refuses the second."""
    client = connect()
    client.send("server/discover", {}, "probe")
    opening = {"jsonrpc": "2.0", "id": 0, "method": "initialize",
               "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
    client.proc.stdin.write(json.dumps(opening).encode() + b"\n")
    client.proc.stdin.flush()
    assert "error" in json.loads(client.answer_line(0))
    listen(client)
    client.call("load_toolset", name="simulation")
    edit(src, OLD_TEXT, NEW_TEXT)
    loaded, result = client.loaded()
    assert "old code" not in result["content"][-1]["text"], result["content"][-1]["text"]
    assert loaded == {"project", "simulation"}
    assert client.description()[0].startswith(NEW_TEXT)
    assert all("params" in m for m in client.other if m.get("method") == "notifications/tools/list_changed")


def test_code_that_does_not_start_keeps_the_old_worker_and_every_result_says_so(src, connect):
    client = connect()
    client.loaded()
    path = src / "boardproof" / "server.py"
    good = path.read_text(encoding="utf-8")
    path.write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    for _ in range(2):
        loaded, result = client.loaded()
        assert loaded == {"project"}
        assert "old code" in result["content"][-1]["text"] and "boom" in result["content"][-1]["text"]
    path.write_text(good.replace(OLD_TEXT, NEW_TEXT), encoding="utf-8")
    assert "old code" not in client.loaded()[1]["content"][-1]["text"]
    assert client.description()[0].startswith(NEW_TEXT)


def test_the_note_is_in_the_structured_result_as_well(src, connect):
    """A client that gets structuredContent shows the model that and not the content blocks (Claude Code does)."""
    client = connect()
    client.loaded()
    (src / "boardproof" / "server.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    structured = client.loaded()[1]["structuredContent"]
    assert "old code" in structured["boardproof_note"] and "boom" in structured["boardproof_note"]


def test_source_that_changes_while_the_new_worker_starts_is_not_served(src, connect):
    client = connect()
    client.loaded()
    path = src / "boardproof" / "server.py"
    final = path.read_text(encoding="utf-8").replace(OLD_TEXT, NEW_TEXT)
    (src / "final.py").write_text(final, encoding="utf-8")
    # the half-way state goes on to the final one while it is being imported, as in a long git checkout
    edit(src, "from __future__ import annotations\n",
         "from __future__ import annotations\nimport shutil\n"
         f"shutil.copyfile({str(src / 'final.py')!r}, {str(path)!r})\n")
    assert client.description()[0].startswith(NEW_TEXT)  # the first answer after the change


def test_a_running_call_is_finished_by_the_old_worker(src, connect, tmp_path):
    client = connect()
    client.loaded()
    slow = client.start("tools/call", {"name": "slow_write", "arguments": {"seconds": 3, "path": str(tmp_path / "out")}})
    wait_for(client, tmp_path / "out.started")
    edit(src, OLD_TEXT, NEW_TEXT)
    during = client.start("tools/call", {"name": "list_toolsets", "arguments": {}})
    assert "old code" in json.loads(client.answer_line(during))["result"]["content"][-1]["text"]
    assert not (tmp_path / "out").exists()
    assert json.loads(json.loads(client.answer_line(slow))["result"]["content"][0]["text"]) == {"status": "ok"}
    assert client.description()[0].startswith(NEW_TEXT)


def test_a_cancelled_call_still_writing_is_not_cut_off(src, connect, tmp_path):
    client = connect()
    client.loaded()
    slow = client.start("tools/call", {"name": "slow_write", "arguments": {"seconds": 3, "path": str(tmp_path / "out")}})
    wait_for(client, tmp_path / "out.started")
    client.send("notifications/cancelled", {"requestId": slow})
    edit(src, OLD_TEXT, NEW_TEXT)
    assert client.description()[0].startswith(NEW_TEXT)
    assert (tmp_path / "out").exists()  # the old worker had ended, its write done, before the new one answered


def test_source_that_changes_while_a_cancelled_call_is_finished_is_not_missed(src, connect):
    late = src / "boardproof" / "late.py"
    client = connect()
    client.loaded()
    slow = client.start("tools/call", {"name": "slow_write", "arguments": {"seconds": 6, "path": str(late)}})
    wait_for(client, late.with_name("late.py.started"))
    client.send("notifications/cancelled", {"requestId": slow})
    # the first change says whether the second was there at the start; the cancelled call makes the second as it ends
    edit(src, "    @mcp.tool()\n    def slow_write(", "    from pathlib import Path\n"
         "    @mcp.tool(description=str(Path(__file__).with_name('late.py').exists()))\n    def slow_write(")
    tools = {t["name"]: t["description"] for t in client.request("tools/list")["tools"]}
    assert late.exists() and tools["slow_write"] == "True"


# A default encoding that is not UTF-8: the code page on Windows, ASCII elsewhere (issue 627).
OTHER_ENCODING = {"PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0", "LC_ALL": "C"}


def test_every_worker_and_its_children_default_to_utf8(src, connect):
    client = connect(**OTHER_ENCODING)
    first = json.loads(client.call("encodings")["content"][0]["text"])
    edit(src, OLD_TEXT, NEW_TEXT)
    second = json.loads(client.call("encodings")["content"][0]["text"])
    assert first.pop("pid") != second.pop("pid")
    assert first == second == {"worker": "utf-8", "child": "utf-8"}


def test_a_supervisor_from_before_issue_627_keeps_its_worker_and_says_why(src, connect):
    """An update of the checkout reaches a supervisor that is already running and starts workers without UTF-8 mode."""
    path = src / "boardproof" / "supervisor.py"
    text = path.read_text(encoding="utf-8")
    assert text.count('"PYTHONUTF8": "1"') == 1
    path.write_text(text.replace('"PYTHONUTF8": "1"', '"BOARDPROOF_OLD": "1"'), encoding="utf-8")
    edit(src, "    if not _reads_utf8():", "    if False:")
    client = connect(**OTHER_ENCODING)
    assert json.loads(client.call("encodings")["content"][0]["text"])["worker"] != "utf-8"
    edit(src, "    if False:", "    if not _reads_utf8():")
    note = client.call("encodings")["content"][-1]["text"]
    assert "comes from old code" in note and "PYTHONUTF8=1" in note


def test_a_dead_worker_ends_the_server(connect):
    client = connect()
    client.loaded()
    client.start("tools/call", {"name": "die", "arguments": {}})
    assert client.proc.wait(60) == 7


def test_without_a_change_the_lines_are_the_workers_own(connect):
    direct, supervised = connect("--worker"), connect()
    for client in (direct, supervised):
        client.line = client.answer_line(client.start("tools/list"))
        client.echo = client.answer_line(client.start("tools/call", {"name": "load_toolset", "arguments": {"name": "Gerät 電"}}))
        client.refusal = client.answer_line(client.start("tools/call", {"name": "load_toolset", "arguments": {"name": "project", "nmae": "x"}}))
        client.proc.stdin.close()
        assert client.proc.wait(60) == 0
    assert supervised.line == direct.line
    assert supervised.echo == direct.echo
    assert supervised.refusal == direct.refusal  # an unknown argument (issue 645)
    refused = json.loads(direct.refusal)["result"]
    assert refused["isError"] is True and "unknown argument 'nmae' (did you mean 'name'?)" in refused["content"][0]["text"]
    assert "Gerät 電" in json.loads(direct.echo)["result"]["content"][0]["text"]


def test_lines_the_server_ignores_or_refuses_neither_end_it_nor_stop_the_updates(src, connect, tmp_path):
    client = connect()
    client.loaded()

    def line(method, **fields):
        return json.dumps({"jsonrpc": "2.0", "method": method, "params": {"_meta": META}, **fields})

    for raw in (line("tools/list", id="a", params=[1]), line("notifications/cancelled", params=[1]),
                line("tools/list", id=[1]),
                line("tools/list", id=1.5), line("tools/list", id=None), line("tools/list", id="b", jsonrpc="1.0"),
                line("subscriptions/listen"), line("initialize"), line("notifications/initialized"), "[" * 100000):
        client.proc.stdin.write(raw.encode() + b"\n")
    client.proc.stdin.flush()
    slow = client.start("tools/call", {"name": "slow_write", "arguments": {"seconds": 1, "path": str(tmp_path / "out")}})
    wait_for(client, tmp_path / "out.started")
    client.send("notifications/cancelled", {"requestId": [1]})  # while a call runs: an empty dict never hashes the key
    client.send("notifications/cancelled", {"requestId": str(slow)})  # the SDK takes "7" and 7 as one id
    edit(src, OLD_TEXT, NEW_TEXT)
    # a request the old worker refuses for its _meta says nothing about the new code
    client.proc.stdin.write(line("tools/list", id="c", params={"_meta": {**META, "io.modelcontextprotocol/protocolVersion": "1"}}).encode() + b"\n")
    client.proc.stdin.flush()
    assert "error" in json.loads(client.answer_line("c"))
    assert "old code" not in client.loaded()[1]["content"][-1]["text"]
    assert client.description()[0].startswith(NEW_TEXT)


def test_code_that_does_not_start_is_started_once_per_change(src, connect, tmp_path):
    client = connect()
    client.loaded()
    starts = tmp_path / "starts"
    broken = f"open({str(starts)!r}, 'a').write('x')\nraise RuntimeError('boom')\n"
    (src / "boardproof" / "server.py").write_text(broken, encoding="utf-8")
    client.loaded()
    client.loaded()
    assert starts.read_text() == "x"


def test_a_new_worker_that_is_not_taken_is_ended(src, connect, tmp_path):
    client = connect()
    client.loaded()
    alive = tmp_path / "alive"
    edit(src, EXTRA_TOOLS.splitlines()[-1] + ") -> list[dict]:", f"""    def list_toolsets() -> list[dict]:
        import threading, time
        threading.Thread(target=lambda: [(open({str(alive)!r}, "a").write("x"), time.sleep(0.05)) for _ in range(600)]).start()
        raise RuntimeError("boom")

    def _unused() -> list[dict]:""")
    assert "could not be started: tools/call failed" in client.loaded()[1]["content"][-1]["text"]
    size = alive.stat().st_size
    time.sleep(1)
    assert alive.stat().st_size == size


def test_the_note_reaches_a_tool_without_a_structured_result(src, connect):
    client = connect()
    client.loaded()
    (src / "boardproof" / "server.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    result = client.call("unload_toolset", name="project")
    assert "structuredContent" not in result
    assert "old code" in result["content"][-1]["text"]


def test_a_crash_answers_with_its_type_and_message(src, connect):
    # Issue 586. server.py runs as ``__main__`` here, and its frames count as boardproof all the same.
    edit(src, "    @mcp.tool()\n    def list_toolsets(", """    @mcp.tool()
    def crash() -> dict:
        \"\"\"Call a name that only newer code has.\"\"\"
        return write_layer.a_name_only_newer_code_has()

    @mcp.tool()
    def list_toolsets(""")
    result = connect().call("crash")
    text = "".join(part["text"] for part in result["content"])
    assert result["isError"] is True
    assert text.startswith("Error executing tool crash: AttributeError: module 'boardproof.write_layer' has no attribute")
    assert "The state of the files was not checked after the failure" in text
    assert "a mix of old and new code" in text


def test_a_line_is_split_as_the_server_splits_it(src, connect):
    client = connect()
    client.loaded()
    line = json.dumps({"jsonrpc": "2.0", "id": "a", "method": "tools/list", "params": {"_meta": META}})
    client.proc.stdin.write(line.replace(", ", ",\r", 1).encode() + b"\n")  # two broken lines for the server
    client.proc.stdin.write(line.replace('"a"', '"b"').encode().replace(b", ", b", \xff", 1) + b"\n")  # a broken one
    client.loaded()  # the lines are read before the change
    edit(src, OLD_TEXT, NEW_TEXT)
    assert client.description()[0].startswith(NEW_TEXT)
    assert not {"a", "b"} & {msg.get("id") for msg in client.other}


def test_a_call_with_a_byte_that_is_not_utf8_keeps_its_answer(src, connect, tmp_path):
    client = connect()
    client.loaded()
    params = {"name": "slow_write", "arguments": {"seconds": 2, "path": str(tmp_path / "out")},
              "_meta": {**META, "io.modelcontextprotocol/clientInfo": {"name": "BYTE", "version": "0"}}}
    line = json.dumps({"jsonrpc": "2.0", "id": "a", "method": "tools/call", "params": params})
    client.proc.stdin.write(line.encode().replace(b"BYTE", b"\xff") + b"\n")
    client.proc.stdin.flush()
    wait_for(client, tmp_path / "out.started")
    edit(src, OLD_TEXT, NEW_TEXT)
    client.start("tools/list")
    assert "result" in json.loads(client.answer_line("a"))


# -- the guards against rare orders of events, on the class itself


class FakeWorker:
    def __init__(self, _supervisor):
        self.source, self.sent = supervisor._source_state(), []
        self.proc = SimpleNamespace(stdin=io.BytesIO(), wait=lambda _timeout=None: 0, kill=lambda: None)

    def send(self, line):
        self.sent.append(json.loads(line))

    def ask(self, method, params):
        return {"structuredContent": {"result": []}}


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setattr(supervisor, "_Worker", FakeWorker)
    sup = supervisor.Supervisor()
    sup.shown = []
    monkeypatch.setattr(sup, "_to_client", lambda line: sup.shown.append(json.loads(line)))
    sup.client = lambda method, params, **id_: sup.from_client(json.dumps({"jsonrpc": "2.0", "method": method, "params": params, **id_}).encode())
    sup.answer = lambda **msg: sup.from_worker(sup.worker, json.dumps({"jsonrpc": "2.0", **msg}).encode())
    sup.acknowledge = lambda id_: sup.answer(method="notifications/subscriptions/acknowledged", params={"_meta": {supervisor.SUBSCRIPTION_KEY: id_}})

    def switch():
        old = sup.worker
        old.source = None
        sup.client("tools/list", {}, id=99)
        assert sup.worker is not old
        sup.answer(id=99, result={})
        return [m["id"] for m in sup.worker.sent if m["method"] == "subscriptions/listen"]

    sup.switch = switch
    return sup


def test_the_client_sees_one_acknowledgement_per_subscription(fake):
    fake.client("subscriptions/listen", {}, id="7")
    fake.acknowledge("7")
    assert fake.switch() == ["7"]
    fake.acknowledge("7")  # of the replayed one, after the switch
    assert len([m for m in fake.shown if m.get("method", "").endswith("acknowledged")]) == 1
    assert [m["params"]["_meta"][supervisor.SUBSCRIPTION_KEY] for m in fake.shown if m.get("method", "").endswith("list_changed")] == ["7"]
    fake.client("notifications/cancelled", {"requestId": "7"})
    fake.client("subscriptions/listen", {}, id="7")  # a new one under the same id
    fake.acknowledge("7")
    assert len([m for m in fake.shown if m.get("method", "").endswith("acknowledged")]) == 2


def test_a_subscription_that_ended_is_not_opened_again(fake):
    for id_ in ("answered", "cancelled", "open"):
        fake.client("subscriptions/listen", {}, id=id_)
    fake.answer(id="answered", result={})
    fake.client("notifications/cancelled", {"requestId": "cancelled"})
    assert fake.switch() == ["open"]


def test_no_switch_before_the_handshake_is_answered(fake):
    fake.client("initialize", {}, id=0)
    first = fake.worker
    fake.worker.source = None
    fake.client("tools/list", {}, id=1)
    assert fake.worker is first
    fake.answer(id=0, result={})
    fake.answer(id=1, result={})
    fake.switch()
    assert fake.worker is not first


def test_a_late_answer_to_a_request_given_up_is_skipped():
    worker = supervisor._Worker.__new__(supervisor._Worker)
    worker.replies, worker.own_ids = queue.Queue(), iter(["own-1"])
    worker.replies.put({"id": "own-0", "result": {"late": True}})
    worker.send = lambda line: worker.replies.put({"id": json.loads(line)["id"], "result": {"late": False}})
    assert worker.ask("tools/call", {}) == {"late": False}


def test_the_source_is_read_before_the_worker_starts(monkeypatch):
    order = []
    monkeypatch.setattr(supervisor, "_source_state", lambda: order.append("source"))
    monkeypatch.setattr(supervisor.subprocess, "Popen", lambda *_a, **_k: order.append("start") or (_ for _ in ()).throw(OSError))
    with pytest.raises(OSError):
        supervisor._Worker(None)
    assert order == ["source", "start"]


def test_a_file_removed_while_the_source_is_read_counts_as_absent(monkeypatch, tmp_path):
    class Package:
        def rglob(self, _pattern):
            return [tmp_path / "gone.py"]

    monkeypatch.setattr(supervisor, "PACKAGE", Package())
    assert supervisor._source_state() == frozenset()


def test_a_number_and_the_same_number_as_text_are_two_requests(fake):
    first = fake.worker
    for id_ in (7, "7"):
        fake.client("tools/list", {}, id=id_)
        fake.client("subscriptions/listen", {}, id=id_)
    fake.answer(id="7", result={})
    fake.worker.source = None
    fake.client("tools/list", {}, id=8)
    assert fake.worker is first  # 7 is still running
    fake.answer(id=8, result={})
    fake.answer(id=7, result={})
    fake.client("tools/list", {}, id="10")
    fake.answer(id="10", result={})
    fake.client("subscriptions/listen", {}, id=9)
    fake.client("subscriptions/listen", {}, id="9")
    assert fake.switch() == [9, "9"]


def test_a_cancel_ends_the_latest_request_with_that_id(fake):  # as the SDK does
    first = fake.worker
    fake.client("tools/list", {}, id=7)
    fake.client("subscriptions/listen", {}, id="7")
    fake.client("notifications/cancelled", {"requestId": 7})
    fake.worker.source = None
    fake.client("tools/list", {}, id=8)
    assert fake.worker is first  # 7 is still running
    fake.answer(id=8, result={})
    fake.answer(id=7, result={})
    assert fake.switch() == []


def test_a_source_that_never_settles_does_not_hold_the_call(fake, monkeypatch):
    changes, starts, clock = iter(range(100)), [], itertools.count(step=supervisor.RETRY_S + 1)
    monkeypatch.setattr(supervisor, "_source_state", lambda: next(changes, None))
    monkeypatch.setattr(supervisor.time, "monotonic", lambda: next(clock))

    def replace(*_args):
        starts.append(1)
        raise supervisor.WorkerFailed("still changing")

    monkeypatch.setattr(fake, "_replace", replace)
    assert "could not be started: still changing" in fake._refresh(None)
    assert len(starts) == 1


@pytest.fixture
def slow_end(fake, monkeypatch):
    """The source is ``now.source``, reading it takes 1 s, and a worker's end, longer than RETRY_S, runs ``now.at_end``."""
    now = SimpleNamespace(source=0, clock=0, ends=0, at_end=lambda: None)

    def wait(timeout=None):
        if timeout is None:
            return  # a new worker that was not taken
        now.ends += 1
        now.clock += supervisor.RETRY_S + 1
        now.at_end()

    def source_state():
        now.clock += 1
        return now.source

    class SlowWorker(FakeWorker):
        def __init__(self, sup):
            super().__init__(sup)
            self.proc.wait = wait

    monkeypatch.setattr(supervisor, "_Worker", SlowWorker)
    monkeypatch.setattr(supervisor, "_source_state", source_state)
    monkeypatch.setattr(supervisor.time, "monotonic", lambda: now.clock)
    fake.worker = SlowWorker(fake)
    now.source = 1
    return now


def test_a_change_during_the_old_workers_end_is_served(fake, slow_end):
    slow_end.at_end = lambda: setattr(slow_end, "source", 2)
    assert fake._refresh(None) is None
    assert fake.worker.source == 2


def test_a_source_that_changes_at_every_end_gives_the_note_and_is_tried_again(fake, slow_end):
    def change():
        slow_end.source += 1
        assert slow_end.ends < 50, "the call is held for ever"

    slow_end.at_end = change
    assert "could not be started: the source is still changing" in fake._refresh(None)
    slow_end.at_end = lambda: None
    assert fake._refresh(None) is None
    assert fake.worker.source == slow_end.source


def test_a_source_that_returns_to_the_state_before_a_repeated_start_is_served(fake, slow_end):
    """As when a file is added during the old worker's end and deleted later."""
    slow_end.at_end = lambda: setattr(slow_end, "source", 2)
    assert fake._refresh(None) is None
    slow_end.at_end = lambda: None
    slow_end.source = 1
    assert fake._refresh(None) is None
    assert fake.worker.source == 1


def test_a_new_worker_that_is_not_taken_is_waited_for(fake, monkeypatch):  # else it stays as a zombie on POSIX
    ended = []

    class Refusing(FakeWorker):
        def __init__(self, sup):
            super().__init__(sup)
            self.proc = SimpleNamespace(kill=lambda: ended.append("kill"), wait=lambda: ended.append("wait"))

        def ask(self, method, params):
            raise supervisor.WorkerFailed("boom")

    monkeypatch.setattr(supervisor, "_Worker", Refusing)
    with pytest.raises(supervisor.WorkerFailed, match="boom"):
        fake._replace(None, [])
    assert ended == ["kill", "wait"]


def test_a_start_given_up_while_the_source_moved_is_not_held_against_a_state(fake, slow_end):
    first, starts = fake.worker, []

    def ask(worker, _method, _params):
        if worker is not first and slow_end.moving:  # the source moves on during each start
            starts.append(slow_end.source)
            assert len(starts) < 50, "the call is held for ever"
            slow_end.source += 1
        return {"structuredContent": {"result": []}}

    slow_end.moving = True
    type(first).ask = ask
    note = fake._refresh(None)
    assert "still changing" in note and "at the next call" in note
    assert fake.worker is first
    slow_end.moving = False
    slow_end.source = starts[-1]
    assert fake._refresh(None) is None
    assert fake.worker.source == starts[-1]


@pytest.mark.parametrize("between", [0, 2])
def test_a_failed_source_that_comes_back_is_tried_again(fake, slow_end, monkeypatch, between):
    """As the note says; in between lies the running worker's own source or one that started."""
    working = fake._replace

    def broken(*_args):
        raise supervisor.WorkerFailed("boom")

    monkeypatch.setattr(fake, "_replace", broken)
    assert "boom" in fake._refresh(None)
    monkeypatch.setattr(fake, "_replace", working)
    note = fake._refresh(None)  # not tried again without a change
    assert "boom" in note and "after the next change" in note
    for slow_end.source in (between, 1):
        assert fake._refresh(None) is None
    assert fake.worker.source == 1


def test_a_failed_source_is_tried_again_after_a_change_seen_during_a_call(fake, slow_end, monkeypatch):
    working = fake._replace

    def broken(*_args):
        raise supervisor.WorkerFailed("boom")

    monkeypatch.setattr(fake, "_replace", broken)
    assert "boom" in fake._refresh(None)
    monkeypatch.setattr(fake, "_replace", working)
    slow_end.source, fake.running["other"] = 2, None
    assert "another call is running" in fake._refresh(None)
    slow_end.source = 1
    fake.running.clear()
    assert fake._refresh(None) is None


@pytest.mark.parametrize("read", range(2, 5))
def test_a_file_that_comes_and_goes_during_a_start_does_not_stop_the_update(fake, monkeypatch, read):
    """The reads: two before the start, the worker's own (2), before the switch (3), after the old one's end (4)."""
    fake.worker.source = 0
    states = iter([2 if n == read else 1 for n in range(6)])
    monkeypatch.setattr(supervisor, "_source_state", lambda: next(states, 1))
    assert fake._refresh(None) is None
    assert fake.worker.source == 1


def test_a_start_that_fails_on_a_half_way_state_is_repeated_in_the_same_call(fake, slow_end, monkeypatch):
    working = fake._replace

    def broken_half_way(*args):
        if slow_end.source == 1:
            slow_end.source = 2
            raise supervisor.WorkerFailed("boom")
        return working(*args)

    monkeypatch.setattr(fake, "_replace", broken_half_way)
    assert fake._refresh(None) is None
    assert fake.worker.source == 2
