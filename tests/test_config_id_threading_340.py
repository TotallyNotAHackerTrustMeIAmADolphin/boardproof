"""config_id through the last manufacturer paths (build ticket 340).

propose_route_with_retry's early check (before any KRT attempt), pcb_run_drc's
manufacturability audit, footprint_silk / check_footprint_silk and
registry.to_kicad_tools_design_rules. Validation is the profile's get_rules.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from boardproof import footprint_silk
from boardproof.manufacturing_profiles import UnsupportedConfigurationError
from boardproof.manufacturing_profiles.registry import to_kicad_tools_design_rules
from boardproof.toolsets import routing, verification
from boardproof.toolsets import library

EC_ID = "2layer_18um_pattern6_drillC"
FIXTURE = Path(__file__).parent / "fixtures" / "simple_led.kicad_pcb"


def _tools(mod):
    from mcp.server.mcpserver import MCPServer  # noqa: PLC0415

    server = MCPServer("test")
    mod.build(server)
    return {t.name: t for t in server._tool_manager.list_tools()}


# --- 1. propose_route_with_retry: refused before any attempt ---------------


class _Routed(Exception):
    pass


@pytest.fixture
def krt(tmp_path, monkeypatch):
    pcb = tmp_path / "b.kicad_pcb"
    shutil.copy(FIXTURE, pcb)
    shutil.copy(FIXTURE.with_suffix(".kicad_pro"), pcb.with_suffix(".kicad_pro"))  # issue 480: no routing without it
    calls = []

    def run(*a, **kw):
        calls.append(1)
        raise _Routed

    k = routing.krt_backend
    monkeypatch.setattr(k, "check_availability", lambda: {"status": "complete"})
    monkeypatch.setattr(k, "board_floor_overrides", lambda p: {"floors": {}, "sources": {}, "omitted": []})
    monkeypatch.setattr(k, "run_kicad_routing_tools", run)
    fn = _tools(routing)["propose_route_with_retry"].fn

    def call(**kw):
        return fn(str(pcb), max_attempts=1, backend="kicad_routing_tools", escalation="fab", **kw)

    return call, calls


@pytest.mark.parametrize("cid,needle", [(None, "explicit config_id is required"), ("nope", EC_ID)])
def test_route_refuses_bad_id_before_routing(krt, cid, needle):
    call, calls = krt
    got = call(manufacturer="eurocircuits", config_id=cid)
    assert got["status"] == "incomplete" and needle in got["reason"]
    assert calls == []


def test_route_refuses_unknown_manufacturer_before_routing(krt):
    call, calls = krt
    assert call(manufacturer="nofab")["status"] == "incomplete"
    assert calls == []


@pytest.mark.parametrize(
    "kw",
    [
        {"manufacturer": "eurocircuits", "config_id": EC_ID},
        {"manufacturer": "jlcpcb"},
        {"manufacturer": "jlcpcb", "config_id": "2layer_2oz"},
    ],
)
def test_route_valid_ids_reach_the_router(krt, kw):
    call, calls = krt
    with pytest.raises(_Routed):
        call(**kw)
    assert calls == [1]


# --- 2. pcb_run_drc -------------------------------------------------------


@pytest.fixture
def drc(monkeypatch):
    monkeypatch.setattr(
        verification.kicad_cli, "run_drc", lambda p, **kw: {"violations": [], "unconnected_items": []}
    )
    fn = _tools(verification)["pcb_run_drc"].fn
    return lambda **kw: fn(str(FIXTURE), **kw)["manufacturability"]


def test_drc_eurocircuits_with_config_id(drc):
    assert drc(manufacturer="eurocircuits", config_id=EC_ID).get("fab_config_id") == EC_ID


@pytest.mark.parametrize("cid,needle", [(None, "explicit config_id is required"), ("nope", EC_ID)])
def test_drc_eurocircuits_bad_id_refused(drc, cid, needle):
    got = drc(manufacturer="eurocircuits", config_id=cid)
    assert got["status"] == "incomplete" and needle in got["reason"]


def test_drc_jlcpcb_unchanged_and_hop(drc):
    assert drc(manufacturer="jlcpcb").get("fab_config_id") == "2layer_1oz"
    assert drc(manufacturer="jlcpcb", copper_weight_oz=2.0).get("fab_config_id") == "2layer_2oz"
    assert drc(manufacturer="jlcpcb", config_id="2layer_2oz").get("fab_config_id") == "2layer_2oz"


def test_drc_describes_config_id():
    t = _tools(verification)["pcb_run_drc"]
    assert "config_id" in t.parameters["properties"]
    assert "`config_id` picks the fab's rule set" in t.description


# --- 3. footprint_silk and to_kicad_tools_design_rules --------------------


def test_silk_eurocircuits_with_config_id():
    assert "profile_note" not in footprint_silk.check_path(FIXTURE, "eurocircuits", config_id=EC_ID)


@pytest.mark.parametrize("cid,needle", [(None, "explicit config_id is required"), ("nope", EC_ID)])
def test_silk_eurocircuits_bad_id_noted(cid, needle):
    assert needle in footprint_silk.check_path(FIXTURE, "eurocircuits", config_id=cid)["profile_note"]


def test_silk_jlcpcb_unchanged():
    assert "profile_note" not in footprint_silk.check_path(FIXTURE, "jlcpcb")
    assert "profile_note" in footprint_silk.check_path(FIXTURE, "jlcpcb", layer_count=4, config_id="2layer_2oz")


def test_silk_tool_threads_config_id():
    t = _tools(library)["check_footprint_silk"]
    assert "config_id" in t.parameters["properties"]
    assert "`config_id` picks the fab's rule set" in t.description
    assert "profile_note" not in t.fn(str(FIXTURE), manufacturer="eurocircuits", config_id=EC_ID)
    assert "profile_note" in t.fn(str(FIXTURE), manufacturer="jlcpcb", layer_count=4, config_id="2layer_2oz")


def test_to_kicad_tools_design_rules_config_id():
    assert to_kicad_tools_design_rules("eurocircuits", config_id=EC_ID) is not None
    with pytest.raises(UnsupportedConfigurationError):
        to_kicad_tools_design_rules("eurocircuits")
    with pytest.raises(UnsupportedConfigurationError, match=EC_ID):
        to_kicad_tools_design_rules("eurocircuits", config_id="nope")
    assert to_kicad_tools_design_rules("jlcpcb").outer_copper_oz == 1.0
    assert to_kicad_tools_design_rules("jlcpcb", config_id="2layer_2oz").outer_copper_oz == 2.0


def test_silk_refused_config_id_is_incomplete_even_with_all_overrides():
    got = footprint_silk.check_path(FIXTURE, "eurocircuits", 2, 0.1, 0.1, 0.5, config_id="nope")
    assert got["status"] == "incomplete" and EC_ID in got["profile_note"]


def test_route_description_states_the_early_refusal():
    t = _tools(routing)["propose_route_with_retry"]
    for text in (t.description, t.fn.__doc__):
        assert (
            "a config_id the profile requires but is missing, an unknown config_id, or an unknown manufacturer, "
            "is refused as incomplete before any routing attempt"
        ) in " ".join(text.split())
