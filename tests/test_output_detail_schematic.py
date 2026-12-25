"""Short default answers of propose_schematic_import, add_symbols and check_project (GitHub issue 230,
slice 2): counts and the first 20 items by default, every item with ``detail=true``; what a caller decides
on (unresolved footprints, mismatches, error violations, off-grid pins, refusals) is never behind ``detail``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from boardproof import project_check, schematic_import
from boardproof.toolsets import project as project_toolset
from boardproof import output_detail
from mcp.server.mcpserver import MCPServer
from boardproof.toolsets import schematic as schematic_toolset

N = 30  # more than the cap of 20


def _tools() -> dict:
    mcp = MCPServer("t")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


# --- propose_schematic_import: the list shaping (the plan dict is what _plan returns) ------------------------------


def _plan(n: int, **extra) -> dict:
    return {
        "footprints": [{"reference": f"R{i}", "library_id": "R:R", "file": "x" * 80, "file_sha256": "0" * 64, "staging_at": [i, 0]} for i in range(n)],
        "already_present": [f"C{i}" for i in range(n)],
        "unresolved": [], "footprint_mismatches": [], "orphans": [], "renetted": [], "stale_nets": {},
        "staging": {"origin": [0, 0]}, "nets": {f"N{i}": [f"R{i}.1"] for i in range(n)}, "unreferenced_sheets": [],
        **extra,
    }


@pytest.mark.parametrize("n,cut", [(0, False), (20, False), (21, True)])
def test_import_lists_are_cut_after_20(n: int, cut: bool) -> None:
    out = schematic_import._proposal_lists(_plan(n), False)
    assert len(out["footprints"]) == min(n, 20) and out["footprints_count"] == n
    assert out.get("footprints_truncated", False) is cut and out.get("nets_truncated", False) is cut
    assert len(out["nets"]) == min(n, 20) and out["net_count"] == n
    assert out["already_present_count"] == n and "already_present" not in out


def test_import_detail_true_gives_every_item() -> None:
    plan = _plan(N)
    out = schematic_import._proposal_lists(plan, True)
    assert out["footprints"] == plan["footprints"] and out["nets"] == plan["nets"]
    assert out["already_present"] == plan["already_present"] and "footprints_truncated" not in out
    assert "detail_note" not in out


def test_import_decision_lists_are_never_cut() -> None:
    many = [{"reference": f"U{i}", "library_id": "L:X", "reason": "r"} for i in range(N)]
    plan = _plan(N, unresolved=many, footprint_mismatches=many, orphans=[f"X{i}" for i in range(N)], renetted=many, stale_nets={f"S{i}": 1 for i in range(N)})
    out = schematic_import._proposal_lists(plan, False)
    for key in ("unresolved", "footprint_mismatches", "orphans", "renetted", "stale_nets_removed"):
        assert len(out[key]) == N and out[f"{key}_count"] == N and f"{key}_truncated" not in out


def test_import_default_answer_is_much_shorter_than_detail() -> None:
    short = len(json.dumps(schematic_import._proposal_lists(_plan(226), False)))
    full = len(json.dumps(schematic_import._proposal_lists(_plan(226), True)))
    assert short < 8000 < full  # 226 footprints: the old answer was 100080 characters


def test_import_tool_registers_detail_and_description_names_it() -> None:
    from boardproof.server import build_server

    tool = next(t for t in build_server()._tool_manager.list_tools() if t.name == "propose_schematic_import")  # type: ignore[attr-defined]
    assert "detail" in tool.parameters["properties"] and tool.parameters["properties"]["detail"]["default"] is False
    assert "detail=true" in tool.description and "always full" in tool.description


# --- check_project -------------------------------------------------------------------------------------------------


def _sheet(n_pins: int, n_err: int, n_warn: int) -> dict:
    return {
        "sheet": "a.kicad_sch",
        "connectivity": {
            "unconnected_pins": [{"ref": f"R{i}"} for i in range(n_pins)], "no_connect_pins": [{"ref": "X"}] * n_pins,
            "connection_issues": [], "missing_from_netlist": [], "unconnected_count": n_pins, "no_connect_count": n_pins,
        },
        "erc": {"violations": [{"severity": "error", "type": f"e{i}"} for i in range(n_err)]
                + [{"severity": "warning", "type": f"w{i}"} for i in range(n_warn)], "count": n_err + n_warn},
    }


def test_cut_sheets_boundaries_and_counts() -> None:
    for n, cut in ((0, False), (20, False), (21, True)):
        sheets = [_sheet(n, 0, n)]
        project_check._cut_sheets(sheets)
        conn, erc = sheets[0]["connectivity"], sheets[0]["erc"]
        assert len(conn["unconnected_pins"]) == min(n, 20) and conn.get("unconnected_pins_truncated", False) is cut
        assert conn["unconnected_count"] == n and conn["no_connect_count"] == n and "no_connect_pins" not in conn
        assert len(erc["violations"]) == min(n, 20) and erc.get("violations_truncated", False) is cut and erc["count"] == n


def test_cut_sheets_never_cuts_error_violations() -> None:
    sheets = [_sheet(0, 35, 40)]
    project_check._cut_sheets(sheets)
    kept = sheets[0]["erc"]["violations"]
    assert sum(v["severity"] == "error" for v in kept) == 35 and len(kept) == 35 + 20
    assert sheets[0]["erc"]["violations_truncated"] is True and sheets[0]["erc"]["count"] == 75


def _project(tmp_path: Path) -> Path:
    return Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])


def _fake(pins: int):
    return lambda _p: {"status": "ok", "unconnected_pins": [{"reference": f"R{i}", "pin": "1", "sheet": ""} for i in range(pins)],
                       "no_connect_pins": [{"reference": "N", "pin": "1", "sheet": ""}], "connection_issues": [], "missing_from_netlist": []}


def test_incomplete_check_project_is_never_cut(tmp_path: Path, monkeypatch) -> None:
    sch = _project(tmp_path)
    monkeypatch.setattr(project_check, "_copy_project_libraries", lambda *_a: ["a library could not be read"])
    res = project_check.check_project(str(sch), None, ["connectivity"], _fake(N), False)
    assert res["status"] == "incomplete" and res["covered"] is False
    assert len(res["sheets"][0]["connectivity"]["unconnected_pins"]) == N and "detail_note" not in res


def test_registered_descriptions_name_detail() -> None:
    doc = _tools()["add_symbols"].__doc__ or ""
    assert "detail=true" in doc and "off_grid_symbols" in doc
    cdoc = _tools()["check_project"].__doc__ or ""
    assert "detail=true" in cdoc and "never cuts an error-severity violation" in cdoc
    assert output_detail.LIMIT == 20


def test_add_symbols_description_says_pins_need_detail() -> None:
    doc = _tools()["add_symbols"].__doc__ or ""
    assert "ONLY with detail=true" in doc and "no pin points" in doc
