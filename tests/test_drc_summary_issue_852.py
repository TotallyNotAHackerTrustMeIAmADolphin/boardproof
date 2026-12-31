"""Issue 852: the standard answer of pcb_run_drc is short and its counts are complete."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, output_detail
from boardproof.toolsets import verification

FIXTURE = Path(__file__).parent / "fixtures" / "simple_led.kicad_pcb"


def _item(net: str, n: int) -> dict:
    return {"description": f"Pad {n} [{net}] of R{n} on F.Cu", "pos": {"x": float(n), "y": 2.0}, "uuid": f"u-{net}-{n}"}


def _finding(kind: str, severity: str, n: int, **extra) -> dict:
    return {"type": kind, "severity": severity, "description": f"{kind} number {n}",
            "items": [_item("A", n), _item("B", n + 1)], **extra}


def _report() -> dict:
    violations = [_finding("silk_overlap", "warning", n) for n in range(300)]
    violations += [_finding("track_width", "error", n) for n in range(40)]
    violations += [_finding("shorting_items", "error", n) for n in range(2)]
    violations.append(_finding("clearance", "error", 900, excluded=True))
    open_links = [{"type": "unconnected_items", "severity": "error", "description": "Missing connection",
                   "items": [_item(f"NET{n % 90}", n), _item(f"NET{n % 90}", n + 1)]} for n in range(499)]
    return {"violations": violations, "unconnected_items": open_links, "schematic_parity": [],
            "ignored_checks": [], "kicad_version": "10.0.9"}


@pytest.fixture
def server(tmp_path, monkeypatch) -> MCPServer:
    monkeypatch.setenv(output_detail.ENV_VAR, str(tmp_path / "answers"))
    mcp = MCPServer("test")
    verification.build(mcp)
    return mcp


async def _call(mcp: MCPServer, name: str, **kwargs) -> dict:
    return json.loads((await mcp.call_tool(name, kwargs)).content[0].text)


@pytest.mark.asyncio
async def test_a_long_answer_is_short_counts_everything_and_lists_the_serious_findings_first(server, monkeypatch) -> None:
    monkeypatch.setattr(kicad_cli, "run_drc", lambda *a, **k: _report())
    out = await _call(server, "pcb_run_drc", pcb_path=str(FIXTURE), manufacturer="jlcpcb")

    assert output_detail.size(out) < 8000
    assert out["counts"]["violations"] == {
        "error": {"shorting_items": 2, "track_width": 40},
        "warning": {"silk_overlap": 300},
        "excluded": {"clearance": 1},
    }
    assert out["counts"]["unconnected_items"] == {"error": {"unconnected_items": 499}}
    assert (out["violation_count"], out["unconnected_count"]) == (343, 499)
    assert out["kicad_list_limit_reached"]["types"] == ["silk_overlap", "unconnected_items"]
    assert "violations" not in out and "unconnected_items" not in out  # a cut list never poses as the list

    findings = out["serious_findings"]
    assert findings["truncated"] is True and findings["of"] == 343 and findings["shown"] == len(findings["lines"]) > 4
    assert [line.split(" ")[:2] for line in findings["lines"][:3]] == [
        ["error", "shorting_items"], ["error", "shorting_items"], ["error", "track_width"]]
    assert "(0.0, 2.0) Pad 0 [A] of R0 on F.Cu" in findings["lines"][0]
    left = out["left_out"]["violations_by_type"]
    assert sum(left.values()) == 343 - findings["shown"] and left["silk_overlap"] == 300

    nets = out["open_connections_by_net"]
    assert nets["truncated"] is True and nets["nets"] == 90 and nets["connections"] == 499
    assert nets["by_net"]["NET0"] == 6
    assert out["left_out"]["open_connections"] == {
        "nets": 90 - len(nets["by_net"]), "connections": 499 - sum(nets["by_net"].values())}

    assert out["manufacturability"]["manufacturer"] == "jlcpcb"
    complete = json.loads(Path(out["full_lists"]["path"]).read_text(encoding="utf-8"))
    assert len(complete["violations"]) == 343 and len(complete["unconnected_items"]) == 499
    assert "detail=true" in out["left_out"]["how_to_see"]


@pytest.mark.asyncio
async def test_detail_gives_every_entry_in_one_call_and_names_the_file_when_that_is_too_long(server, monkeypatch) -> None:
    report = _report()
    report["violations"] = report["violations"][:30]
    report["unconnected_items"] = report["unconnected_items"][:5]
    monkeypatch.setattr(kicad_cli, "run_drc", lambda *a, **k: report)
    out = await _call(server, "pcb_run_drc", pcb_path=str(FIXTURE), detail=True)
    assert len(out["violations"]) == 30 and len(out["unconnected_items"]) == 5

    monkeypatch.setattr(kicad_cli, "run_drc", lambda *a, **k: _report())
    out = await _call(server, "pcb_run_drc", pcb_path=str(FIXTURE), detail=True)
    assert output_detail.size(out) < 8000 and out["full_lists"]["path"] and "why" in out["full_lists"]


@pytest.mark.asyncio
async def test_no_file_is_said_and_detail_then_cuts_nothing(server, monkeypatch) -> None:
    monkeypatch.setattr(kicad_cli, "run_drc", lambda *a, **k: _report())
    monkeypatch.setenv(output_detail.ENV_VAR, "relative/folder")
    out = await _call(server, "pcb_run_drc", pcb_path=str(FIXTURE))
    assert "relative" in out["full_lists"]["error"] and "path" not in out["full_lists"]
    out = await _call(server, "pcb_run_drc", pcb_path=str(FIXTURE), detail=True)
    assert len(out["violations"]) == 343 and len(out["unconnected_items"]) == 499


@pytest.mark.asyncio
async def test_an_open_connection_whose_net_is_not_read_is_not_put_on_a_net(server, monkeypatch) -> None:
    report = _report()
    report["unconnected_items"][0]["items"][1]["description"] = "Pad 1 [OTHER] of R1 on F.Cu"
    report["unconnected_items"][1]["items"][0]["description"] = "something without a net"
    monkeypatch.setattr(kicad_cli, "run_drc", lambda *a, **k: report)
    out = await _call(server, "pcb_run_drc", pcb_path=str(FIXTURE))
    nets = out["open_connections_by_net"]
    assert nets["net_not_read"] == 2 and nets["connections"] == 499


@pytest.mark.asyncio
async def test_compare_reads_the_file_of_a_short_answer_and_refuses_a_changed_or_missing_one(server, monkeypatch) -> None:
    monkeypatch.setattr(kicad_cli, "run_drc", lambda *a, **k: _report())
    short = await _call(server, "pcb_run_drc", pcb_path=str(FIXTURE))
    out = await _call(server, "compare_drc_results", baseline=short, current=short)
    assert out["summary"]["existing"] == 343 + 499 and out["summary"]["new"] == 0

    path = Path(short["full_lists"]["path"])
    held = path.read_text(encoding="utf-8")
    path.write_text(held.replace("shorting_items number 0", "shorting_items number 7"), encoding="utf-8")
    out = await _call(server, "compare_drc_results", baseline=short, current=short)
    assert out["status"] == "incomplete" and any("changed" in r for r in out["incomplete_reasons"])

    path.unlink()
    out = await _call(server, "compare_drc_results", baseline=short, current=short)
    assert out["status"] == "incomplete" and out["new"] == [] and out["existing"] == []
