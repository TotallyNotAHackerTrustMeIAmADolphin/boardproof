"""Issue 944: after `load_toolset` or `unload_toolset` answers, the client has been told to list the tools again,
on both protocol eras and whenever the source changed, on real server processes.

Reproduced with Claude Code: it gave up on the modern protocol because the supervisor held its `server/discover` while
it started a new worker, went on with the legacy `initialize` handshake, and was then never told of a loaded toolset.
"""

import pytest

from tests import test_supervisor as supervised
from tests.test_supervisor import NEW_TEXT, OLD_TEXT, edit, listen, wait_for

src, connect = supervised.src, supervised.connect  # its fixtures

CHANGED = "notifications/tools/list_changed"
TOOL = "select_component"  # of `sourcing`, not there at the start
# In the copied package: while the file exists that the variable names, `load_toolset` does not answer.
HOLD = '''
    def further(self, name: str) -> dict:
        """Further keys of the answer of ``load_toolset`` for this set. It may run subprocesses: not
        part of ``load_toolset`` itself, which the server's start calls too."""
        import pathlib, time
        gate = os.environ.get("TEST_HOLD")
        if gate:
            pathlib.Path(gate + ".started").touch()
            while os.path.exists(gate):
                time.sleep(0.01)
'''


def hold_loading(src):
    path = src / "boardproof" / "toolsets" / "registry.py"
    text = path.read_text(encoding="utf-8")
    head = HOLD.split("        import pathlib")[0].lstrip("\n")
    assert text.count(head) == 1
    path.write_text(text.replace(head, HOLD.lstrip("\n")), encoding="utf-8")


def open_client(connect, src, modern, change_in_handshake, **variables):
    client = connect(modern=modern, **variables)
    if modern:
        client.request("server/discover")
        if change_in_handshake:
            edit(src, OLD_TEXT, NEW_TEXT)
        listen(client)
    else:
        opening = client.start("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                              "clientInfo": {"name": "t", "version": "0"}})
        client.answer_line(opening)  # the server has read its source by now
        if change_in_handshake:
            edit(src, OLD_TEXT, NEW_TEXT)
        client.send("notifications/initialized")
    client.request("tools/list")
    if change_in_handshake:
        assert CHANGED in client.methods()  # a new worker was put in place while the client connected
    client.other.clear()
    return client


def names(client):
    return {t["name"] for t in client.request("tools/list")["tools"]}


@pytest.mark.parametrize("modern", [True, False], ids=["modern", "legacy"])
@pytest.mark.parametrize("change", ["none", "handshake", "between", "during"])
def test_a_loaded_answer_comes_after_the_client_was_told(src, connect, tmp_path, modern, change):
    """Kills: a publish that only reaches `subscriptions/listen` streams; only the supervisor's notification, which
    goes out before the tools are loaded."""
    gate = tmp_path / "gate"
    hold_loading(src)
    if change == "during":
        gate.touch()
    client = open_client(connect, src, modern, change == "handshake", TEST_HOLD=str(gate))
    if change == "between":
        edit(src, OLD_TEXT, NEW_TEXT)
    call = client.start("tools/call", {"name": "load_toolset", "arguments": {"name": "sourcing"}})
    if change == "during":
        wait_for(client, tmp_path / "gate.started")
        edit(src, OLD_TEXT, NEW_TEXT)
        gate.unlink()
    assert TOOL.encode() in client.answer_line(call)
    # "between": one from the new worker being put in place, before it loaded, and one after the loading
    assert client.methods().count(CHANGED) >= (2 if change == "between" else 1), client.methods()
    assert TOOL in names(client)
    client.other.clear()
    client.call("unload_toolset", name="sourcing")
    assert CHANGED in client.methods()
    assert TOOL not in names(client)


def test_the_legacy_handshake_declares_that_the_tool_list_changes(connect):
    client = connect(modern=False)
    result = client.request("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                           "clientInfo": {"name": "t", "version": "0"}})
    assert result["capabilities"]["tools"]["listChanged"] is True


def test_server_discover_is_not_held_for_a_new_worker(src, connect):
    """Claude Code gives the `server/discover` after its `subscriptions/listen` 3 s; the next request gets the new
    code."""
    client = connect()
    client.request("server/discover")
    listen(client)
    client.request("tools/list")
    client.other.clear()
    edit(src, OLD_TEXT, NEW_TEXT)
    client.request("server/discover")
    assert CHANGED not in client.methods()  # no worker was replaced
    client.loaded()
    assert CHANGED in client.methods()
    assert client.description()[0].startswith(NEW_TEXT)
