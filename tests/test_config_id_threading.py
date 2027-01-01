"""config_id threaded through the three paths that took only a manufacturer (build ticket 325).

Geometry rule resolution (verification), the KRT fab escalation's
manufacturability check (routing) and the registry's get_design_rules. All
validation is the profile's own get_rules, as for get_manufacturer_design_rules.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from boardproof.manufacturing_profiles import UnsupportedConfigurationError
from boardproof.manufacturing_profiles.registry import get_design_rules
from boardproof.toolsets import routing, verification

EC_ID = "2layer_18um_pattern6_drillC"  # 18 um: refused if the 1.0 oz default leaked in
FIXTURE = Path(__file__).parent / "fixtures" / "simple_led.kicad_pcb"


# --- registry.get_design_rules ---------------------------------------------


def test_registry_eurocircuits_with_config_id():
    assert get_design_rules("eurocircuits", config_id=EC_ID).config_id == EC_ID


def test_registry_eurocircuits_missing_id_refused():
    with pytest.raises(UnsupportedConfigurationError, match="explicit config_id is required"):
        get_design_rules("eurocircuits")


def test_registry_eurocircuits_unknown_id_refused_with_names():
    with pytest.raises(UnsupportedConfigurationError) as exc:
        get_design_rules("eurocircuits", config_id="nope")
    assert EC_ID in str(exc.value)


def test_registry_disagreeing_layer_count_refused():
    with pytest.raises(UnsupportedConfigurationError, match="does not fit layer_count"):
        get_design_rules("eurocircuits", 4, config_id=EC_ID)


def test_registry_jlcpcb_unchanged():
    assert get_design_rules("jlcpcb").config_id == "2layer_1oz"
    assert get_design_rules("jlcpcb", 2, 2.0).config_id == "2layer_2oz"
    assert get_design_rules("jlcpcb", 4).config_id == "4layer_1oz"


# --- verification._resolve_rules (geometry checks) -------------------------


def _resolve(manufacturer, config_id=None, layer_count=None, copper=None):
    return verification._resolve_rules(
        FIXTURE, {"clearance_mm": None}, manufacturer, layer_count, copper, False, config_id
    )


def test_geometry_eurocircuits_with_config_id():
    got = _resolve("eurocircuits", EC_ID)
    assert "error" not in got
    assert got["manufacturer_profile"]["config_id"] == EC_ID
    assert got["rules"]["clearance_mm"] == pytest.approx(0.150)


def test_geometry_eurocircuits_missing_id_refused():
    assert "explicit config_id is required" in _resolve("eurocircuits")["error"]


def test_geometry_eurocircuits_unknown_id_refused_with_names():
    assert EC_ID in _resolve("eurocircuits", "nope")["error"]


def test_geometry_disagreeing_copper_refused():
    assert "oz" in _resolve("eurocircuits", EC_ID, copper=1.0)["error"]


def test_geometry_jlcpcb_unchanged():
    got = _resolve("jlcpcb")
    assert got["manufacturer_profile"]["layer_count"] == 2
    assert got["manufacturer_profile"]["copper_weight_oz"] == 1.0
    assert got["manufacturer_profile"]["config_id"] is None


@pytest.mark.parametrize(
    "tool", ["pcb_check_placement", "pcb_check_collisions", "pcb_validate_proposed_placements"]
)
def test_geometry_tools_take_and_describe_config_id(tool):
    from mcp.server.mcpserver import MCPServer  # noqa: PLC0415

    server = MCPServer("test")
    verification.build(server)
    t = {x.name: x for x in server._tool_manager.list_tools()}[tool]
    assert "config_id" in t.parameters["properties"]
    assert "`config_id` picks the fab's rule set by name" in t.description
    assert "required for eurocircuits" in t.description

@pytest.mark.asyncio
async def test_geometry_tool_end_to_end(tmp_path):
    from mcp.server.mcpserver import MCPServer  # noqa: PLC0415

    server = MCPServer("test")
    verification.build(server)
    import json  # noqa: PLC0415

    async def call(**kw):
        res = await server.call_tool("pcb_check_collisions", {"pcb_path": str(FIXTURE), **kw})
        return json.loads(res.content[0].text)

    assert (await call(manufacturer="eurocircuits"))["status"] == "incomplete"
    assert EC_ID in (await call(manufacturer="eurocircuits", config_id="nope"))["reason"]
    assert (await call(manufacturer="eurocircuits", config_id=EC_ID, use_board_rules=False))["status"] == "complete"
    assert (await call(manufacturer="jlcpcb", use_board_rules=False))["status"] == "complete"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["pcb_check_placement", "pcb_validate_proposed_placements"])
async def test_geometry_tool_threads_config_id(tool):
    import json  # noqa: PLC0415

    from mcp.server.mcpserver import MCPServer  # noqa: PLC0415

    server = MCPServer("test")
    verification.build(server)
    extra = {"placements": {}} if tool == "pcb_validate_proposed_placements" else {}

    async def call(**kw):
        res = await server.call_tool(tool, {"pcb_path": str(FIXTURE), **extra, **kw})
        return json.loads(res.content[0].text)

    assert (await call(manufacturer="eurocircuits"))["status"] == "incomplete"
    bad = await call(manufacturer="eurocircuits", config_id="nope")
    assert bad["status"] == "incomplete" and EC_ID in bad["reason"]
    assert (await call(manufacturer="jlcpcb", config_id="2layer_2oz", layer_count=4))["status"] == "incomplete"


def test_geometry_echoes_chosen_config_values():
    got = _resolve("eurocircuits", EC_ID)["manufacturer_profile"]
    assert got["layer_count"] == 2
    assert got["copper_weight_oz"] == pytest.approx(0.5)
    got = _resolve("jlcpcb", "2layer_2oz")["manufacturer_profile"]
    assert got["copper_weight_oz"] == 2.0


# --- routing._krt_manufacturability (KRT fab escalation) -------------------


@pytest.fixture
def trial(tmp_path):
    p = tmp_path / "trial.kicad_pcb"
    shutil.copy(FIXTURE, p)
    return p


def test_krt_eurocircuits_with_config_id(trial):
    got = routing._krt_manufacturability(trial, {}, "eurocircuits", 2, EC_ID)
    assert got.get("fab_config_id") == EC_ID, got


def test_krt_eurocircuits_missing_id_refused(trial):
    got = routing._krt_manufacturability(trial, {}, "eurocircuits", 2)
    assert got["status"] == "incomplete"
    assert "explicit config_id is required" in got["reason"]


def test_krt_eurocircuits_unknown_id_refused_with_names(trial):
    got = routing._krt_manufacturability(trial, {}, "eurocircuits", 2, "nope")
    assert got["status"] == "incomplete" and EC_ID in got["reason"]


def test_krt_board_layer_count_disagreeing_refused(trial):
    got = routing._krt_manufacturability(trial, {}, "eurocircuits", 4, EC_ID)
    assert got["status"] == "incomplete" and "layer_count" in got["reason"]


def test_krt_jlcpcb_unchanged(trial):
    assert routing._krt_manufacturability(trial, {}, "jlcpcb", 2).get("fab_config_id") == "2layer_1oz"


class _Seen(Exception):
    pass


def test_krt_config_id_reaches_manufacturability_from_the_tool(tmp_path, monkeypatch):
    """KRT stubbed; the fab check records what arrives and stops the loop."""
    pcb = tmp_path / "b.kicad_pcb"
    shutil.copy(FIXTURE, pcb)
    shutil.copy(FIXTURE.with_suffix(".kicad_pro"), pcb.with_suffix(".kicad_pro"))  # issue 480: no routing without it
    k = routing.krt_backend
    monkeypatch.setattr(k, "check_availability", lambda: {"status": "complete"})
    monkeypatch.setattr(
        k, "board_floor_overrides", lambda p: {"floors": {}, "sources": {}, "omitted": []}
    )
    monkeypatch.setattr(
        k, "run_kicad_routing_tools", lambda *a, **kw: {"log": {}, "elapsed_s": 0, "exit_code": 0}
    )
    monkeypatch.setattr(
        k, "route_delta",
        lambda *a: {"trace_specs": [], "via_specs": [], "removed_segment_count": 0, "removed_via_count": 0},
    )
    monkeypatch.setattr(routing, "lost_copper", lambda *_a: [])  # the stub router writes no routed copy
    monkeypatch.setattr(routing, "_apply_specs", lambda *a, **kw: None)
    monkeypatch.setattr(
        routing, "_drc_summary",
        lambda p: {"violations": [], "violation_count": 0, "unconnected_count": 0, "short_count": 0},
    )
    seen = []

    def record(trial, log, manufacturer, layer_count, config_id=None):
        seen.append((manufacturer, config_id))
        raise _Seen

    monkeypatch.setattr(routing, "_krt_manufacturability", record)
    tools = _routing_tools()
    with pytest.raises(_Seen):
        tools["propose_route_with_retry"](
            str(pcb), max_attempts=1, backend="kicad_routing_tools", escalation="fab",
            manufacturer="jlcpcb", config_id="2layer_2oz",
        )
    assert seen and seen[0] == ("jlcpcb", "2layer_2oz")


def test_krt_jlcpcb_non_default_id_changes_the_grade(trial):
    got = routing._krt_manufacturability(trial, {}, "jlcpcb", 2, "2layer_2oz")
    assert got.get("fab_config_id") == "2layer_2oz", got


def _routing_tools():
    from mcp.server.mcpserver import MCPServer  # noqa: PLC0415

    server = MCPServer("test")
    routing.build(server)
    return {t.name: t.fn for t in server._tool_manager.list_tools()}


def test_propose_route_with_retry_takes_and_describes_config_id():
    from mcp.server.mcpserver import MCPServer  # noqa: PLC0415

    server = MCPServer("test")
    routing.build(server)
    t = {x.name: x for x in server._tool_manager.list_tools()}["propose_route_with_retry"]
    assert "config_id" in t.parameters["properties"]
    assert "`config_id` picks the fab's rule" in t.description
    assert "required for eurocircuits" in t.description
    assert "config_id applies only with escalation='fab' on kicad_routing_tools" in t.description
