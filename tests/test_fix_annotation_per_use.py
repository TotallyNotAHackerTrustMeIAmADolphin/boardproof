"""fix_annotation gives each use of a reused sheet its own references (issue 183, former issue 88 item 4).

A sheet file used twice holds one symbol per part; its reference per use is the ``(reference ..)`` of the
symbol's ``(instances (project .. (path "/<root>/<sheet use>" ..)))`` entry at that use's path (KiCad's
SCH_SYMBOL::GetRef(path), read by kicad-cli's netlist). add_symbols writes the same reference at every path,
so both uses carry R1. Fixtures are built through the tools and the write layer on ``tmp_path``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_authoring, sheet_rename, sheet_tree, write_layer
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


def _refs_by_path(tree) -> dict[str, list[tuple[str, str, str]]]:
    out: dict[str, list] = {}
    for rec in sheet_tree.placed_instances(tree):
        out.setdefault(rec["path"], []).append((rec["uuid"], rec["unit"], rec["ref"]))
    return out


def _sheet_bytes(root: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in root.parent.glob("*.kicad_sch")}


def _netlist_refs(root: Path) -> list[str]:
    return sorted(c["ref"] for c in sheet_tree.netlist_components(root))


def test_before_both_uses_carry_the_same_references(reused) -> None:
    root, _sub = reused
    refs = _netlist_refs(root)
    assert refs.count("R1") == 2 and refs.count("R2") == 2


def test_fix_annotation_gives_each_use_distinct_references_confirmed_by_the_netlist(reused) -> None:
    root, _sub = reused
    tree = sheet_tree.walk(root)
    before = _refs_by_path(tree)

    result = _tools()["fix_annotation"](str(root))

    assert result["status"] == "ok", result
    assert _netlist_refs(root) == ["R1", "R2", "R3", "R4", "U1", "U2"]  # 3 parts x 2 uses, each once
    after = _refs_by_path(sheet_tree.walk(root))
    first, later = [p for _f, p in tree.uses if p in before]
    assert sorted(after[first]) == sorted(before[first])  # the first use keeps its references
    kept = {uuid: ref for uuid, _unit, ref in after[first]}
    moved = {(uuid, unit): ref for uuid, unit, ref in after[later]}
    assert {kept[u]: r for (u, _n), r in moved.items()} == {"R1": "R3", "R2": "R4", "U1": "U2"}
    assert sorted(n for (u, n) in moved if kept[u] == "U1") == ["1", "2"]  # both units of U1 follow
    assert result["per_use"]["count"] == 4


def test_a_second_run_writes_nothing(reused) -> None:
    root, _sub = reused
    assert _tools()["fix_annotation"](str(root))["status"] == "ok"
    snapshot = _sheet_bytes(root)

    again = _tools()["fix_annotation"](str(root))

    assert again["status"] == "ok", again
    assert again["per_use"]["count"] == 0
    assert _sheet_bytes(root) == snapshot


def test_a_use_without_an_instance_entry_is_refused_and_nothing_is_written(reused) -> None:
    root, sub = reused
    tree = write_layer.load(sub)
    symbol = next(c for c in tree.children if not c.is_atom and c.name == "symbol")
    project = symbol.find_children("instances")[0].find_children("project")[0]
    project.children.remove(project.find_children("path")[1])  # one use loses its entry
    write_layer.save(tree, sub)
    snapshot = _sheet_bytes(root)

    result = _tools()["fix_annotation"](str(root))

    assert result["status"] == "incomplete" and result["error"] == "instance_data_unproven", result
    assert _sheet_bytes(root) == snapshot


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


def _give_r2_the_reference_r1(sub: Path) -> None:
    """R2 (2k) takes the reference R1 in its Reference property and every instance entry: two different parts
    now share R1 on the reused sheet. Through the write layer."""
    tree = write_layer.load(sub)
    for symbol in [c for c in tree.children if not c.is_atom and c.name == "symbol"]:
        prop = next(p for p in symbol.find_children("property") if p.get_string(0) == "Reference")
        if prop.get_string(1) != "R2":
            continue
        write_layer.set_string(prop, 1, "R1")
        for ref in [r for i in symbol.find_children("instances") for pr in i.find_children("project")
                    for p in pr.find_children("path") for r in p.find_children("reference")]:
            write_layer.set_string(ref, 0, "R1")
    write_layer.save(tree, sub)


def test_two_different_parts_sharing_a_reference_are_not_renumbered_into_one(reused) -> None:
    """Review B1: R1 1k and R2 2k both named R1 must not both become one new reference at the later use."""
    root, sub = reused
    _give_r2_the_reference_r1(sub)

    result = _tools()["fix_annotation"](str(root))

    after = _refs_by_path(sheet_tree.walk(root))
    later = [p for _f, p in sheet_tree.walk(root).uses if p in after][1]
    assert sorted(r for _u, _n, r in after[later] if r.startswith("R")) == ["R1", "R1"]  # left as they were
    assert result["status"] == "incomplete" and result["code"] == "annotation_left", result
    assert ("R1", "duplicate") in [(i["reference"], i["kind"]) for i in result["annotation_left"]]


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


def test_two_entries_at_the_later_use_are_refused_not_guessed(reused) -> None:
    """kicad-cli takes the last entry at a path whatever its project, so a second entry at the use is unproven."""
    import copy

    root, sub = reused
    tree = write_layer.load(sub)
    symbol = next(c for c in tree.children if not c.is_atom and c.name == "symbol")
    instances = symbol.find_children("instances")[0]
    extra = copy.deepcopy(instances.find_children("project")[0])
    write_layer.set_string(extra, 0, "other")
    instances.children.append(extra)
    write_layer.save(tree, sub)
    snapshot = _sheet_bytes(root)

    result = _tools()["fix_annotation"](str(root))

    assert result["status"] == "incomplete" and result["code"] == "instance_data_unproven", result
    assert _sheet_bytes(root) == snapshot


def test_an_unrelated_duplicate_of_a_kept_reference_does_not_stop_the_per_use_step(reused) -> None:
    """Review F2: R2 also on the root (another part). The sheet's later use is still renumbered; the root R2 and
    the first use's R2 stay a duplicate, reported under annotation_left, not refused as write_not_verified."""
    root, _sub = reused
    placed = _tools()["add_symbols"](str(root), [{"lib_id": "Device:R", "x": 25.4, "y": 152.4, "ref": "R9", "value": "9k"}])
    assert placed["status"] == "ok", placed
    tree = write_layer.load(root)  # add_symbols refuses a duplicate, so R9 becomes R2 through the write layer
    for symbol in [c for c in tree.children if not c.is_atom and c.name == "symbol"]:
        prop = next((p for p in symbol.find_children("property") if p.get_string(0) == "Reference"), None)
        if prop is None or prop.get_string(1) != "R9":
            continue
        write_layer.set_string(prop, 1, "R2")
        for ref in [r for i in symbol.find_children("instances") for pr in i.find_children("project")
                    for p in pr.find_children("path") for r in p.find_children("reference")]:
            write_layer.set_string(ref, 0, "R2")
    write_layer.save(tree, root)

    result = _tools()["fix_annotation"](str(root))

    assert result["status"] == "incomplete" and result["code"] == "annotation_left", result
    assert result["per_use"]["count"] == 4
    assert [(i["reference"], i["kind"]) for i in result["annotation_left"]] == [("R2", "duplicate")]


def test_a_net_that_loses_its_class_by_the_new_references_is_named(reused) -> None:
    """Issue 770. Red before: the second use's R1 pin 2 left the class without a word."""
    root, _sub = reused
    pro = root.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    data.setdefault("net_settings", {})["netclass_patterns"] = [{"netclass": "HV", "pattern": "unconnected-(R1-*"}]
    write_layer.save_project(data, pro)

    result = _tools()["fix_annotation"](str(root))

    assert result["status"] == "ok" and result["per_use"]["count"] == 4, result
    [warning] = [w for w in result["warnings"] if w["code"] == "net_rule_orphaned"]
    assert {(c["new_name"][:17], c["old_class"], c["new_class"]) for c in warning["changes"]} == {("unconnected-(R3-P", "HV,Default", "Default")}, warning
    assert "net_rule_orphaned" in result["note"], result


def test_a_custom_rule_condition_is_named_as_not_checked(reused, monkeypatch) -> None:
    """Review 1 of ticket 770. The rules text is handed in: a test may not write a .kicad_dru by hand."""
    root, _sub = reused
    real = sheet_rename._project_rules
    rules = "(version 1) (rule r (condition \"A.NetName == 'unconnected-*'\") (constraint clearance (min 1mm)))"
    monkeypatch.setattr(sheet_rename, "_project_rules", lambda tree: (*real(tree)[:2], rules))

    result = _tools()["fix_annotation"](str(root))

    assert [w["code"] for w in result["warnings"]] == ["rules_file_not_checked"], result
    assert "A.NetName" in result["note"], result
