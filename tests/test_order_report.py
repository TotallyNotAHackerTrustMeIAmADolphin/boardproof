"""Issue 810: the report the owner opens beside the order files, and the check of its fingerprints.

The export and the checks are the stubs of ``test_pre_order_check``: what is tested is the page, not KiCad.
"""

from __future__ import annotations

import html
import json
import re
from pathlib import Path

import pytest
from mcp.client import Client

from boardproof import export_checks, order_report, owner_report
from boardproof import pre_order_check as poc
from boardproof.server import build_server
from boardproof.toolsets import manufacturing as mf
from tests import test_pre_order_check
from tests.test_pre_order_check import _project, _silk, _tree

stubbed = test_pre_order_check.stubbed  # the fixture: gate and export replaced


def _page(folder: Path) -> str:
    return (folder / order_report.NAME).read_text(encoding="utf-8")


def _by_name(answer: dict) -> dict:
    return {row["file"]: row["result"] for row in answer["files"]}


async def _call(tool: str, arguments: dict) -> dict:
    async with Client(build_server(), mode="auto") as client:
        await client.call_tool("load_toolset", {"name": "manufacturing"})
        answer = await client.call_tool(tool, arguments)
    return answer.structured_content or json.loads(answer.content[0].text)


def test_an_export_says_that_nothing_was_checked_and_its_check_names_what_changed(stubbed, tmp_path):
    pcb, out = _project(tmp_path), tmp_path / "order"
    result = mf._export_manufacturing_package(pcb, out, run_checks=False)
    assert result["report"] == str(out / order_report.NAME) and "owner" in result["report_note"]
    first = re.search(r'<p class="first">(.*?)</p>', _page(out)).group(1)
    assert first == html.escape(order_report.SWITCHED_OFF)
    assert "no check of the board was run" in _page(out) and str(tmp_path) not in _page(out)

    same = mf._export_manufacturing_package(pcb, out, check_report=True)
    assert same["status"] == "matches", same
    assert set(_by_name(same)) == {pcb.name, "bom_jlcpcb.csv", "cpl_jlcpcb.csv", "gerbers/gerbers.zip"}

    _silk(pcb, "changed after the export")
    (out / "bom_jlcpcb.csv").write_text("other\n", encoding="utf-8")
    (out / "cpl_jlcpcb.csv").unlink()
    (out / "extra.gbr").write_text("x", encoding="utf-8")
    changed = mf._export_manufacturing_package(pcb, out, check_report=True)
    assert changed["status"] == "does_not_match"
    assert _by_name(changed) == {pcb.name: "does not match", "bom_jlcpcb.csv": "does not match",
                                 "cpl_jlcpcb.csv": "does not match", "gerbers/gerbers.zip": "matches",
                                 "extra.gbr": "does not match"}


def test_a_check_without_a_readable_report_is_incomplete_and_takes_no_export_option(tmp_path):
    pcb = _project(tmp_path)
    assert mf._export_manufacturing_package(pcb, tmp_path / "none", check_report=True)["status"] == "incomplete"
    (tmp_path / order_report.NAME).write_text("<html>someone else's page</html>", encoding="utf-8")
    assert mf._export_manufacturing_package(pcb, tmp_path, check_report=True)["status"] == "incomplete"
    before = _tree(tmp_path)
    for other in ({"lcsc_overrides": {"R1": "C1"}}, {"run_checks": False}, {"subtract_soldermask": True}, {"manufacturer": "pcbway"},
                  {"schematic_path": "x.kicad_sch"}, {"position_offsets": {}}, {"rotation_corrections": {}}):
        refused = mf._export_manufacturing_package(pcb, tmp_path, check_report=True, **other)
        assert refused["status"] == "refused" and next(iter(other)) in refused["reason"], other
    assert _tree(tmp_path) == before


def test_an_older_report_is_replaced_or_the_export_refuses_by_name(tmp_path):
    pcb, out = _project(tmp_path), tmp_path / "order"
    out.mkdir()
    (out / order_report.NAME).write_text("old report", encoding="utf-8")
    assert mf.export_manufacturing_package(pcb, out)["status"] == "ok"  # an internal export writes none, and leaves none
    assert not (out / order_report.NAME).exists()

    blocked = tmp_path / "blocked"
    (blocked / order_report.NAME).mkdir(parents=True)
    refused = mf._export_manufacturing_package(pcb, blocked)
    assert refused["status"] == "refused" and order_report.NAME in refused["reason"]
    assert [p.name for p in blocked.iterdir()] == [order_report.NAME]


def test_a_report_that_cannot_be_written_is_said(stubbed, tmp_path, monkeypatch):
    def fail(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(order_report.os, "replace", fail)
    result = mf._export_manufacturing_package(_project(tmp_path), tmp_path / "order", run_checks=False)
    assert result["report"] is None and result["status"] == "partial"
    assert "could not be written" in result["report_note"] and result["report_note"] in result["errors"]
    assert not list((tmp_path / "order").glob("*report*"))


@pytest.mark.asyncio
async def test_the_pre_order_check_writes_every_entry_into_the_report(stubbed, tmp_path):
    pcb, out = _project(tmp_path), tmp_path / "order"
    stubbed["gate"] = {"verdict": "FAIL", "runs": 1, "warnings": [], "lowered_checks": [], "violations": [],
                       "rule_loosening": {"status": "none_found"}, "incomplete_reasons": [],
                       "unconnected": [{"net": f"/<script>{n}"} for n in range(9)]}
    result = await _call("run_pre_order_check", {"pcb_path": str(pcb), "output_dir": str(out), "parity": "required"})
    assert result["report"] == str(out / order_report.NAME) and "owner" in result["report_note"]
    page = _page(out)
    entries = result["tell_the_owner"]["entries"]
    assert entries and all(html.escape(e) in page for e in entries)
    assert html.escape("/<script>8") in page  # all nine nets, in the sentence in full
    assert "<script>8" not in page and "FAIL. The main check found faults." in page
    assert "Nothing was checked" not in page and "ready to order" not in page.lower()
    checked = await _call("export_manufacturing_package", {"pcb_path": str(pcb), "output_dir": str(out), "check_report": True})
    assert checked["status"] == "matches", checked


def test_a_check_that_failed_stands_in_the_report_and_is_no_pass(stubbed, tmp_path, monkeypatch):
    pcb, out = _project(tmp_path), tmp_path / "order"
    stubbed["gate"] = {"verdict": "INCOMPLETE", "runs": 0, "incomplete_reasons": ["kicad-cli timed out"], "unconnected": [],
                       "violations": []}
    monkeypatch.setattr(poc, "_revision", lambda *_a, **_k: 1 / 0)
    full: list[str] = []
    token = owner_report.FULL_SINK.set(full)
    try:
        result = poc.run_pre_order_check(pcb, out, parity="required")
    finally:
        owner_report.FULL_SINK.reset(token)
    content = order_report.Content(verdict="INCOMPLETE", entries=result["tell_the_owner"]["entries"], full=full)
    page = order_report.publish(pcb, out, board_sha=order_report.sha256(pcb), files=[], content=content).read_text("utf-8")
    assert "INCOMPLETE. The main check could not finish" in page
    assert "kicad-cli timed out" in page and "Revision marking could not be completed" in page
    assert len(full) == len(content.entries)


def test_project_text_is_escaped_and_no_folder_of_this_machine_is_named(tmp_path, monkeypatch):
    pcb = _project(tmp_path)
    monkeypatch.setattr(order_report, "_board_facts", lambda _copy: {"title": "<script>alert(1)</script>", "rev": "", "date": ""})
    elsewhere = "/" + "/".join(("ho" + "me", "somebody", "lib", "y.kicad_sym"))  # built here: the publish check refuses the literal
    windows = "\\".join(["C:", "Users", "me", "z.txt"])
    said = f"no schematic at {tmp_path / 'project' / 'x.kicad_sch'}, nor at {elsewhere} or {windows}"
    content = order_report.Content(entries=[said, "Net /Power/VCC is open."], full=[])
    page = order_report.publish(pcb, tmp_path / "order", board_sha=order_report.sha256(pcb), files=[], content=content)
    text = page.read_text(encoding="utf-8")
    assert "<script>alert" not in text and "&lt;script&gt;alert(1)" in text
    assert str(tmp_path) not in text and "somebody" not in text and "Users" not in text
    assert "no schematic at x.kicad_sch" in text and "y.kicad_sym" in text and "/Power/VCC" in text
    assert "default-src &#x27;none&#x27;" not in text and "default-src 'none'" in text
    assert not re.search(r'(?:src|href)="(?!data:)', text)


def test_a_board_that_changed_while_it_ran_is_not_fingerprinted(tmp_path):
    pcb = _project(tmp_path)
    content = order_report.Content(entries=[])
    order_report.publish(pcb, tmp_path / "order", board_sha="0" * 64, files=[], content=content)
    assert "changed or could not be read" in _page(tmp_path / "order")
    assert mf._export_manufacturing_package(pcb, tmp_path / "order", check_report=True)["status"] == "does_not_match"


def test_the_sentences_name_no_tool_and_no_field():
    said = owner_report.section([
        "A: check_project is incomplete (check_vias_in_pads); call pin_rule_baseline before it, see lowered_checks.",
        "B: propose_zone_refill / confirm_zone_refill (routing toolset) fill it (items.board_gate).",
    ])["entries"]
    text = " ".join(said)
    assert not [n for n in owner_report.tool_names() if "_" in n and n in text], text
    assert "lowered_checks" not in text and "items." not in text and "toolset" not in text
    assert "run_pre_order_check" in owner_report.tool_names() and "verify_board" in owner_report.tool_names()


def test_an_export_runs_the_checks_on_its_own_files_and_a_finding_does_not_stop_it(tmp_path):
    pcb, out = _project(tmp_path), tmp_path / "order"
    before = _tree(pcb.parent)
    result = mf._export_manufacturing_package(pcb, out)
    assert result["status"] == "ok" and "checks_incomplete" not in result, result
    entries = result["tell_the_owner"]["entries"]
    page = _page(out)
    assert entries and all(html.escape(e) in page for e in entries)
    assert any("No part number" in e for e in entries) and not any("could not be made" in e for e in entries)
    assert "Nothing was checked" not in page and "PASS. The main check" not in page  # no rules were pinned
    assert _tree(pcb.parent) == before
    assert sorted(_tree(out)) == ["boardproof_report.html", "bom_jlcpcb.csv", "cpl_jlcpcb.csv", "gerbers/gerbers.zip"]


def test_checks_over_the_time_limit_leave_the_files_and_say_so_first(tmp_path, monkeypatch):
    monkeypatch.setattr(export_checks, "LIMIT_S", 0.2)
    pcb, out = _project(tmp_path), tmp_path / "order"
    result = mf._export_manufacturing_package(pcb, out)
    assert result["status"] == "ok" and (out / "bom_jlcpcb.csv").is_file()
    said = result["checks_incomplete"]
    assert "time limit" in said and "Main board check" in said.split("Not finished:")[1]
    first = re.search(r'<p class="first">(.*?)</p>', _page(out)).group(1)
    assert first == html.escape(said)
    assert any("could not be completed" in e and "time limit" in e for e in result["tell_the_owner"]["entries"])


def test_what_finished_before_the_limit_is_kept(tmp_path):
    finding = {"state": "findings", "reasons": ["2 holes in pads of U1"]}
    said = export_checks._partial({"graded": {}, "vias_in_pads": finding},
                                  {"pcb_path": str(_project(tmp_path)), "manufacturer": "jlcpcb"}, "the limit was reached")
    assert said.finished == ["Holes in solder pads"] and "Parts list" in said.unfinished
    assert any("2 holes in pads of U1" in e for e in said.entries)
    assert any("Parts list" in e and "the limit was reached" in e for e in said.entries)
