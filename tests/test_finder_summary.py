"""The finder tools answer with a summary by default, the full list with detail=true (GitHub issue 538)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer
from tests.test_track_jogs import board, seg

from boardproof import finder_summary, track_bundles, track_jogs
from boardproof.toolsets import verification

N = 60


@pytest.fixture(scope="module")
def mcp() -> MCPServer:
    server = MCPServer("finder-summary")
    verification.build(server)
    return server


@pytest.fixture(scope="module")
def many(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """N jogs with rising offsets, one off-angle segment, and N tracks of another net beside one of each jog."""
    nodes: list[str] = []
    for i in range(N):
        y, off = 40 + 3 * i, 0.2 + i / 100
        nodes += [seg(100, y, 105, y), seg(105, y, 105 + off, y + off), seg(105 + off, y + off, 112, y + off),
                  seg(100, y - 0.5, 105, y - 0.5, net=3)]
    nodes.append(seg(200, 40, 210, 43))
    return board(tmp_path_factory.mktemp("many"), *nodes)


async def _call(mcp: MCPServer, name: str, **kwargs) -> dict:
    return json.loads((await mcp.call_tool(name, kwargs)).content[0].text)


@pytest.mark.asyncio
async def test_the_default_answer_is_capped_counts_everything_and_shows_the_worst_of_each_kind(mcp: MCPServer, many: Path) -> None:
    short = await _call(mcp, "find_track_jogs", pcb_path=str(many))
    full = await _call(mcp, "find_track_jogs", pcb_path=str(many), detail=True)
    assert full == json.loads(json.dumps(track_jogs.find_track_jogs(many, detail=True)))
    assert finder_summary.size(short) <= finder_summary.CAP_BYTES < finder_summary.size(full)
    assert short["findings_count"] == len(full["findings"]) == N + 1
    assert short["counts_by_kind"] == full["counts_by_kind"] == {"jog": N, "off_angle": 1}
    assert short["findings_left_out"] == N + 1 - len(short["findings"]) > 0 and short["findings_truncated"] is True
    assert "detail=true" in short["left_out_note"] and "nets=" in short["left_out_note"]
    assert {f["kind"] for f in short["findings"]} == {"jog", "off_angle"}
    assert next(f for f in short["findings"] if f["kind"] == "jog")["offset_mm"] == max(f["offset_mm"] for f in full["findings"] if f["kind"] == "jog")
    assert (short["status"], short["summary"]) == (full["status"], full["summary"])


@pytest.mark.asyncio
async def test_bundles_drop_the_text_lines_and_say_so(mcp: MCPServer, many: Path) -> None:
    short = await _call(mcp, "report_track_bundles", pcb_path=str(many))
    full = await _call(mcp, "report_track_bundles", pcb_path=str(many), detail=True)
    assert full == json.loads(json.dumps(track_bundles.report_track_bundles(many)))
    assert finder_summary.size(short) <= finder_summary.CAP_BYTES
    assert short["bundles_count"] == len(full["bundles"]) == len(short["bundles"]) + short["bundles_left_out"]
    assert short["lines_left_out"] == len(full["lines"]) and "lines" not in short


def test_long_reason_lists_are_cut_with_a_count_and_the_cap_holds() -> None:
    lines = [f"NET_{i:04d}: on F.Cu at (100.0000, 100.0000)" for i in range(500)]
    result = {"status": "incomplete", "detours": [], "unreadable": ["x" * 400] * 300,
              "incomplete_reasons": [f"net not measured: {line}" for line in lines] + ["y"],
              "not_measured": [{"reason": "why", "net_count": 500, "lines": lines}], "summary": {}}
    short = finder_summary.view("find_track_detours", result, False)
    assert finder_summary.size(short) <= finder_summary.CAP_BYTES and short["status"] == "incomplete"
    [group] = short["not_measured"]
    assert group["net_count"] == 500 == len(group["lines"]) + group["lines_left_out"]
    assert len(short["unreadable"]) + short["unreadable_left_out"] == 300
    assert short["incomplete_reasons"] == ["y", "500 net(s) not measured or only in part: why (see not_measured)"]
    assert finder_summary.view("find_track_detours", result, True) is result


def test_a_refusal_passes_through() -> None:
    refused = {"status": "error", "reason": "file not found: x"}
    assert finder_summary.view("find_track_jogs", refused, False) is refused


def _rows(kind: str, n: int, text: int = 0) -> list[dict]:
    return [{"kind": kind, "offset_mm": i, "line": f"{kind}{i:03d}" + "x" * text} for i in range(n)]


def test_the_cap_holds_when_ten_rows_are_too_big_and_every_kind_is_shown() -> None:
    result = {"status": "findings", "findings": _rows("jog", 30, 2000) + _rows("hook", 2), "summary": {},
              "by_name": {f"N{i}": i for i in range(2000)}}
    result["findings"].sort(key=lambda r: r["line"], reverse=True)
    short = finder_summary.view("find_track_jogs", result, False)
    assert finder_summary.size(short) <= finder_summary.CAP_BYTES
    assert short["findings_left_out"] == 32 - len(short["findings"]) > 0
    assert len(short["by_name"]) + short["by_name_left_out"] == 2000
    small = finder_summary.view("find_track_jogs", {"status": "findings", "findings": _rows("jog", 30) + _rows("zz", 1)}, False)
    assert [r["kind"] for r in small["findings"]].count("zz") == 1


def test_the_cap_holds_when_the_first_tier_is_too_big() -> None:
    rows = [{"kind": "jog", "offset_mm": i, "line": f"{i}", **{f"k{n}": "x" * 300 for n in range(10)}} for i in range(30)]
    short = finder_summary.view("find_track_jogs", {"status": "findings", "findings": rows, "summary": {}}, False)
    assert finder_summary.size(short) <= finder_summary.CAP_BYTES and short["findings_left_out"] == 30 - len(short["findings"])
