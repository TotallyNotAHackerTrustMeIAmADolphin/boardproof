"""Issue 810: the report the owner opens beside the order files, and the check of its fingerprints.

The export and the checks are the stubs of ``test_pre_order_check``: what is tested is the page, not KiCad.
"""

from __future__ import annotations

import asyncio
import html
import json
import re
from pathlib import Path

import pytest
from mcp.client import Client

from boardproof import export_checks, order_report, own_checks, own_warnings, owner_report
from boardproof import pre_order_check as poc
from boardproof.server import build_server
from boardproof.toolsets import manufacturing as mf
from tests import test_pre_order_check
from tests.test_pre_order_check import _project, _silk, _title, _tree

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
    entries = owner_report.every_entry(result["tell_the_owner"])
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
    content = order_report.Content(verdict="INCOMPLETE", entries=owner_report.every_entry(result["tell_the_owner"]), told=full)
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
    content = order_report.Content(entries=[owner_report.Said(said, kind="narrow"), "Net /media/SDA on net add_traces is open."])
    page = order_report.publish(pcb, tmp_path / "order", board_sha=order_report.sha256(pcb), files=[], content=content)
    text = page.read_text(encoding="utf-8")
    assert "<script>alert" not in text and "&lt;script&gt;alert(1)" in text
    assert str(tmp_path) not in text and "no schematic at" not in text  # the whole sentence is left out, never edited
    assert html.escape(order_report.WITHHELD) in text and "Tracks narrower than planned" in text and "<b>1</b>Small, or" in text
    assert "Net /media/SDA on net add_traces is open." in text and "Further finding" in text
    assert "default-src &#x27;none&#x27;" not in text and "default-src 'none'" in text
    assert not re.search(r'(?:src|href)="(?!data:)', text)


def test_a_board_that_changed_while_it_ran_is_not_fingerprinted(tmp_path):
    pcb = _project(tmp_path)
    content = order_report.Content(entries=[])
    order_report.publish(pcb, tmp_path / "order", board_sha="0" * 64, files=[], content=content)
    assert "changed or could not be read" in _page(tmp_path / "order")
    assert mf._export_manufacturing_package(pcb, tmp_path / "order", check_report=True)["status"] == "does_not_match"


def test_no_sentence_is_rewritten_and_the_plain_form_is_taken_where_one_is_written():
    said = owner_report.section([
        "net zone_fill, /verify_board_EN, power_nets, on net add_traces",
        owner_report.Said("call pin_rule_baseline first", owner="the rules were not recorded"),
    ])["entries"]
    assert said == ["net zone_fill, /verify_board_EN, power_nets, on net add_traces", "the rules were not recorded"]
    packed = owner_report.pack({"reasons": [owner_report.Said("a", owner="b", kind="c")]})
    back = owner_report.unpack(json.loads(json.dumps(packed)))["reasons"][0]
    assert (str(back), back.owner, back.kind) == ("a", "b", "c")


def test_every_kind_of_sentence_has_a_group_and_a_short_headline():
    source = Path(owner_report.__file__).read_text(encoding="utf-8")
    kinds = set(re.findall(r'kind="([a-z_]+)"', source)) | {"switched_off", "turned_down", "edge_on", "edge_close", "edge_maybe", "edge_within"}
    told = {k.name for k in (*own_warnings.KINDS, *own_checks.FURTHER) if k.consequence}
    told |= {name for name, consequence in own_checks.IGNORED_CHECKS.items() if consequence}
    kinds |= {f"own:{name}" for name in told} | {f"item:{name}:{how}:{end}" for name in poc.ITEMS if name != "board_gate"
                                                  for how in ("found", "unrun") for end in ("stands", "small", "unknown")}
    assert not sorted(kinds - set(order_report.KINDS))
    assert all(2 <= len(headline.split()) <= 5 for _, headline in order_report.KINDS.values())


def test_the_page_groups_folds_and_says_a_problem_once(tmp_path):
    pcb, out = _project(tmp_path), tmp_path / "order"
    names = ", ".join(f"C{n}" for n in range(30))
    entries = [owner_report.Said(f"Parts without a number: {names}.", kind="item:bom_fields:found:small"),
               owner_report.Said("1 connection(s) are missing, on +5V.", kind="unconnected"),
               "Order files: 3 in the placement file but not in the BOM: W1, W2, W3."]
    content = order_report.Content(entries=entries, problems=["3 part(s) are in the placement file but not in the BOM: W1, W2, W3",
                                                              "something only the export says"])
    (out / "old").mkdir(parents=True)
    (out / "old" / "bom_pcbway.csv").write_text("x", encoding="utf-8")
    page = order_report.publish(pcb, out, board_sha=order_report.sha256(pcb), files=[], content=content).read_text("utf-8")
    assert page.index("Connections are missing") < page.index("Gaps in parts list")
    assert "<b>2</b>Stands against an order" in page and "<b>1</b>Small, or" in page and "<b>0</b>Not known" in page
    assert "C0, C1, C2, C3, C4 and 25 more." in page and f"<details><summary>Show all of it</summary><p>Parts without a number: {names}." in page
    assert page.count("in the placement file but not in the BOM") == 1 and "something only the export says" in page
    assert "old/bom_pcbway.csv" in page and "Do not send them" in page


def test_a_linked_folder_and_a_file_outside_are_not_passed_over(tmp_path):
    pcb, out = _project(tmp_path), tmp_path / "order"
    content = order_report.Content(entries=[])
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "x.gbr").write_text("x", encoding="utf-8")
    out.mkdir()
    (out / "bom.csv").write_text("x", encoding="utf-8")
    order_report.publish(pcb, out, board_sha=order_report.sha256(pcb), files=[out / "bom.csv"], content=content)
    assert order_report.check(pcb, out)["status"] == "matches"
    (out / "linked").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    assert _by_name(order_report.check(pcb, out))["linked/x.gbr"] == "does not match"
    page = _page(out)
    for name in (str(tmp_path / "elsewhere" / "x.gbr"), "../elsewhere/x.gbr"):
        (out / order_report.NAME).write_text(page.replace('"bom.csv"', json.dumps(name)), encoding="utf-8")
        assert order_report.check(pcb, out)["status"] == "incomplete"
    block = re.search(r'<script type="application/json".*?</script>', page).group(0)
    (out / order_report.NAME).write_text(page.replace(block, block + block), encoding="utf-8")
    assert order_report.check(pcb, out)["status"] == "incomplete"


def test_a_file_in_place_of_the_folder_is_refused_with_its_own_reason(tmp_path):
    (tmp_path / "f").write_text("x", encoding="utf-8")
    assert order_report.remove_older(tmp_path / "f").startswith("output_dir is not a folder")


def test_only_the_exported_files_count_and_older_ones_in_the_project_are_named(tmp_path):
    pcb = _project(tmp_path)
    out = tmp_path / "order"
    out.mkdir()
    (out / "new.csv").write_text("new", encoding="utf-8")
    (out / "stray.csv").write_text("stray", encoding="utf-8")
    assert poc._collected({"bom": str(out / "new.csv")})["names"] == ["new.csv"]
    assert poc._just_written(pcb, out)["state"] == "no_findings"
    (pcb.parent / "bom_old.csv").write_text("old", encoding="utf-8")
    said = poc._just_written(pcb, out)
    assert said["state"] == "incomplete" and "bom_old.csv" in said["reasons"][0]


def test_a_half_written_line_of_the_child_is_left_out(tmp_path):
    (tmp_path / "parts.jsonl").write_text('["a", 1]\n["b", ', encoding="utf-8")
    assert export_checks._read_parts(tmp_path / "parts.jsonl") == {"a": 1}


def test_the_child_leads_its_own_process_group(tmp_path, monkeypatch):
    started: dict = {}

    def popen(*_a, **kwargs):
        started.update(kwargs)
        raise OSError("not started")

    monkeypatch.setattr(export_checks.subprocess, "Popen", popen)
    said = export_checks.run(_project(tmp_path), tmp_path, {}, manufacturer="jlcpcb", schematic_path=None)
    assert started["start_new_session"] is (export_checks.os.name != "nt")
    assert said.stopped and "could not be run" in said.stopped


def test_a_run_without_its_list_says_that_it_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(poc, "run_pre_order_check", lambda *_a, **_k: {"items": {}, "status": "findings"})
    out = tmp_path / "order"
    out.mkdir()

    async def go():
        return await _call("run_pre_order_check", {"pcb_path": str(_project(tmp_path)), "output_dir": str(out),
                                                   "parity": "required"})

    asyncio.run(go())
    assert html.escape(mf._NO_LIST) in _page(out)


def test_an_export_runs_the_checks_on_its_own_files_and_a_finding_does_not_stop_it(tmp_path):
    pcb, out = _project(tmp_path), tmp_path / "order"
    before = _tree(pcb.parent)
    result = mf._export_manufacturing_package(pcb, out)
    assert result["status"] == "ok" and "checks_incomplete" not in result, result
    entries = owner_report.every_entry(result["tell_the_owner"])
    page = _page(out)
    assert entries and all(html.escape(e) in page for e in entries)
    assert any("No part number" in e for e in entries) and not any("could not be made" in e for e in entries)
    assert "the design rules were not recorded before the work" in page and "pin_rule_baseline" not in " ".join(entries)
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
    assert any("could not be completed" in e and "time limit" in e for e in owner_report.every_entry(result["tell_the_owner"]))


def test_what_finished_before_the_limit_is_kept(tmp_path):
    finding = {"state": "findings", "reasons": ["2 holes in pads of U1"]}
    said = export_checks._partial({"graded": {}, "vias_in_pads": finding},
                                  {"pcb_path": str(_project(tmp_path)), "manufacturer": "jlcpcb"}, "the limit was reached")
    assert said.finished == ["Holes in solder pads"] and "Parts list" in said.unfinished
    assert any("2 holes in pads of U1" in e for e in said.entries)
    assert any("Parts list" in e and "the limit was reached" in e for e in said.entries)


def test_a_finding_at_the_board_edge_survives_a_run_that_did_not_finish(tmp_path):
    finding = {"state": "findings", "reasons": ["2 copper item(s) reach past the board outline"]}
    said = export_checks._partial({"graded": {}, "copper_to_edge": finding},
                                  {"pcb_path": str(_project(tmp_path)), "manufacturer": "jlcpcb"}, "the limit was reached")
    assert any("reach past the board outline" in e for e in said.entries)
    assert [row for row in said.told if row[0] == "item:copper_to_edge:found:stands"]
    assert "The design rules against the fab's limits were not checked." in said.not_known  # nothing against the edge finding


def test_why_the_checks_stopped_holds_no_message_of_an_exception(tmp_path, monkeypatch):
    monkeypatch.setattr(export_checks, "_worker_command", lambda: [str(tmp_path / "no-such-program")])
    said = export_checks.run(_project(tmp_path), tmp_path, {}, manufacturer="jlcpcb", schematic_path=None)
    assert "FileNotFoundError" in said.stopped and str(tmp_path) not in said.stopped


def test_the_checks_of_an_export_read_only_the_files_it_names(stubbed, tmp_path):
    pcb, out = _project(tmp_path), tmp_path / "order"
    out.mkdir()
    (out / "bom.csv").write_text("Comment,Designator\n", encoding="utf-8")
    _title(pcb, "1.0")
    (out / "stray_v9.9.gtl").write_text("%TF.FileFunction,Copper,L1,Top*%\nD10*\n", encoding="utf-8")
    result = poc.run_pre_order_check(pcb, out, parity="required", exported={"status": "ok", "bom": str(out / "bom.csv")})
    assert "the export wrote no Gerber file" in result["items"]["order_files"]["reasons"]
    assert "9.9" not in result["items"]["revision_marking"]["file_names_with_another_version"]


def test_failed_order_files_are_to_be_fixed_and_a_problem_is_dropped_only_when_it_is_said(tmp_path):
    assert order_report.KINDS["item:order_files:unrun:stands"][0] == order_report.FIX
    told = [[None, "3 part(s) are in the BOM: U10", "3 part(s) are in the BOM: U10"],
            [None, f"Names at {tmp_path}: R1", f"Names at {tmp_path}: R1"]]
    folders = order_report._known([tmp_path])
    assert not order_report._said_already("1 part(s) are in the BOM: U1", told, folders)
    assert not order_report._said_already("1 part(s) are Names at x: R1", told, folders)
    assert order_report._said_already("3 part(s) are in the BOM: U10", told, folders)
    assert not order_report._said_already(f"Names at {tmp_path}: R1", told, folders)


@pytest.mark.parametrize("kind", ["minor:loosened", "minor:parity", "stands:own:via_in_pad"])
def test_a_sentence_moved_to_another_group_keeps_its_headline(kind):
    assert order_report._headed(kind)[1] == order_report._headed(kind.split(":", 1)[1])[1] != order_report._UNKNOWN_HEAD


def test_a_revision_check_that_was_not_reached_stands(tmp_path):
    said = export_checks._partial({"graded": {}}, {"pcb_path": str(_project(tmp_path)), "manufacturer": "jlcpcb"},
                                  "the limit was reached")
    assert any("Revision marking" in e for e in said.entries), said
