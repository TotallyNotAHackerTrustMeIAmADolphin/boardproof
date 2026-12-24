"""Ticket 03 review round 1, finding 3: the routing toolset surfaces what the
router wrapper now knows (exit 3, delivered-below-requested, version check,
logged parameters). A fake `run_kicad_routing_tools` replaces the subprocess;
the diff, apply and real kicad-cli DRC downstream are real.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from mcp.server.mcpserver import MCPServer

import pytest

from boardproof.routers import kicad_routing_tools as krt
from boardproof.toolsets import routing as routing_toolset

pytestmark = pytest.mark.usefixtures("empty_kicad_config")  # issue 623

GOLDEN_PCB = Path(__file__).parent / "fixtures" / "golden_attiny1616_board" / "golden_attiny1616_board.kicad_pcb"


def _golden_copy(tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    pcb = tmp_path / GOLDEN_PCB.name
    shutil.copy(GOLDEN_PCB, pcb)
    for suffix in (".kicad_pro", ".kicad_prl"):
        sibling = GOLDEN_PCB.with_suffix(suffix)
        if sibling.is_file():
            shutil.copy(sibling, pcb.with_suffix(suffix))
    return pcb


def _tools() -> dict:
    mcp = MCPServer("test")
    routing_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _fake_runner(exit_code=0, narrowed=None, version_matches=True):
    def run(input_pcb, output_pcb, **kwargs):
        out = Path(output_pcb)
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(input_pcb, out)
        summary = {"design_rules": {"count": len(narrowed or []), "narrowed": narrowed or []}}
        log = krt.parse_route_log("", json.dumps(summary))
        violated = exit_code == 3 or bool(log["delivered_below_requested"])
        return {
            "script": "route.py", "exit_code": exit_code, "elapsed_s": 0.1, "args": ["--strict-sizes"],
            "output_pcb": str(out), "project_file_written_by_router": False, "router_overwrote_project": False,
            "project_restored": True, "stderr_tail": "", "stdout_log": "", "stderr_log": "", "stop_file": "",
            "graceful_stop_honored": False, "log": log,
            "logged_parameters": {"strict_sizes": True, "layer_costs": None, "advanced_flags": {}},
            "router_version": "0.22.0",
            "version_check": {"matches": version_matches, "pinned": "0.22.0", "live": "0.22.0",
                              "message": "router version matches snapshot" if version_matches else "router version differs"},
            "strict_sizes_violated": violated, "delivered_below_requested": log["delivered_below_requested"],
        }

    return run


def _propose(tmp_path, monkeypatch, runner):
    monkeypatch.setattr(krt, "check_availability",
                        lambda **kw: {"status": "complete", "checkout": "c", "python": "p", "grid_router_version": "x"})
    monkeypatch.setattr(krt, "run_kicad_routing_tools", runner)
    pcb = _golden_copy(tmp_path)
    return _tools()["propose_route_with_retry"](str(pcb), max_attempts=1, backend="kicad_routing_tools",
                                                escalation="board")


def test_toolset_other_nonzero_exit_is_a_router_failure_not_success(tmp_path, monkeypatch):
    result = _propose(tmp_path, monkeypatch, _fake_runner(exit_code=1))
    assert result["attempts"][0]["router_exit_status"] == "router_exit_nonzero:1"
    assert result["strict_sizes_violated"] is False


# ---- round 2, finding 1: a flagged proposal must not confirm silently ------


def test_selection_prefers_an_unflagged_attempt_on_a_tie_but_a_better_flagged_one_wins():
    rank = routing_toolset._attempt_rank
    assert rank((0, 3, 0), []) < rank((0, 3, 0), ["strict_sizes_violated"])
    assert rank((0, 2, 0), ["strict_sizes_violated"]) < rank((0, 3, 0), [])
    assert rank((0, 3, 0), ["router_exit_nonzero:1"]) > rank((0, 3, 0), [])


def test_router_flags_are_derived_from_the_attempt_record():
    flags = routing_toolset._router_flags
    assert flags({"strict_sizes_violated": False, "router_exit_status": "ok", "version_check": {"matches": True}}) == []
    assert flags({"strict_sizes_violated": True, "router_exit_status": "delivered_below_requested_size",
                  "version_check": {"matches": True}}) == ["strict_sizes_violated"]
    assert flags({"strict_sizes_violated": False, "router_exit_status": "router_exit_nonzero:1",
                  "version_check": {"matches": False}}) == ["router_exit_nonzero:1", "router_version_mismatch"]
