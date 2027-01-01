"""Fewer calls before the right tool (issues 849 and 820): the tools of the everyday tasks are there
from the start, the server says which tool a task needs, ``load_toolset`` takes several names, and a
machine without a router says so before the first try."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import threading
from pathlib import Path

import pytest
from mcp.client.client import Client
from mcp.server.mcpserver import MCPServer

from boardproof import rung_backends
from boardproof.routers import kicad_routing_tools as krt
from boardproof.server import build_server
from boardproof.toolsets import routing
from boardproof.toolsets.project import _project_create
from boardproof.toolsets.registry import ToolsetRegistry

AT_START = {"run_pre_order_check", "set_properties", "propose_route_with_retry", "confirm_route"}
SETS = ("manufacturing", "schematic", "routing")


def _session(work, server=None):
    server = server or build_server()

    async def go():
        async with Client(server, mode="auto") as client:
            return await work(client)

    return asyncio.run(go())


async def _names(client) -> set[str]:
    return {t.name for t in (await client.list_tools()).tools}


async def _call(client, tool: str, **args) -> dict:
    result = await client.call_tool(tool, args)
    return result.structured_content or json.loads(result.content[0].text)


def test_the_task_tools_are_there_and_the_rest_of_their_sets_comes_with_load_toolset():
    """Kills: no starter tools; the whole set loaded at the start; an unload that takes a starter tool with it."""

    async def work(client):
        start = await _names(client)
        assert AT_START <= start
        assert not {"add_symbols", "export_manufacturing_package", "add_traces"} & start
        listed = {row["name"]: row for row in (await _call(client, "list_toolsets"))["result"]}
        assert not any(listed[name]["loaded"] for name in SETS)
        assert listed["routing"]["already_there"] == ["propose_route_with_retry", "confirm_route"]
        for name in SETS:
            answer = await _call(client, "load_toolset", name=name)
            assert answer["status"] == "loaded" and set(answer["tools"]) <= await _names(client)
        everything = await _names(client)
        assert {"add_symbols", "export_manufacturing_package", "add_traces"} | AT_START <= everything
        for name in SETS:
            assert (await _call(client, "unload_toolset", name=name))["status"] == "unloaded"
        assert await _names(client) == start

    _session(work)


def test_a_starter_tool_goes_through_the_gate_wrapper():
    """Kills: a starter registered past the wrapper that adds ``gate`` to every toolset tool."""
    tools = {t.name: t for t in build_server()._tool_manager.list_tools()}  # type: ignore[attr-defined]
    assert all(hasattr(tools[name].fn, "__wrapped__") for name in AT_START)


def test_the_instructions_name_only_tools_an_agent_has_at_the_start():
    """Kills: no instructions; a line naming a tool that needs load_toolset first; a text the client would cut."""
    server = build_server()
    text = server.instructions or ""
    assert 0 < len(text) <= 2048

    async def work(client):
        start = await _names(client)
        named = {word for word in re.findall(r"[a-z]+(?:_[a-z]+)+", text)} - {"update_fields", "load_toolset", "baseline_path"}
        assert named - start == set(), named - start
        assert AT_START <= named

    _session(work, server)
    # no task line sends the agent to open a project or pin a baseline first (issue 849, manager)
    assert "project_open" not in text and "pin_rule_baseline" not in text


@pytest.mark.parametrize("tool", ["propose_route_with_retry", "propose_route_with_freerouting"])
def test_a_route_proposal_says_that_a_pass_needs_a_baseline(tmp_path, monkeypatch, freerouting_present, tool):
    """Kills: the baseline left unsaid by either Freerouting proposal."""
    pcb = _empty_board(tmp_path)
    monkeypatch.setattr(routing, "export_dsn_with_kicad", lambda *a, **k: {"exporter": "x", "snapshot_pcb": pcb})
    monkeypatch.setattr(routing, "_freerouting_attempt",
                        lambda *a, **k: {"trace_specs": [], "via_specs": [], "expected_copper": None,
                                         "import": {}, "freerouting_log": {}, "lost_copper": []})
    monkeypatch.setattr(routing, "_apply_specs", lambda *a, **k: {})
    monkeypatch.setattr(routing, "_drc_summary",
                        lambda *a, **k: {"violations": [], "short_count": 0, "unconnected_count": 0, "violation_count": 0})
    answer = _routing_call(tool, pcb_path=pcb)
    assert answer["status"] == "pending_confirmation", answer
    assert "pin_rule_baseline" in answer["warning"]


def test_load_toolset_takes_several_names_and_says_the_unknown_one():
    """Kills: only the first name loaded; an unknown name that stops the others or passes unsaid."""

    async def work(client):
        answer = await _call(client, "load_toolset", name=["sourcing", "nothing", "diagnostics"])
        states = [(one.get("toolset"), one.get("status"), "error" in one) for one in answer["toolsets"]]
        assert states == [("sourcing", "loaded", False), (None, None, True), ("diagnostics", "loaded", False)]
        assert {"search_parts", "render_board_diagnostic"} <= await _names(client)
        assert "error" in await _call(client, "load_toolset", name=[])

    _session(work)


# --------------------------------------------------------------------------- the routers (issue 820)


@pytest.fixture
def no_jar(monkeypatch):
    monkeypatch.delenv("FREEROUTING_JAR_PATH", raising=False)


def _krt(monkeypatch, usable: bool):
    state = {"status": "complete"} if usable else {"status": "incomplete", "reason": "KRT-NOT-HERE: run setup_krt.py"}
    monkeypatch.setattr(krt, "check_availability", lambda **_: state)


def test_load_toolset_routing_says_which_router_is_there(monkeypatch, no_jar):
    """Kills: no router report; a missing router reported as found; no install step."""
    _krt(monkeypatch, True)

    async def work(client):
        for expected in ("loaded", "already_loaded"):
            answer = await _call(client, "load_toolset", name="routing")
            assert answer["status"] == expected
            routers = answer["routers"]
            assert routers["kicad_routing_tools"]["state"] == "found"
            assert routers["freerouting"]["state"] == "not_usable"
            assert "FREEROUTING_JAR_PATH" in routers["freerouting"]["reason"]

    _session(work)


def test_a_router_probe_that_breaks_is_not_found(monkeypatch, no_jar):
    """Kills: an exception of a probe read as found, or breaking load_toolset."""

    def boom(**_):
        raise RuntimeError("PROBE-BROKE")

    monkeypatch.setattr(krt, "check_availability", boom)
    state = routing.router_state()["kicad_routing_tools"]
    assert state["state"] == "not_usable" and "PROBE-BROKE" in state["reason"]


@pytest.mark.parametrize("ran, kicad, state", [(True, False, "not_usable"), (False, True, "not_usable"),
                                                (True, True, "found")])
def test_freerouting_is_found_only_when_it_ran_and_kicads_python_answers(monkeypatch, ran, kicad, state):
    """Kills: found without a run of the jar, or without KiCad's Python."""
    _krt(monkeypatch, True)
    monkeypatch.setattr(rung_backends, "_freerouting_probe", lambda: (None, "2.5.0") if ran else ("DID-NOT-RUN", None))
    monkeypatch.setattr(rung_backends, "_kicad_specctra_problem", lambda: (None, {}) if kicad else ("NO-PCBNEW", {}))
    monkeypatch.setattr(routing, "find_java", lambda *_a: "java")
    monkeypatch.setattr(routing, "find_freerouting_jar", lambda: Path(__file__))
    assert routing.router_state()["freerouting"]["state"] == state


def test_a_java_that_runs_nothing_is_not_found(tmp_path, monkeypatch):
    """Kills: found from the files alone (review round 1: JAVA_PATH=/bin/false, any jar)."""
    _krt(monkeypatch, True)
    jar = tmp_path / "freerouting.jar"
    jar.write_bytes(b"")
    monkeypatch.setenv("FREEROUTING_JAR_PATH", str(jar))
    monkeypatch.setenv("JAVA_PATH", shutil.which("false") or "/bin/false")
    assert routing.router_state()["freerouting"]["state"] == "not_usable"


def test_a_probe_that_does_not_answer_is_not_usable_and_loading_goes_on(monkeypatch):
    """Kills: no time limit of the report; the limit read as found or raised out of load_toolset."""
    release = threading.Event()
    monkeypatch.setattr(routing, "ROUTER_PROBE_TIMEOUT_S", 0.2)
    monkeypatch.setattr(rung_backends, "freerouting_availability", lambda: release.wait(5) and {"available": True})
    _krt(monkeypatch, True)

    async def work(client):
        return await _call(client, "load_toolset", name="routing")

    try:
        answer = _session(work)
    finally:
        release.set()
    assert answer["status"] == "loaded"
    assert answer["routers"]["freerouting"] == {"state": "not_usable", "reason": "did not answer within 0.2 s"}
    assert answer["routers"]["kicad_routing_tools"]["state"] == "found"


def test_a_missing_krt_dependency_comes_with_its_install_step(monkeypatch):
    """Kills: the install step dropped from the report."""
    monkeypatch.setattr(krt, "check_availability", lambda **_: {
        "status": "incomplete", "reason": "missing numpy", "install_hints": ["pip install numpy INTO-HERE"]})
    assert "pip install numpy INTO-HERE" in routing.router_state()["kicad_routing_tools"]["reason"]


def test_a_krt_that_is_too_old_comes_with_the_update_step(monkeypatch):
    """Kills: a version refusal without a way out."""
    monkeypatch.setattr(krt, "check_availability", lambda **_: {
        "status": "incomplete", "reason": "too old", "router_version": "0.1.0"})
    assert krt.INSTALL_CHECKOUT_HINT in routing.router_state()["kicad_routing_tools"]["reason"]


@pytest.mark.parametrize("tool", ["propose_route_with_retry", "propose_route_with_freerouting"])
def test_a_call_without_kicads_python_names_the_other_router(tmp_path, monkeypatch, freerouting_present, tool):
    """Kills: the other router left unnamed when the export finds no KiCad Python."""
    _krt(monkeypatch, True)

    def no_python(*_a, **_k):
        raise routing.KicadPythonUnavailable("NO-PCBNEW")

    monkeypatch.setattr(routing, "export_dsn_with_kicad", no_python)
    answer = _routing_call(tool, pcb_path=_empty_board(tmp_path))
    assert "NO-PCBNEW" in answer["reason"] and 'backend="kicad_routing_tools"' in answer["reason"]


def test_an_explicit_java_path_is_what_the_check_before_the_export_looks_at(tmp_path, monkeypatch):
    """Kills: a call with a working java_path refused because no other java is found."""
    def find_java(java_path=None):
        if java_path != "MINE":
            raise routing.FreeroutingError("java not found")
        return "MINE"

    def reached(*_a, **_k):
        raise routing.KicadSpecctraError("REACHED-THE-EXPORT")

    monkeypatch.setattr(routing, "find_java", find_java)
    monkeypatch.setattr(routing, "find_freerouting_jar", lambda: "jar")
    monkeypatch.setattr(routing, "export_dsn_with_kicad", reached)
    pcb = _empty_board(tmp_path)
    for tool in ("propose_route_with_retry", "propose_route_with_freerouting"):
        assert "REACHED-THE-EXPORT" in _routing_call(tool, pcb_path=pcb, java_path="MINE")["reason"]


def test_an_unloaded_set_says_which_tools_stay_and_they_are_logged_under_it():
    """Kills: a starter tool logged as core; an unload that does not say what is still there."""
    registry = ToolsetRegistry(MCPServer("t"))
    registry.register("routing", "r", routing.build)
    registry.add_at_start({"routing": ("confirm_route",)})
    assert registry.toolset_of("confirm_route") == "routing"
    registry.load_toolset("routing")
    assert registry.unload_toolset("routing")["kept"] == ["confirm_route"]
    assert registry.toolset_of("confirm_route") == "routing"


@pytest.mark.parametrize("usable", [True, False])
def test_a_freerouting_call_without_the_jar_says_so_before_any_export(tmp_path, monkeypatch, no_jar, usable):
    """Kills: the export run first; the other router left unnamed when it is there, or named when it is not."""
    _krt(monkeypatch, usable)
    monkeypatch.setattr(routing, "export_dsn_with_kicad", lambda *a, **k: pytest.fail("exported without a router"))
    pcb = _empty_board(tmp_path)

    async def work(client):
        await _call(client, "load_toolset", name="routing")
        return [await _call(client, tool, pcb_path=pcb)
                for tool in ("propose_route_with_retry", "propose_route_with_freerouting")]

    for answer in _session(work):
        assert answer["status"] == "incomplete" and "FREEROUTING_JAR_PATH" in answer["reason"]
        assert ('backend="kicad_routing_tools"' in answer["reason"]) is usable
        assert ("KRT-NOT-HERE" in answer["reason"]) is not usable


def test_a_krt_call_without_krt_names_freerouting_only_when_it_can_run(tmp_path, monkeypatch, no_jar):
    """Kills: Freerouting offered without its jar."""
    _krt(monkeypatch, False)
    pcb = _empty_board(tmp_path)

    async def work(client):
        return await _call(client, "propose_route_with_retry", pcb_path=pcb, backend="kicad_routing_tools")

    answer = _session(work)
    assert answer["status"] == "incomplete" and "KRT-NOT-HERE" in answer["reason"]
    assert 'backend="freerouting"' not in answer["reason"] and "FREEROUTING_JAR_PATH" in answer["reason"]


def _routing_call(tool: str, **args) -> dict:
    async def work(client):
        await _call(client, "load_toolset", name="routing")
        return await _call(client, tool, **args)

    return _session(work)


def _empty_board(tmp_path) -> str:
    """An empty board with its project file, made by the project tool."""
    answer = _project_create(str(tmp_path), "b", width_mm=30, height_mm=20)
    assert answer["status"] == "created", answer
    return str(tmp_path / "b.kicad_pcb")


def test_a_routing_set_named_at_the_start_probes_no_router(monkeypatch):
    """Kills: the router checks run while the server starts (their answer would be thrown away)."""
    monkeypatch.setenv("BOARDPROOF_TOOLSETS", "routing")
    monkeypatch.setattr(routing, "router_state", lambda: pytest.fail("probed at the start"))
    build_server()
