"""Tests for the P4-06 filled-zone routing guard (archived backlog P4-06).

Root cause, with evidence, lives in `toolsets/routing.py`'s module
docstring (findings #13-#15) and `routers/kicad_routing_tools.py`'s module
docstring (finding #4): neither the `kicad_routing_tools` backend nor the
`freerouting` (DSN/SES) backend treats a pre-existing FILLED COPPER ZONE as
a routing obstacle for a net other than the zone's own. Routing a real board
(which has real pre-existing filled zones) through `kicad_routing_tools`
produced 12 real shorts; this project's own tools must refuse rather than
risk that again.

`tests/fixtures/zone_obstacle/zone_obstacle.kicad_pcb` is `simple_led`'s
board plus a real, `kicad_tools.zones.ZoneGenerator`-built GND pour
straddling the direct path between R1's and D1's LED_ANODE pads, filled for
real via `kicad-cli pcb drc --refill-zones --save-board` -- never a
hand-edited file (CLAUDE.md's guardrail). Routing LED_ANODE through KRT
under `--escalation board` was independently verified (2026-09-12, outside
this test suite) to land a track AND a via at 0.0mm actual clearance
against that zone -- a real DRC-confirmed short.

The guard tests below need no backend installed at all: the check runs
before either backend is dispatched, so `backend="freerouting"` (the
default) never touches Java/Freerouting. The one real end-to-end
reproduction carries the `needs_krt` marker, same as `test_routing_krt.py`'s
`TestRealKicadRoutingTools`: it skips with the probe's reason when
KiCadRoutingTools isn't set up, and fails when KICAD_ROUTING_TOOLS_REQUIRED
is set (the gate run; build ticket 53).
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import write_layer
from boardproof.toolsets import routing as routing_toolset

pytestmark = pytest.mark.usefixtures("freerouting_present")

NO_ZONE_PCB = Path(__file__).parent / "fixtures" / "simple_led.kicad_pcb"
ZONE_PCB = Path(__file__).parent / "fixtures" / "zone_obstacle" / "zone_obstacle.kicad_pcb"


def _tools() -> dict:
    mcp = MCPServer("test")
    routing_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _copy_fixture(src: Path, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    pcb = dest_dir / src.name
    shutil.copy(src, pcb)
    for suffix in (".kicad_pro", ".kicad_prl"):
        sibling = src.with_suffix(suffix)
        if sibling.is_file():
            shutil.copy(sibling, pcb.with_suffix(suffix))
    return pcb


# ---------------------------------------------------------------------------
# _pre_existing_filled_zone_report -- pure detection, no I/O beyond the
# already-loaded `PCB` object.
# ---------------------------------------------------------------------------


RUNG1_POURED_PCB = (
    Path(__file__).parent.parent / "evals" / "rung1" / "layout_run" / "07_poured" / "rung1_usbc_attiny1616.kicad_pcb"
)
_STORED_FILL = '(filled_polygon (layer "F.Cu") (pts (xy 0 0) (xy 1 0) (xy 1 1)))'


def _root(*zone_nets: str, extras: tuple[str, ...] = ()):
    """A raw board with one zone per net text, uuid z0, z1, ... (in memory, never a file)."""
    from kicad_tools.sexp import parse_string

    parts = []
    for i, n in enumerate(zone_nets):
        extra = extras[i] if i < len(extras) else ""
        parts.append(f'(zone (net "{n}") (layer "F.Cu") (uuid "z{i}") {extra})')
    return parse_string(f"(kicad_pcb (version 20260206) {''.join(parts)})")


@dataclass
class _FakeZone:
    net_name: str
    layer: str
    uuid: str = "z0"
    is_filled: bool = False
    filled_polygons: list | None = None
    keepout: object | None = None
    priority: int = 0


@dataclass
class _FakeBoard:
    zones: list


def test_report_none_when_board_has_no_zones():
    assert routing_toolset._pre_existing_filled_zone_report(_FakeBoard(zones=[]), _root()) is None


def test_report_none_for_keepout_only_zone():
    # A KiCad `(zone ... (keepout ...))` rule area -- both backends DO
    # already honor these; only copper-pour zones with stored fill are the P4-06 gap.
    board = _FakeBoard(zones=[_FakeZone(net_name="", layer="F.Cu", is_filled=False, keepout=object())])
    assert routing_toolset._pre_existing_filled_zone_report(board, _root("", extras=("(keepout)",))) is None


def test_report_none_for_unfilled_zone_definition():
    # A zone was defined (e.g. queued via ZoneGenerator) but never actually
    # filled -- no real copper exists yet, so nothing to route across.
    board = _FakeBoard(zones=[_FakeZone(net_name="GND", layer="F.Cu", is_filled=False, filled_polygons=[])])
    assert routing_toolset._pre_existing_filled_zone_report(board, _root("GND")) is None


def test_report_none_for_outline_only_fill_yes_zone():
    # kicad_tools sets Zone.is_filled=True for any `(fill yes ...)`, even when
    # the file has no stored `(filled_polygon ...)` (issue 744).
    board = _FakeBoard(zones=[_FakeZone(net_name="GND", layer="F.Cu", is_filled=True, filled_polygons=[])])
    root = _root("GND", extras=("(fill yes (thermal_gap 0.2) (thermal_bridge_width 0.2))",))
    assert routing_toolset._pre_existing_filled_zone_report(board, root) is None


def test_report_detects_filled_pour():
    board = _FakeBoard(
        zones=[
            _FakeZone(net_name="GND", layer="F.Cu", is_filled=True, filled_polygons=[[(0.0, 0.0)]], priority=1),
            _FakeZone(net_name="", uuid="z1", layer="F.Cu", is_filled=False, keepout=object()),  # ignored
        ]
    )
    report = routing_toolset._pre_existing_filled_zone_report(
        board, _root("GND", "", extras=(_STORED_FILL, "(keepout)"))
    )
    assert report is not None
    assert report["filled_zone_count"] == 1
    assert report["filled_zones"] == [{"net": "GND", "layer": "F.Cu", "priority": 1}]


def test_report_detects_legacy_fill_segments():
    board = _FakeBoard(zones=[_FakeZone(net_name="GND", layer="F.Cu", is_filled=False, filled_polygons=[])])
    root = _root("GND", extras=('(fill_segments (layer "F.Cu") (pts (xy 0 0) (xy 1 0)))',))
    report = routing_toolset._pre_existing_filled_zone_report(board, root)
    assert report is not None
    assert report["filled_zone_count"] == 1
    assert report["filled_zones"] == [{"net": "GND", "layer": "F.Cu", "priority": 0}]


def test_report_detects_keepout_zone_that_also_has_stored_fill():
    board = _FakeBoard(zones=[_FakeZone(net_name="GND", layer="F.Cu", is_filled=False, keepout=object())])
    root = _root("GND", extras=(f"(keepout) {_STORED_FILL}",))
    report = routing_toolset._pre_existing_filled_zone_report(board, root)
    assert report is not None
    assert report["filled_zone_count"] == 1
    assert report["filled_zones"] == [{"net": "GND", "layer": "F.Cu", "priority": 0}]


def test_report_names_every_layer_of_a_multi_layer_zone_with_stored_fill():
    board = _FakeBoard(zones=[_FakeZone(net_name="GND", layer="F.Cu", is_filled=False)])
    root = _root("GND", extras=(f'(layers "F.Cu" "B.Cu") {_STORED_FILL}',))
    report = routing_toolset._pre_existing_filled_zone_report(board, root)
    assert report["filled_zones"][0]["layers"] == ["F.Cu", "B.Cu"]


def test_report_on_the_real_zone_obstacle_fixture():
    from kicad_tools.schema import PCB

    board = PCB.load(ZONE_PCB)
    report = routing_toolset._pre_existing_filled_zone_report(board, write_layer.load(ZONE_PCB))
    assert report is not None
    assert report["filled_zone_count"] == 1
    assert report["filled_zones"][0]["net"] == "GND"
    assert report["filled_zones"][0]["layer"] == "F.Cu"


def test_report_none_on_the_real_rung1_outline_only_fixture():
    from kicad_tools.schema import PCB

    board = PCB.load(RUNG1_POURED_PCB)
    assert routing_toolset._pre_existing_filled_zone_report(board, write_layer.load(RUNG1_POURED_PCB)) is None


def test_report_none_on_the_plain_no_zone_fixture():
    from kicad_tools.schema import PCB

    board = PCB.load(NO_ZONE_PCB)
    assert routing_toolset._pre_existing_filled_zone_report(board, write_layer.load(NO_ZONE_PCB)) is None


# ---------------------------------------------------------------------------
# propose_route_with_retry: refuses by default, for BOTH backends, before
# either backend is ever dispatched (so this needs no Freerouting/KRT
# install at all -- the guard runs right after `PCB.load`).
# ---------------------------------------------------------------------------


def test_propose_route_refuses_with_pre_existing_filled_zone(tmp_path):
    pcb = _copy_fixture(ZONE_PCB, tmp_path)
    tools = _tools()

    result = tools["propose_route_with_retry"](str(pcb))  # default backend="freerouting"

    assert result["status"] == "incomplete", result
    assert "P4-06" in result["reason"]
    assert result["filled_zone_count"] == 1
    assert result["filled_zones"] == [{"net": "GND", "layer": "F.Cu", "priority": 1}]


def test_propose_route_refuses_for_kicad_routing_tools_backend_too(tmp_path):
    pcb = _copy_fixture(ZONE_PCB, tmp_path)
    tools = _tools()

    result = tools["propose_route_with_retry"](str(pcb), backend="kicad_routing_tools")

    assert result["status"] == "incomplete", result
    assert "P4-06" in result["reason"]
    assert result["filled_zone_count"] == 1


def _stub_out_freerouting_subprocess(monkeypatch) -> None:
    """Force a deterministic, dependency-free failure *past* DSN export
    (which needs only `kicad_tools`, already a hard dependency) so these
    guard tests never depend on whether this machine happens to have a
    real Freerouting jar configured (`test_routing_toolset.py`'s own
    end-to-end tests cover the real subprocess separately)."""

    def _stub(*args, **kwargs):
        raise routing_toolset.FreeroutingError("stubbed: no real Freerouting subprocess in this guard test")

    monkeypatch.setattr(routing_toolset, "run_freerouting", _stub)


def test_propose_route_does_not_refuse_without_zones(tmp_path, monkeypatch):
    # Guard-only check: must not trip on a board with no zones. Runs the
    # real freerouting path far enough (real DSN export) to prove the guard
    # let it through, then fails deterministically at the stubbed
    # subprocess step -- never at the P4-06 check.
    _stub_out_freerouting_subprocess(monkeypatch)
    pcb = _copy_fixture(NO_ZONE_PCB, tmp_path)
    tools = _tools()

    result = tools["propose_route_with_retry"](str(pcb))  # default backend="freerouting"

    assert result["status"] == "incomplete"
    assert "P4-06" not in result["reason"]
    assert result["reason"] == "no attempt produced a usable route"
    assert "stubbed" in result["attempts"][0]["error"]


def test_report_none_for_empty_filled_polygon_node():
    board = _FakeBoard(zones=[_FakeZone(net_name="GND", layer="F.Cu", is_filled=False, filled_polygons=[])])
    root = _root("GND", extras=('(filled_polygon (layer "F.Cu") (pts))',))
    assert routing_toolset._pre_existing_filled_zone_report(board, root) is None


def test_propose_route_does_not_refuse_on_outline_only_rung1_fixture(tmp_path, monkeypatch):
    # Rung 1's 07_poured board has a GND zone with (fill yes ...) and NO
    # stored (filled_polygon ...) (issue 744). Prove execution passes the
    # zone guard and actually reaches the Freerouting DSN export step.
    called = []

    def _export_stub(*_args, **_kwargs):
        called.append("export_dsn")
        raise routing_toolset.KicadSpecctraError("stubbed: reached DSN export")

    monkeypatch.setattr(routing_toolset, "export_dsn_with_kicad", _export_stub)
    pcb = _copy_fixture(RUNG1_POURED_PCB, tmp_path)
    tools = _tools()

    result = tools["propose_route_with_retry"](str(pcb))  # default backend="freerouting"

    assert called == ["export_dsn"]
    assert "P4-06" not in result["reason"]
    assert "could not read the board's zone nets" not in result["reason"]
    assert "stubbed: reached DSN export" in result["reason"]
    assert "filled_zones" not in result
    assert "filled_zone_count" not in result
    assert "zone_obstacle_warning" not in result


def test_propose_route_krt_does_not_refuse_on_outline_only_rung1_fixture(tmp_path, monkeypatch):
    # Same outline-only rung 1 fixture through backend="kicad_routing_tools":
    # prove execution passes the zone guard and reaches the KRT helper.
    called = []

    def _krt_stub(*_args, **_kwargs):
        called.append("krt")
        return routing_toolset._incomplete("stubbed: reached krt backend")

    monkeypatch.setattr(routing_toolset, "_propose_with_kicad_routing_tools", _krt_stub)
    pcb = _copy_fixture(RUNG1_POURED_PCB, tmp_path)
    tools = _tools()

    result = tools["propose_route_with_retry"](str(pcb), backend="kicad_routing_tools")

    assert called == ["krt"]
    assert result["reason"] == "stubbed: reached krt backend"
    assert "filled_zones" not in result
    assert "filled_zone_count" not in result
    assert "zone_obstacle_warning" not in result


def test_propose_route_acknowledged_lets_execution_proceed_past_the_guard(tmp_path, monkeypatch):
    # With the explicit opt-in, routing is allowed to proceed past the P4-06
    # guard -- proven the same dependency-free way: it reaches the real
    # DSN-export step and only then fails, at the stubbed subprocess, never
    # at the zone guard.
    _stub_out_freerouting_subprocess(monkeypatch)
    pcb = _copy_fixture(ZONE_PCB, tmp_path)
    tools = _tools()

    result = tools["propose_route_with_retry"](str(pcb), acknowledge_unmodeled_zone_risk=True)

    assert result["status"] == "incomplete"
    assert "P4-06" not in result["reason"]
    assert result["reason"] == "no attempt produced a usable route"
    assert "stubbed" in result["attempts"][0]["error"]


# ---------------------------------------------------------------------------
# Real end-to-end reproduction, gated on a real KiCadRoutingTools install
# (same pattern as test_routing_krt.py's TestRealKicadRoutingTools) --
# proves the guard's warning describes a real, not hypothetical, failure.
# ---------------------------------------------------------------------------

@pytest.mark.needs_krt  # skip with the probe's reason, or fail in the gate run (build ticket 53)
class TestRealZoneObstacleReproduction:
    def test_acknowledged_route_reproduces_a_real_short_against_the_zone(self, tmp_path):
        pcb = _copy_fixture(ZONE_PCB, tmp_path)
        tools = _tools()

        result = tools["propose_route_with_retry"](
            str(pcb),
            backend="kicad_routing_tools",
            escalation="board",
            acknowledge_unmodeled_zone_risk=True,
        )

        assert result["status"] == "pending_confirmation", result
        assert "zone_obstacle_warning" in result
        assert "P4-06" in result["zone_obstacle_warning"]

        # The real finding this guard exists for: KRT's own obstacle map
        # never blocked the GND pour, so its best attempt is expected to
        # short LED_ANODE straight onto it -- real kicad-cli DRC, not the
        # router's own log.
        best_drc = result["best_attempt_drc_summary"]
        print(f"zone-obstacle repro: {best_drc}")
        assert best_drc["violation_count"] > 0, (
            "expected a real DRC violation from routing across the pre-existing GND pour; "
            f"got a clean result -- either KRT has since started respecting zones (great, but "
            f"then this guard's default should be relaxed) or this fixture stopped reproducing it: {result}"
        )


def test_the_filled_zone_refusal_claims_nothing_unmeasured_about_freerouting(tmp_path):
    pcb = _copy_fixture(ZONE_PCB, tmp_path)
    result = _tools()["propose_route_with_retry"](str(pcb), backend="freerouting")
    assert result["status"] == "incomplete"
    assert "whether Freerouting keeps clear of it is not measured" in result["reason"]
    assert "nor the freerouting/DSN backend treats" not in result["reason"]


def test_no_text_about_stored_fill_claims_more_about_freerouting_than_was_measured():
    from boardproof import rung_backends
    from boardproof.routers import kicad_routing_tools

    texts = {
        "routing module": routing_toolset.__doc__,
        "report": routing_toolset._pre_existing_filled_zone_report.__doc__,
        "tool": _tools()["propose_route_with_retry"].__doc__,
        "krt module": kicad_routing_tools.__doc__,
        "rung refusal": rung_backends._pour_problem(ZONE_PCB),
    }
    claims = ("neither router treats", "neither treats", "neither backend's router", "neither routing backend",
              "doesn't even exist", "has the same exposure", "invisible to both", "through this backend", "both backends route", "reading both backends")
    found = [(where, claim) for where, text in texts.items() for claim in claims
             if claim in " ".join(text.split()).lower()]
    assert found == []
    assert "not measured for Freerouting" in texts["rung refusal"]


def test_the_acknowledged_warning_names_every_layer_of_a_filled_zone(tmp_path, monkeypatch):
    monkeypatch.setattr(routing_toolset, "_pre_existing_filled_zone_report", lambda _b, _r: {
        "filled_zone_count": 1,
        "filled_zones": [{"net": "GND", "layer": "F.Cu", "layers": ["F.Cu", "B.Cu"], "priority": 0}],
    })
    monkeypatch.setattr(routing_toolset, "_propose_with_kicad_routing_tools", lambda *a, **kw: {"status": "incomplete"})
    pcb = _copy_fixture(ZONE_PCB, tmp_path)
    result = _tools()["propose_route_with_retry"](
        str(pcb), backend="kicad_routing_tools", acknowledge_unmodeled_zone_risk=True)
    assert "GND/F.Cu+B.Cu" in result["zone_obstacle_warning"]


def test_the_rung_refusal_names_every_layer_of_a_filled_pour(tmp_path):
    from kicad_tools.sexp import parse_string

    from boardproof import rung_backends

    pcb = _copy_fixture(ZONE_PCB, tmp_path)
    root = write_layer.load(pcb)
    zone = next(c for c in root.children if not c.is_atom and c.name == "zone")
    at = next(i for i, c in enumerate(zone.children) if not c.is_atom and c.name == "layer")
    zone.children[at] = parse_string('(layers "F.Cu" "B.Cu")')
    write_layer.save(root, pcb)
    assert "GND/F.Cu+B.Cu" in rung_backends._pour_problem(pcb)
