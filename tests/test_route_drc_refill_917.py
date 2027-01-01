"""The counts of a route proposal and of ``confirm_route`` come from a DRC that refills the zones (issue 917).

``zone_obstacle`` has a filled GND pour between the two LED_ANODE pads. A track across it is clean once the zones are
refilled, and breaks the clearance against the fill stored in the file.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import checkpoint, kicad_cli, net_propagation, write_layer
from boardproof.routers import kicad_routing_tools as krt
from boardproof.toolsets import routing

FIXTURE = Path(__file__).parent / "fixtures" / "zone_obstacle" / "zone_obstacle.kicad_pcb"

# Board-local mm. ACROSS runs from R1 pad 2 to D1 pad 2, around D1 pad 1 and through the pour; SHORT joins R1's two pads (two nets).
ACROSS = [{"start": a, "end": b, "width_mm": 0.25, "layer": "F.Cu", "net": "LED_ANODE"}
          for a, b in zip([[13.5, 8.0], [13.5, 12.5], [21.27, 12.5]], [[13.5, 12.5], [21.27, 12.5], [21.27, 10.0]], strict=True)]
SHORT = {"start": [11.5, 8.0], "end": [13.5, 8.0], "width_mm": 0.25, "layer": "F.Cu", "net": "LED_ANODE"}


def _board(tmp_path: Path) -> Path:
    pcb = tmp_path / FIXTURE.name
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_prl"):
        shutil.copyfile(FIXTURE.with_suffix(suffix), pcb.with_suffix(suffix))
    return pcb


def _tools() -> dict:
    mcp = MCPServer("test")
    routing.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _parked(pcb: Path, *specs: dict) -> str:
    bound, refusal = checkpoint.bind_project(pcb)
    assert refusal is None, refusal
    return routing._register_proposal(pcb, list(specs), [], bound=bound)


def _stored_fills(pcb: Path) -> list[str]:
    zones = [c for c in write_layer.load(pcb).children if not c.is_atom and c.name == "zone"]
    return [repr(c) for z in zones for c in z.children if not c.is_atom and c.name == "filled_polygon"]


def _errors(report: dict) -> list[str]:
    return sorted(v["type"] for v in report["violations"] if v["severity"] == "error")


def _stub_router(monkeypatch: pytest.MonkeyPatch, *attempts: list[dict]) -> None:
    """KiCadRoutingTools replaced: attempt N "routes" the Nth list of traces (the last one from then on)."""
    left = list(attempts)
    monkeypatch.setattr(krt, "check_availability", lambda: {"status": "complete"})
    monkeypatch.setattr(krt, "run_kicad_routing_tools", lambda *_a, **_k: {"exit_code": 0, "elapsed_s": 0, "log": {}})
    monkeypatch.setattr(krt, "route_delta", lambda *_a: {
        "trace_specs": left.pop(0) if len(left) > 1 else left[0], "via_specs": [],
        "removed_segment_count": 0, "removed_via_count": 0})
    monkeypatch.setattr(routing, "lost_copper", lambda *_a: [])  # the stub router writes no routed copy


def _propose(pcb: Path, **more: Any) -> dict:
    return _tools()["propose_route_with_retry"](
        str(pcb), backend="kicad_routing_tools", acknowledge_unmodeled_zone_risk=True, **{"max_attempts": 1, **more})


def _no_refill(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(path: Any) -> tuple:
        raise kicad_cli.KicadCliError("the refill failed")

    monkeypatch.setattr(net_propagation, "drc_with_comparison", run)


def _fake_report(monkeypatch: pytest.MonkeyPatch, report: dict) -> None:
    """The counted report replaced; the net comparison of that run found nothing (issue 927)."""
    clean = {"status": "complete", "net_differences": 0}
    monkeypatch.setattr(net_propagation, "drc_with_comparison", lambda _path: (dict(report), clean))


def test_the_stored_fill_alone_reports_errors_the_refill_does_not(tmp_path: Path) -> None:
    """The premise, measured: without it the tests below prove nothing."""
    pcb = _board(tmp_path)
    routing._apply_specs(pcb, ACROSS, [])
    assert "clearance" in _errors(kicad_cli.run_drc(pcb))
    assert _errors(kicad_cli.run_drc(pcb, refill_zones=True)) == []


def test_a_proposal_counts_against_refilled_zones(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _board(tmp_path)
    before = pcb.read_bytes()
    _stub_router(monkeypatch, ACROSS)
    result = _propose(pcb)
    assert result["status"] == "pending_confirmation", result
    assert result["best_attempt_drc_summary"]["error_count"] == 0, result
    assert result["attempts"][0]["clearance_errors"] == 0
    assert result["drc_before"]["error_count"] == 0, result
    assert "zone fill" in result["zone_fill_note"]
    assert pcb.read_bytes() == before


def test_a_real_error_of_the_route_is_still_counted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _board(tmp_path)
    _stub_router(monkeypatch, [SHORT])
    result = _propose(pcb)
    best = result["best_attempt_drc_summary"]
    assert best["short_count"] > 0 and best["error_count"] > 0, result
    assert result["drc_before"]["error_count"] == 0, result


def test_confirm_counts_against_refilled_zones_and_writes_no_fill(tmp_path: Path) -> None:
    pcb = _board(tmp_path)
    fills = _stored_fills(pcb)
    assert fills
    done = _tools()["confirm_route"](str(pcb), _parked(pcb, *ACROSS))
    assert done["status"] == "confirmed", done
    assert done["drc_before"]["error_count"] == 0 and done["drc_after"]["error_count"] == 0, done
    assert "zone fill" in done["zone_fill_note"]
    assert _stored_fills(pcb) == fills


def test_confirm_tells_the_boards_old_errors_from_the_routes(tmp_path: Path) -> None:
    pcb = _board(tmp_path)
    routing._apply_specs(pcb, [SHORT], [])
    old = len(_errors(kicad_cli.run_drc(pcb, refill_zones=True)))
    assert old
    done = _tools()["confirm_route"](str(pcb), _parked(pcb, *ACROSS))
    assert done["drc_before"]["error_count"] == old == done["drc_after"]["error_count"], done


def test_confirm_still_counts_a_real_error(tmp_path: Path) -> None:
    pcb = _board(tmp_path)
    done = _tools()["confirm_route"](str(pcb), _parked(pcb, SHORT))
    assert done["drc_before"]["error_count"] == 0 < done["drc_after"]["error_count"], done


def test_a_failed_refill_gives_no_proposal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _board(tmp_path)
    _stub_router(monkeypatch, ACROSS)
    _no_refill(monkeypatch)
    result = _propose(pcb)
    assert result["status"] == "incomplete" and "the refill failed" in result["reason"], result
    assert "revision_token" not in result


def test_a_confirm_whose_refill_fails_is_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _board(tmp_path)
    token = _parked(pcb, *ACROSS)
    _no_refill(monkeypatch)
    done = _tools()["confirm_route"](str(pcb), token)
    assert done["status"] == "incomplete" and "the refill failed" in done["reason"], done
    assert done["traces_applied"] == 3
    for key in ("drc_before", "drc_after"):
        assert done[key]["status"] == "incomplete" and "error_count" not in done[key], done


@pytest.mark.parametrize("report", [{}, {"violations": []}, {"unconnected_items": []}, {"violations": None, "unconnected_items": []}])
def test_a_report_without_its_lists_is_not_a_clean_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report: dict) -> None:
    pcb = _board(tmp_path)
    token = _parked(pcb, *ACROSS)
    _fake_report(monkeypatch, report)
    done = _tools()["confirm_route"](str(pcb), token)
    assert done["status"] == "incomplete" and done["drc_after"]["status"] == "incomplete", done


def _report(clearance_errors: int = 0) -> dict:
    return {"violations": [{"type": "clearance", "severity": "error"}] * clearance_errors, "unconnected_items": []}


def test_a_count_at_kicads_limit_is_named_at_least(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _board(tmp_path)
    token = _parked(pcb, *ACROSS)
    _fake_report(monkeypatch, _report(499))
    done = _tools()["confirm_route"](str(pcb), token)
    for key in ("drc_before", "drc_after"):
        assert done[key]["error_count"] == 499 and "at least" in done[key]["at_least"], done
        assert "clearance" in done[key]["at_least"]


def test_a_count_below_the_limit_is_not(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _board(tmp_path)
    token = _parked(pcb, *ACROSS)
    _fake_report(monkeypatch, _report(498))
    done = _tools()["confirm_route"](str(pcb), token)
    assert "at_least" not in done["drc_after"], done


def test_an_error_is_what_the_gate_calls_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _board(tmp_path)
    token = _parked(pcb, *ACROSS)
    found = [{"type": "clearance", "severity": "warning"},  # a copper check: an error whatever its severity
             {"type": "silk_overlap", "severity": "warning"},
             {"type": "silk_overlap", "severity": "error", "excluded": True},  # the gate has no waivers
             {"type": "silk_overlap"}]  # no severity: not known to be harmless
    _fake_report(monkeypatch, {"violations": found, "unconnected_items": []})
    done = _tools()["confirm_route"](str(pcb), token)
    assert done["drc_after"]["error_count"] == 3 and done["drc_after"]["violation_count"] == 4, done


def test_lists_of_another_type_are_not_a_clean_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _board(tmp_path)
    token = _parked(pcb, *ACROSS)
    _fake_report(monkeypatch, {"violations": {}, "unconnected_items": {}})
    done = _tools()["confirm_route"](str(pcb), token)
    assert done["status"] == "incomplete" and "error_count" not in done["drc_after"], done


def test_a_board_changed_during_the_drc_before_the_write_is_not_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _board(tmp_path)
    token = _parked(pcb, *ACROSS)
    real, saved = routing._drc_of_board, []

    def drc(path: str) -> dict:
        if not saved:
            routing._apply_specs(pcb, [SHORT], [])  # the user saves the board meanwhile
            saved.append(pcb.read_bytes())
        return real(path)

    monkeypatch.setattr(routing, "_drc_of_board", drc)
    done = _tools()["confirm_route"](str(pcb), token)
    assert done.get("code") == "proposal_stale" and pcb.read_bytes() == saved[0], done


def _stub_freerouting(monkeypatch: pytest.MonkeyPatch, pcb: Path) -> None:
    monkeypatch.setattr(routing, "_freerouting_problem", lambda *_a: None)
    monkeypatch.setattr(routing, "export_dsn_with_kicad", lambda *_a: {"exporter": "t", "snapshot_pcb": str(pcb)})
    monkeypatch.setattr(routing, "_freerouting_attempt", lambda *_a, **_k: {
        "freerouting_log": {}, "import": {}, "trace_specs": ACROSS, "via_specs": [], "expected_copper": None, "lost_copper": []})


def _propose_freerouting(pcb: Path, **more: Any) -> dict:
    return _tools()["propose_route_with_retry"](str(pcb), acknowledge_unmodeled_zone_risk=True, **more)


def test_a_freerouting_proposal_counts_against_refilled_zones(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _board(tmp_path)
    _stub_freerouting(monkeypatch, pcb)
    result = _propose_freerouting(pcb, max_attempts=1)
    assert result["status"] == "pending_confirmation", result
    assert result["drc_before"]["error_count"] == 0 == result["best_attempt_drc_summary"]["error_count"], result
    assert "zone fill" in result["zone_fill_note"] and "comparison_note" not in result


def test_a_failed_refill_gives_no_freerouting_proposal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _board(tmp_path)
    _stub_freerouting(monkeypatch, pcb)
    _no_refill(monkeypatch)
    result = _propose_freerouting(pcb)
    assert result["status"] == "incomplete" and "before the route" in result["reason"], result
    assert "revision_token" not in result


def test_cut_lists_are_named_on_the_freerouting_ranking_and_diagnosis(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _board(tmp_path)
    _stub_freerouting(monkeypatch, pcb)
    left = [_open(499, 2), _open(499, 1)]
    monkeypatch.setattr(routing, "_drc_summary", lambda _p: left.pop(0))
    monkeypatch.setattr(routing, "_plan_next_attempt", lambda *_a: {"label": "again", "reason": "test"})
    result = _propose_freerouting(pcb, max_attempts=2)
    assert result["attempts_tried"] == 2 and "at least" in result["comparison_note"], result
    assert "at least" in result["best_attempt_diagnosis"]["at_least"], result


def _open(pcb_errors: int, unconnected: int) -> dict:
    violations = [{"type": "clearance", "severity": "error"}] * pcb_errors
    return {"violations": violations, "violation_count": len(violations), "unconnected_count": unconnected, "short_count": 0,
            "at_least": "KiCad stops listing clearance at its limit: a count that holds them means at least that many"}


def test_cut_lists_do_not_rank_attempts_silently(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two attempts at KiCad's limit: which has fewer errors is not known, and the answer says so."""
    pcb = _board(tmp_path)
    _stub_router(monkeypatch, ACROSS)
    left = [_open(499, 2), _open(499, 1)]
    monkeypatch.setattr(routing, "_drc_summary", lambda _p: left.pop(0))
    monkeypatch.setattr(routing, "_diagnose_krt_routing", lambda *_a: {"categories": [
        {"category": "unrouted_net", "routing_adjustable": True}]})
    result = _propose(pcb, max_attempts=2)
    assert result["attempts_tried"] == 2 and "at least" in result["comparison_note"], result


def test_a_rerun_with_a_cut_clearance_list_is_not_taken(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The rerun lists 499 as the first attempt does: that it has no more is not proven."""
    pcb = _board(tmp_path)
    _stub_router(monkeypatch, ACROSS)
    left = [_open(499, 2), _open(499, 1)]
    monkeypatch.setattr(routing, "_drc_summary", lambda _p: left.pop(0))
    monkeypatch.setattr(routing, "_diagnose_krt_routing", lambda *_a: {"categories": []})
    monkeypatch.setattr(krt, "net_clearance_flags", lambda *_a: {"flag": 1})
    monkeypatch.setattr(krt, "net_clearances", lambda *_a: {"a": 0.1, "b": 0.2})
    result = _propose(pcb)
    assert result["best_attempt"] == 1 and "not proven" in result["attempts"][1]["not_eligible"], result
