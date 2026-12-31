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
                   "items": [_item(f"NET{n % 200}", n), _item(f"NET{n % 200}", n + 1)]} for n in range(499)]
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
    assert nets["truncated"] is True and nets["nets"] == 200 and nets["connections"] == 499
    assert nets["by_net"]["NET0"] == 3
    assert out["left_out"]["open_connections"] == {
        "nets": 200 - len(nets["by_net"]), "connections": 499 - sum(nets["by_net"].values())}

    assert out["manufacturability"]["manufacturer"] == "jlcpcb"
    complete = json.loads(Path(out["full_lists"]["path"]).read_text(encoding="utf-8"))
    assert len(complete["violations"]) == 343 and len(complete["unconnected_items"]) == 499
    assert "detail=true" in out["full_lists"]["how_to_see"]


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


@pytest.mark.asyncio
async def test_long_fixed_fields_never_push_the_errors_out(server, monkeypatch) -> None:
    from boardproof import muted_checks

    lowered = [{"check": f"some_long_check_name_{n}", "description": "d" * 80, "severity": "ignore",
                "kicad_default": "error", "set_by": "project"} for n in range(60)]
    monkeypatch.setattr(muted_checks, "drc_settings", lambda *a, **k: {
        "lowered_checks": lowered, "off_by_default": [], "shorts_not_ruled_out": ["a pad has a local clearance " * 5] * 30,
        "incomplete_reasons": [f"reason {n} " + "x" * 200 for n in range(60)]})
    monkeypatch.setattr(kicad_cli, "run_drc", lambda *a, **k: _report())
    out = await _call(server, "pcb_run_drc", pcb_path=str(FIXTURE), manufacturer="jlcpcb")

    assert output_detail.size(out) < 8000 and out["status"] == "incomplete"
    assert out["serious_findings"]["shown"] >= 3 and out["open_connections_by_net"]["by_net"]
    for name, total in (("lowered_checks", 60), ("shorts_not_ruled_out", 30), ("incomplete_reasons", 60)):
        kept = out[name]
        assert kept[-1].endswith(" more") and len(kept) - 1 + int(kept[-1].split()[1]) == total, name
    assert out["open_connections_by_net"]["kicad_list_limit_reached"] is True


@pytest.mark.asyncio
async def test_parity_findings_are_counted_and_listed_and_safety_fields_stay(server, monkeypatch) -> None:
    report = _report()
    report["schematic_parity"] = [_finding("missing_footprint", "error", 7)]
    monkeypatch.setattr(kicad_cli, "run_drc", lambda *a, **k: report)
    out = await _call(server, "pcb_run_drc", pcb_path=str(FIXTURE))
    assert out["counts"]["schematic_parity"] == {"error": {"missing_footprint": 1}}
    assert out["serious_findings"]["of"] == 344
    assert any("missing_footprint" in line for line in out["serious_findings"]["lines"])
    assert {"lowered_checks", "design_rules"} <= out.keys()


@pytest.mark.asyncio
async def test_few_findings_keep_their_lists_and_open_connections_never_stay_as_pairs(server, monkeypatch) -> None:
    report = _report()
    report["violations"] = report["violations"][:1]
    report["unconnected_items"] = []
    monkeypatch.setattr(kicad_cli, "run_drc", lambda *a, **k: report)
    out = await _call(server, "pcb_run_drc", pcb_path=str(FIXTURE), manufacturer="jlcpcb")
    assert len(out["violations"]) == 1 and "serious_findings" not in out and output_detail.size(out) < 8000

    report["unconnected_items"] = _report()["unconnected_items"][:1]
    out = await _call(server, "pcb_run_drc", pcb_path=str(FIXTURE), manufacturer="jlcpcb")
    assert "unconnected_items" not in out and out["open_connections_by_net"]["by_net"] == {"NET0": 1}


@pytest.mark.asyncio
async def test_without_a_file_nothing_points_to_one(server, monkeypatch) -> None:
    monkeypatch.setattr(kicad_cli, "run_drc", lambda *a, **k: _report())
    monkeypatch.setenv(output_detail.ENV_VAR, "relative/folder")
    out = await _call(server, "pcb_run_drc", pcb_path=str(FIXTURE))
    assert "path" not in out["full_lists"] and "detail=true" in out["full_lists"]["how_to_see"]


@pytest.mark.asyncio
async def test_compare_reads_no_file_outside_the_answer_folder(server, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(kicad_cli, "run_drc", lambda *a, **k: _report())
    short = await _call(server, "pcb_run_drc", pcb_path=str(FIXTURE))
    moved = tmp_path / Path(short["full_lists"]["path"]).name
    Path(short["full_lists"]["path"]).rename(moved)
    short["full_lists"]["path"] = str(moved)
    out = await _call(server, "compare_drc_results", baseline=short, current=short)
    assert out["status"] == "incomplete" and out["existing"] == []


def test_a_cut_line_says_so() -> None:
    from boardproof import drc_summary

    long = _finding("clearance", "error", 1)
    long["description"] = "y" * 900
    assert drc_summary._line(long).endswith("[cut]") and len(drc_summary._line(long)) <= 600


def _strings(node, path=()):
    if isinstance(node, str):
        yield path, node
    elif isinstance(node, dict):
        for key, value in node.items():
            yield (*path, key), str(key)
            yield from _strings(value, (*path, key))
    elif isinstance(node, list):
        for value in node:
            yield from _strings(value, path)


@pytest.mark.parametrize("folder", ["absolute", "relative/folder"])
@pytest.mark.asyncio
async def test_only_full_lists_speaks_of_the_file_and_safety_sentences_are_never_cut(server, monkeypatch, folder) -> None:
    from boardproof import drc_compare, muted_checks

    if folder != "absolute":
        monkeypatch.setenv(output_detail.ENV_VAR, folder)
    long = [f"entry {n} " + "x" * 300 for n in range(60)]
    monkeypatch.setattr(muted_checks, "drc_settings", lambda *a, **k: {
        "lowered_checks": long, "off_by_default": [], "shorts_not_ruled_out": long, "incomplete_reasons": long})
    monkeypatch.setattr(verification, "read_board_design_rules", lambda *_a: {
        "status": "incomplete", "reason": "the rules file is not read " * 20, "project_file": "p" * 200,
        "custom_rules_file": "c" * 200, "warnings": long})
    monkeypatch.setattr(drc_compare, "rules_digest", lambda *_a: "d" * 200)
    monkeypatch.setattr(kicad_cli, "run_drc", lambda *a, **k: _report())
    out = await _call(server, "pcb_run_drc", pcb_path=str(FIXTURE), manufacturer="jlcpcb")

    named = [path for path, text in _strings(out)
             if path[0] != "full_lists" and ("full_lists" in text or "answer-" in text)]
    assert named == []
    assert "detail=true" in out["full_lists"]["how_to_see"]
    assert ("path" in out["full_lists"]) is (folder == "absolute")
    assert out["incomplete_reasons"][-1].startswith("and ") and out["incomplete_reasons"][-1].endswith(" more")
    assert out["not_the_gate"].endswith("only its PASS certifies the board.")
    assert out["design_rules_not_known"].endswith("so a rule may be missing from this run")
    rules = out["design_rules"]
    assert (rules["project_file"], rules["custom_rules_file"], rules["rules_digest"]) == ("p" * 200, "c" * 200, "d" * 200)


@pytest.mark.parametrize("folder", ["absolute", "relative/folder"])
@pytest.mark.parametrize("form", ["findings", "lists"])
@pytest.mark.asyncio
async def test_no_text_of_an_ordinary_short_answer_speaks_of_the_file(server, monkeypatch, folder, form) -> None:
    if folder != "absolute":
        monkeypatch.setenv(output_detail.ENV_VAR, folder)
    report = _report()
    if form == "lists":
        report["violations"], report["unconnected_items"] = report["violations"][:1], []
    monkeypatch.setattr(kicad_cli, "run_drc", lambda *a, **k: report)
    out = await _call(server, "pcb_run_drc", pcb_path=str(FIXTURE), manufacturer="jlcpcb")

    assert ("serious_findings" in out) is (form == "findings") and "findings_hold" in out["manufacturability"]
    assert [p for p, text in _strings(out) if p[0] != "full_lists" and ("full_lists" in text or "answer-" in text)] == []
