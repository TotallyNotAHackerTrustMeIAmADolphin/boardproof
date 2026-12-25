"""Short default answers of align_footprints, distribute_footprints, snap_footprints_to_grid,
place_footprints_at_edge, the nets block of add_symbols and confirm_schematic_import (GitHub issue 261,
follow-up of 230): the first 20 items and counts by default, every item with ``detail=true``; what a caller
decides on (locked_skipped, not_measured, refusals, the existing-connectivity lists) is never behind it."""

from __future__ import annotations

import json

import pytest

from boardproof import schematic_import
from boardproof.toolsets import schematic as schematic_toolset

from mcp.server.mcpserver import MCPServer
from boardproof import output_detail
from boardproof.toolsets import placement as placement_toolset

BOUNDARY = [(0, False), (20, False), (21, True)]


def _refs(n: int) -> list[str]:
    return [f"R{i + 1}" for i in range(n)]


def test_registered_text_names_detail() -> None:
    mcp = MCPServer("t")
    placement_toolset.build(mcp)
    by = {t.name: t for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]
    for name in ("align_footprints", "distribute_footprints", "snap_footprints_to_grid", "place_footprints_at_edge"):
        assert "detail=true" in by[name].description and "moved_count" in by[name].description, name
        assert by[name].parameters["properties"]["detail"]["default"] is False


# --- add_symbols nets block ------------------------------------------------------------------------------------------


def _nets(n_created: int, n_extended: int = 0) -> dict:
    return {"nets_before": 0, "nets_after": n_created, "changed": True,
            "created": [{"net": f"N{i}", "pins": [f"R{i}.1"]} for i in range(n_created)],
            "merged": [{"nets": ["A", "B"], "now": "A", "pins": []}] * 30, "renamed": [{"net": "x", "now": "y", "pins": []}] * 25,
            "extended": [{"net": f"E{i}", "added_pins": ["U1.1"]} for i in range(n_extended)],
            "split": [], "removed": [], "truncated": False, "scope": "project"}


@pytest.mark.parametrize("n,cut", BOUNDARY)
def test_nets_created_cut_at_20_extended_full(n: int, cut: bool) -> None:
    out = schematic_toolset._nets_shown(_nets(n, n), False)
    assert len(out["created"]) == min(n, 20) and out["created_count"] == n and out.get("created_truncated", False) is cut
    assert len(out["extended"]) == n and "extended_count" not in out and "extended_truncated" not in out
    assert out["nets_after"] == n and out["scope"] == "project"


def test_nets_decision_lists_and_detail_stay_full() -> None:
    nets = _nets(30, 30)
    out = schematic_toolset._nets_shown(nets, False)
    assert len(out["extended"]) == 30 and len(out["merged"]) == 30 and len(out["renamed"]) == 25 and "merged_count" not in out and out["changed"] is True
    assert schematic_toolset._nets_shown(nets, True) is nets


# --- confirm_schematic_import ----------------------------------------------------------------------------------------


def _plan(n: int, **extra) -> dict:
    return {"footprints": [{"reference": f"R{i}", "library_id": "R:R", "source": "x" * 80, "staging_at": [i, 0], "file_sha256": "0" * 64} for i in range(n)],
            "already_present": [f"C{i}" for i in range(n)], "footprint_mismatches": [], "orphans": [], "renetted": [], "stale_nets": {},
            "staging": {"origin": [0, 0]}, "nets": {f"N{i}": [f"R{i}.1"] for i in range(n)}, **extra}


@pytest.mark.parametrize("n,cut", BOUNDARY)
def test_confirm_lists_cut_at_20(n: int, cut: bool) -> None:
    out = schematic_import._confirm_lists(_plan(n), False)
    assert len(out["footprints_added"]) == min(n, 20) and out["footprints_added_count"] == n
    assert out.get("footprints_added_truncated", False) is cut and out.get("nets_truncated", False) is cut
    assert len(out["nets"]) == min(n, 20) and out["net_count"] == n
    assert out["already_present_count"] == n and "already_present" not in out and "detail_note" in out


def test_confirm_detail_and_decision_lists() -> None:
    many = [{"reference": f"U{i}", "reason": "r"} for i in range(30)]
    plan = _plan(30, footprint_mismatches=many, orphans=_refs(30), renetted=many, stale_nets={f"S{i}": 1 for i in range(30)})
    out = schematic_import._confirm_lists(plan, False)
    for key in ("footprint_mismatches", "orphans", "renetted", "stale_nets_removed"):
        assert len(out[key]) == 30 and f"{key}_truncated" not in out
    full = schematic_import._confirm_lists(plan, True)
    assert len(full["footprints_added"]) == 30 and full["nets"] == plan["nets"] and full["already_present"] == plan["already_present"]
    assert "detail_note" not in full


def test_confirm_default_is_much_shorter_for_226() -> None:
    short = len(json.dumps(schematic_import._confirm_lists(_plan(226), False)))
    full = len(json.dumps(schematic_import._confirm_lists(_plan(226), True)))
    assert short < 6000 < full  # measured 4033 against about 36000 characters


def test_confirm_registered_text_names_detail() -> None:
    from boardproof.server import build_server

    tool = next(t for t in build_server()._tool_manager.list_tools() if t.name == "confirm_schematic_import")  # type: ignore[attr-defined]
    assert tool.parameters["properties"]["detail"]["default"] is False
    assert "detail=true" in tool.description and "always full" in tool.description
    assert output_detail.LIMIT == 20
