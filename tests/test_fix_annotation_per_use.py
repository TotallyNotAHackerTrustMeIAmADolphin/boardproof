"""fix_annotation gives each use of a reused sheet its own references (issue 183, former issue 88 item 4).

A sheet file used twice holds one symbol per part; its reference per use is the ``(reference ..)`` of the
symbol's ``(instances (project .. (path "/<root>/<sheet use>" ..)))`` entry at that use's path (KiCad's
SCH_SYMBOL::GetRef(path), read by kicad-cli's netlist). add_symbols writes the same reference at every path,
so both uses carry R1. Fixtures are built through the tools and the write layer on ``tmp_path``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_authoring
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset

PIN = [{"name": "A", "direction": "input"}]
LM = "Amplifier_Operational:LM358"


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


def _tools():
    mcp = MCPServer("t")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture
def reused(tmp_path) -> tuple[Path, Path]:
    """A root with sub.kicad_sch used twice (A, A2); sub holds R1, R2 and both units of U1 (LM358), each with
    one instance entry per use, all with the same reference. Returns (root, sub)."""
    from tests.test_sheet_authoring import _use_a_second_time

    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    root = Path(made["schematic_path"])
    assert sheet_authoring.create_sheets(str(root), [{"file": "sub.kicad_sch"}])["status"] == "ok"
    sub = root.parent / "sub.kicad_sch"
    spec = {"file": "sub.kicad_sch", "name": "A", "x": 101.6, "y": 50.8, "pins": PIN}
    assert sheet_authoring.add_sheet_symbols(str(root), [spec])["status"] == "ok"
    _use_a_second_time(root, "A2")
    placed = _tools()["add_symbols"](str(sub), [
        {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "1k"},
        {"lib_id": "Device:R", "x": 76.2, "y": 50.8, "ref": "R2", "value": "2k"},
        {"lib_id": LM, "x": 50.8, "y": 101.6, "ref": "U1", "value": "LM358", "unit": 1},
        {"lib_id": LM, "x": 101.6, "y": 101.6, "ref": "U1", "value": "LM358", "unit": 2},
    ])
    assert placed["status"] == "ok", placed
    return root, sub


def _sheet_bytes(root: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in root.parent.glob("*.kicad_sch")}


def test_the_same_reference_written_at_every_path_is_refused_by_the_netlist_check(reused, monkeypatch) -> None:
    """Mutant: a plan that writes one reference at every path leaves the duplicate; the netlist check refuses."""
    root, _sub = reused
    original = schematic_toolset._per_use_plan

    def same_everywhere(records, held):
        plan = original(records, held)
        old_of = {(r["uuid"], r["path"]): r["ref"] for r in records}
        return {key: old_of[key] for key in plan}

    monkeypatch.setattr(schematic_toolset, "_per_use_plan", same_everywhere)
    snapshot = _sheet_bytes(root)

    result = _tools()["fix_annotation"](str(root))

    assert result["status"] == "incomplete" and result["error"] == "write_not_verified", result
    assert _sheet_bytes(root) == snapshot


def test_a_plan_that_merges_two_parts_is_refused_by_the_post_write_check(reused, monkeypatch) -> None:
    """Mutant guard: a plan giving R1 and R2 of the later use one reference merges two parts. The net check refuses
    it too, so the test pins the per-symbol check by its own text in differences. Nothing per use is written."""
    root, _sub = reused
    original = schematic_toolset._per_use_plan

    def merging(records, held):
        plan = original(records, held)
        r1 = next(v for k, v in plan.items() if v.startswith("R"))
        return {k: (r1 if v.startswith("R") else v) for k, v in plan.items()}

    monkeypatch.setattr(schematic_toolset, "_per_use_plan", merging)
    snapshot = _sheet_bytes(root)

    result = _tools()["fix_annotation"](str(root))

    assert result["status"] == "incomplete" and result["code"] == "write_not_verified", result
    assert "no per-use reference was written" in result["reason"] and "power" in result["reason"]
    assert result["backup_dir"]
    assert any("more than one part" in d for d in result["differences"]), result["differences"]
    assert _sheet_bytes(root) == snapshot


def _rec(sheet, path, uuid, ref, unit="1", lib_id="Device:R"):
    return {"sheet": sheet, "path": path, "uuid": uuid, "ref": ref, "unit": unit, "lib_id": lib_id}


def test_the_new_number_skips_every_reference_held_anywhere() -> None:
    records = [_rec("sub", "/r/a", "u1", "R1"), _rec("sub", "/r/b", "u1", "R1"), _rec("root", "/r", "x", "R2")]
    plan = schematic_toolset._per_use_plan(records, {"R1", "R2", "R3"})
    assert plan == {("u1", "/r/b"): "R4"}


def test_nested_reuse_gives_every_later_path_its_own_number() -> None:
    """A leaf under a reused parent: four uses (/r/a/x, /r/a/y, /r/b/x, /r/b/y), the first keeps, three new."""
    paths = ["/r/a/x", "/r/a/y", "/r/b/x", "/r/b/y"]
    records = [_rec("leaf", p, "u1", "C1", lib_id="Device:C") for p in paths]
    plan = schematic_toolset._per_use_plan(records, {"C1"})
    assert plan == {("u1", "/r/a/y"): "C2", ("u1", "/r/b/x"): "C3", ("u1", "/r/b/y"): "C4"}


def test_units_of_one_part_share_the_new_reference_and_two_parts_are_left() -> None:
    lm = "Amplifier_Operational:LM358"
    units = [_rec("s", p, u, "U1", n, lm) for p in ("/a", "/b") for u, n in (("ua", "1"), ("ub", "2"))]
    assert schematic_toolset._per_use_plan(units, {"U1"}) == {("ua", "/b"): "U2", ("ub", "/b"): "U2"}
    same_unit = [_rec("s", p, u, "R1") for p in ("/a", "/b") for u in ("r1", "r2")]  # two parts, both unit 1
    assert schematic_toolset._per_use_plan(same_unit, {"R1"}) == {}
    other_lib = [_rec("s", p, "r1", "R1") for p in ("/a", "/b")] + [_rec("s", p, "c1", "R1", "2", "Device:C") for p in ("/a", "/b")]
    assert schematic_toolset._per_use_plan(other_lib, {"R1"}) == {}
