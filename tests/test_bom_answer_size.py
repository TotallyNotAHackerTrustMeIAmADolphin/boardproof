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


def test_a_long_answer_is_short_and_its_file_holds_everything(tmp_path: Path) -> None:
    complete = _complete()
    short = bom_summary.answer(complete, project=tmp_path / "project", detail=False)
    assert output_detail.size(short) <= LIMIT
    held = Path(short["full_lists"]["path"]).read_bytes()
    assert hashlib.sha256(held).hexdigest() == short["full_lists"]["sha256"]
    assert json.loads(held) == complete
    assert short["findings_by_code"] == {
        "info": {"stage_unknown": 160}, "warning": {"lcsc_missing": 80}, "error": {"package_footprint_mismatch": 3}}
    assert "lines" not in short and short["status"] == "ok" and short["lines_without_lcsc_number"] == 80
    # every error in full, with its reference
    assert [(e["message"], e["references"]) for e in short["errors"]] == [
        (complete["lines"][n]["findings"][-1]["message"], [f"R{n}"]) for n in range(3)]
    # each other kind once; what is not shown is counted
    assert [(o["code"], o["parts"]) for o in short["other_findings"]] == [("lcsc_missing", 80), ("stage_unknown", 160)]
    for other in short["other_findings"]:
        assert len(other["references"]) + other.get("references_left_out", 0) == other["parts"]


@pytest.mark.parametrize("errors", [160, 2000])
def test_more_errors_than_fit_are_counted(errors: int, tmp_path: Path) -> None:
    short = bom_summary.answer(_complete(errors, errors=errors), project=tmp_path / "project", detail=False)
    assert output_detail.size(short) <= LIMIT
    assert short["findings_by_code"]["error"] == {"package_footprint_mismatch": errors}
    shown = [e for e in short["errors"] if isinstance(e, dict)]
    assert shown and f"and {errors - len(shown)} more" in short["errors"][-1]


def test_parts_not_checked_are_counted_when_every_reason_differs(tmp_path: Path) -> None:
    short = bom_summary.answer(_complete(reason_per_part=True), project=tmp_path / "project", detail=False)
    assert output_detail.size(short) <= LIMIT
    assert short["status"] == "incomplete" and short["ok"] is False and short["parts_not_checked_count"] == 160
    assert "parts_not_checked" not in short and short["not_checked_by_reason"]


def test_references_that_are_not_found_are_counted(tmp_path: Path) -> None:
    complete = {**_complete(), "not_found": [f"X{n}" for n in range(500)]}
    short = bom_summary.answer(complete, project=tmp_path / "project", detail=False)
    assert short["not_found_count"] == 500 and len(short["not_found_shown"]) < 500 and output_detail.size(short) <= LIMIT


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
    complete = _complete()
    short = bom_summary.answer(complete, project=tmp_path / "project", detail=False)
    assert "detail=true" in short["full_lists"]["error"] and "path" not in short["full_lists"]
    assert "in the file" not in json.dumps(short)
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
