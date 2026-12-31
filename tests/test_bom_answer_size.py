"""Issue 865: a long check_bom_against_lcsc answer is short, counts every finding and names the file with the rest."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from boardproof import bom_summary, output_detail

LIMIT = 8000


@pytest.fixture(autouse=True)
def _answers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(output_detail.ENV_VAR, str(tmp_path / "answers"))


def _finding(severity: str, code: str, message: str) -> dict:
    return {"severity": severity, "code": code, "message": message}


def _complete(parts: int = 160, *, errors: int = 3, reason_per_part: bool = False) -> dict:
    lines = []
    for n in range(parts):
        found = [_finding("info", "stage_unknown", "not in the local index")]
        if n % 2:
            found.append(_finding("warning", "lcsc_missing", "the symbol has no LCSC number"))
        if n < errors:
            found.append(_finding("error", "package_footprint_mismatch", f"the part is 0402 but R{n} sits on 0603 " + "x" * 80))
        lines.append({"reference": f"R{n}", "findings": found, "footprint_fit": {"fit": "unknown", "reason": "y" * 200}})
    out = {
        "status": "ok", "ok": True, "lines_without_lcsc_number": parts // 2, "written": False, "root": "a.kicad_sch",
        "lines": lines, "line_count": parts, "has_errors": bool(errors), "error_count": errors,
        "error_references": [f"R{n}" for n in range(errors)], "warning_count": parts // 2, "value_findings": [],
        "not_found": [], "skipped": {}, "skipped_counts": {}, "data": {"package_rules": "z" * 3000}, "sheet_problems": [],
    }
    if reason_per_part:
        missed = [{"reference": f"R{n}", "reason": f"stock: provider error number {n} " + "q" * 100} for n in range(parts)]
        out.update({"status": "incomplete", "ok": False, "parts_not_checked": missed, "reason": "; ".join(r["reason"] for r in missed)})
    return out


def _rows(short: dict) -> dict:
    return {(row["severity"], row["code"]): row for row in short["finding_kinds"]}


def _left_out_adds_up(short: dict) -> None:
    for row in [*short["finding_kinds"], *short.get("not_checked_by_reason", [])]:
        assert len(row.get("references", [])) + row.get("references_left_out", 0) == row["parts"], row


def test_a_long_answer_is_short_and_its_file_holds_everything(tmp_path: Path) -> None:
    complete = _complete(400)
    short = bom_summary.answer(complete, project=tmp_path / "project", detail=False)
    assert output_detail.size(short) <= LIMIT
    held = Path(short["full_lists"]["path"]).read_bytes()
    assert hashlib.sha256(held).hexdigest() == short["full_lists"]["sha256"]
    assert json.loads(held) == complete
    assert short["findings_by_code"] == {
        "info": {"stage_unknown": 400}, "warning": {"lcsc_missing": 200}, "error": {"package_footprint_mismatch": 3}}
    assert "lines" not in short and short["status"] == "ok" and short["lines_without_lcsc_number"] == 200
    # every error in full, with its reference
    assert [(e["message"], e["references"]) for e in short["errors"]] == [
        (complete["lines"][n]["findings"][-1]["message"], [f"R{n}"]) for n in range(3)]
    # each kind once, errors first; what is not shown is counted and the file is named there
    assert list(_rows(short)) == [("error", "package_footprint_mismatch"), ("warning", "lcsc_missing"), ("info", "stage_unknown")]
    assert [row["parts"] for row in short["finding_kinds"]] == [3, 200, 400]
    _left_out_adds_up(short)
    assert short["full_lists"]["path"] in short["left_out"]["how_to_get"]


def test_hundreds_of_errors_of_several_kinds_keep_every_kind_reason_and_count(tmp_path: Path) -> None:
    complete = _complete(400, errors=0)
    codes = ["package_footprint_mismatch", "part_name_mismatch", "lcsc_conflict", "units_disagree"]
    long_message = "one number on seven footprints " + "f" * 900
    for n, line in enumerate(complete["lines"]):
        line["findings"].append(_finding("error", codes[n % 4], f"{codes[n % 4]} on R{n}"))
    complete["lines"][0]["findings"].append(_finding("error", "lcsc_on_different_footprints", long_message))
    complete["lines"][1]["findings"].append(_finding("warning", "out_of_stock", "C1 has stock 0"))
    unread = "sheet file missing: power.kicad_sch"
    reason = f"the sheet tree was not read in full: {unread}"
    missed = [{"reference": f"R{n}", "reason": "an LCSC field holds a value that is not one C<digits> number: nothing was looked up"}
              for n in range(200)] + [{"reference": "R300", "reason": "stock: every provider failed; this says nothing about the stock"}]
    complete.update({"status": "incomplete", "ok": False, "reason": "x" * 1500 + "; " + reason, "sheet_problems": [unread],
                     "parts_not_checked": missed, "error_count": 401})

    short = bom_summary.answer(complete, project=tmp_path / "project", detail=False)

    assert output_detail.size(short) <= LIMIT
    assert short["reason"] == complete["reason"] and short["sheet_problems"] == [unread]
    assert {code: row["parts"] for (severity, code), row in _rows(short).items() if severity == "error"} == {
        **{code: 100 for code in codes}, "lcsc_on_different_footprints": 1}
    assert _rows(short)["warning", "out_of_stock"]["parts"] == 1
    assert short["findings_by_code"]["error"] == {**{code: 100 for code in codes}, "lcsc_on_different_footprints": 1}
    assert {row["reason"]: row["parts"] for row in short["not_checked_by_reason"]} == {
        missed[0]["reason"]: 200, missed[-1]["reason"]: 1}
    assert short["parts_not_checked_count"] == 201
    _left_out_adds_up(short)
    # references of the error kinds come first: every kind shows parts, before any message and any other kind
    assert all(row["references"] for (severity, _), row in _rows(short).items() if severity == "error")
    assert len(short["errors"]) + short["left_out"]["errors"] == 401
    # no text is cut
    written = {finding["message"] for line in complete["lines"] for finding in line["findings"]}
    assert all(e["message"] in written for e in short["errors"]) and "[cut]" not in json.dumps(short)


def test_the_references_of_errors_come_before_messages_and_other_references(tmp_path: Path) -> None:
    complete = _complete(600, errors=600)
    short = bom_summary.answer(complete, project=tmp_path / "project", detail=False)
    assert output_detail.size(short) <= LIMIT
    error, *others = short["finding_kinds"]
    assert error["references_left_out"] > 0 and error["references"]  # even those do not all fit
    assert short["errors"] == [] and all("references" not in row for row in others)


def test_an_error_message_is_whole_whatever_its_length(tmp_path: Path) -> None:
    complete = _complete(40, errors=0)
    message = "C1 is placed on 7 different footprints: " + "n" * 900
    complete["lines"][0]["findings"].append(_finding("error", "lcsc_on_different_footprints", message))
    short = bom_summary.answer(complete, project=tmp_path / "project", detail=False)
    assert [e["message"] for e in short["errors"]] == [message]


def test_a_part_that_must_be_there_and_is_over_the_limit_is_returned_and_said(tmp_path: Path) -> None:
    complete = {**_complete(), "sheet_problems": ["sheet file missing: " + "s" * 9000]}
    short = bom_summary.answer(complete, project=tmp_path / "project", detail=False)
    assert short["sheet_problems"] == complete["sheet_problems"] and "over_size_limit" in short["full_lists"]
    assert [row["parts"] for row in short["finding_kinds"]] == [3, 80, 160]
    _left_out_adds_up(short)


def test_what_fits_is_all_there_references_of_every_row_and_an_example(tmp_path: Path) -> None:
    missed = [{"reference": f"R{n}", "reason": "the units disagree"} for n in range(5)]
    short = bom_summary.answer({**_complete(40), "parts_not_checked": missed}, project=tmp_path / "project", detail=False)
    assert "left_out" not in short
    assert [len(row["references"]) for row in short["finding_kinds"]] == [3, 20, 40]
    assert [bool(row.get("example")) for row in short["finding_kinds"]] == [False, True, True]
    assert [row["references"] for row in short["not_checked_by_reason"]] == [[f"R{n}" for n in range(5)]]


def test_references_that_are_not_found_are_counted(tmp_path: Path) -> None:
    complete = {**_complete(), "not_found": [f"X{n}" for n in range(500)]}
    short = bom_summary.answer(complete, project=tmp_path / "project", detail=False)
    assert short["not_found_count"] == 500 and "not_found" not in short and output_detail.size(short) <= LIMIT


def test_a_short_result_and_a_refusal_are_returned_whole(tmp_path: Path) -> None:
    for complete in (_complete(2, errors=1), {"status": "refused", "reason": "r" * 20_000}):
        if "lines" in complete:
            complete["data"] = {}
        assert bom_summary.answer(complete, project=tmp_path / "project", detail=False) is complete
    assert not (tmp_path / "answers").exists()


def test_a_result_that_fits_without_the_rule_texts_keeps_every_line(tmp_path: Path) -> None:
    complete = _complete(4, errors=1)
    complete["data"] = {"stock": "not queried", "package_rules": "z" * 9000, "name_rules": "n", "value_rules": "v"}
    short = bom_summary.answer(complete, project=tmp_path / "project", detail=False)
    assert short["lines"] == complete["lines"] and output_detail.size(short) <= LIMIT
    assert short["data"] == {"stock": "not queried", "rules": "in the tool's description"}


def test_detail_gives_everything_up_to_the_answer_limit(tmp_path: Path) -> None:
    complete = _complete(40)
    assert bom_summary.answer(complete, project=tmp_path / "project", detail=True) is complete
    short = bom_summary.answer(_complete(400), project=tmp_path / "project", detail=True)
    assert "lines" not in short and "why" in short["full_lists"] and output_detail.size(short) <= LIMIT


def test_without_a_file_the_answer_says_so_and_detail_cuts_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(output_detail.ENV_VAR, str(tmp_path / "project" / "inside"))
    complete = _complete(400)
    short = bom_summary.answer(complete, project=tmp_path / "project", detail=False)
    assert "detail=true" in short["full_lists"]["error"] and "path" not in short["full_lists"]
    assert "in the file" not in json.dumps(short) and "detail=true" in short["left_out"]["how_to_get"]
    whole = bom_summary.answer(complete, project=tmp_path / "project", detail=True)
    assert whole["lines"] == complete["lines"] and "error" in whole["full_lists"]


def test_the_tool_answers_short_and_keeps_the_file_out_of_the_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil

    from mcp.server.mcpserver import MCPServer

    from boardproof import bom_lcsc
    from boardproof.toolsets import sourcing

    project = tmp_path / "project"
    project.mkdir()
    for src in (Path(__file__).parent / "fixtures").glob("simple_led.*"):
        shutil.copy(src, project / src.name)
    complete = _complete()
    monkeypatch.setattr(bom_lcsc, "check_bom", lambda *_a, **_k: complete)
    mcp = MCPServer("test")
    sourcing.build(mcp)
    tool = next(t.fn for t in mcp._tool_manager.list_tools() if t.name == "check_bom_against_lcsc")
    short = tool(str(project / "simple_led.kicad_sch"))
    assert output_detail.size(short) <= LIMIT and json.loads(Path(short["full_lists"]["path"]).read_text("utf-8")) == complete
    monkeypatch.setenv(output_detail.ENV_VAR, str(project / "answers"))
    assert "inside the project" in tool(str(project / "simple_led.kicad_sch"))["full_lists"]["error"]
    from boardproof import field_check, sheet_authoring

    def gone(*_args):
        raise sheet_authoring.SheetAuthoringError("root_not_found", "gone since the check")

    monkeypatch.setattr(field_check, "_resolve_project", gone)
    assert "gone since the check" in tool(str(project / "simple_led.kicad_sch"))["reason"]
