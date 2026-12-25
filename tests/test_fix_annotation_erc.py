"""fix_annotation against kicad-cli's ERC, case by case (issue 184, former issue 130).

Measured with kicad-cli 10.0.7: its ERC reports NO annotation finding at all (neither ``unannotated`` nor
``duplicate_reference``), not for an R twice, not for ``R?``, not for a duplicated power symbol. The
checker only runs in KiCad's master branch ("headless runs never checked annotation"). So ERC can never
show a miss of ``fix_annotation``; the tool's own result has to say what it leaves. fix_annotation repairs
stock ``power:`` references only (issue 35), so a duplicated or unannotated ordinary symbol stays, and
the result says so: ``status`` incomplete, ``code`` annotation_left, ``annotation_left`` listing each one.

Fixtures are built through the tools; the second use of a sheet file goes through the write layer
(as tests/test_get_properties.py ``_use_mcu_twice``).
"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset

ANNOTATION_ERC_TYPES = {"unannotated", "duplicate_reference"}
LM324 = "Amplifier_Operational:LM324"


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture
def tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _root(tmp_path) -> Path:
    return Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])


def _place(tools, sch: Path, *items: tuple[str, str, float, float, dict]) -> None:
    for lib, ref, x, y, extra in items:
        result = tools["add_symbols"](str(sch), [{"lib_id": lib, "x": x, "y": y, "ref": ref, **extra}])
        if result.get("code") == "duplicate_reference":  # add_symbols refuses it: the faulty sheet is made through the write layer
            result = tools["add_symbols"](str(sch), [{"lib_id": lib, "x": x, "y": y, "ref": "DUPTMP1", **extra}])
            _rename(sch, "DUPTMP1", ref)
        assert result["status"] == "ok", result


def _rename(sch: Path, old: str, new: str) -> None:
    """Every Reference property and instance reference reading ``old`` now reads ``new``."""
    tree = write_layer.load(sch)
    stack = [tree]
    while stack:
        node = stack.pop()
        if node.is_atom:
            continue
        if (node.name == "reference" or (node.name == "property" and node.get_string(0) == "Reference")) \
                and node.get_string(1 if node.name == "property" else 0) == old:
            write_layer.set_string(node, 1 if node.name == "property" else 0, new)
        stack.extend(node.children)
    write_layer.save(tree, sch)


def _erc_types(sch: Path) -> set[str]:
    report = kicad_cli.run_erc(sch)
    return {v["type"] for s in report.get("sheets", []) for v in s.get("violations", [])}


def _bytes(folder: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(folder.glob("*.kicad_sch"))}


def _use_child_twice(root: Path, child: Path, second_ref: str) -> None:
    """The child sheet used a second time; its symbol carries ``second_ref`` in that use."""
    tree = write_layer.load(root)
    sheet = tree.find_children("sheet")[0]
    twin = copy.deepcopy(sheet)
    write_layer.set_string(twin.find_children("uuid")[0], 0, "11111111-2222-4333-8444-555555555555")
    for prop in twin.find_children("property"):
        if prop.get_string(0) == "Sheetname":
            write_layer.set_string(prop, 1, "Twin")
    for at in twin.find_children("at"):
        write_layer.set_number(at, 1, 160.02)
    tree.children.insert(tree.children.index(sheet) + 1, twin)
    twin_path = "/" + tree.find_children("uuid")[0].get_string(0) + "/11111111-2222-4333-8444-555555555555"
    write_layer.save(tree, root)
    ctree = write_layer.load(child)
    sym = next(c for c in ctree.find_children("symbol") if c.find("lib_id") is not None)
    project_node = sym.find_children("instances")[0].find_children("project")[0]
    second = copy.deepcopy(project_node.find_children("path")[0])
    write_layer.set_string(second, 0, twin_path)
    write_layer.set_string(second.find_children("reference")[0], 0, second_ref)
    project_node.children.append(second)
    write_layer.save(ctree, child)


def _left(result: dict) -> list[tuple[str, str]]:
    return sorted((e["reference"], e["kind"]) for e in result.get("annotation_left", []))


def _refused_and_untouched(tools, sch: Path, expected: list[tuple[str, str]]) -> dict:
    assert not (_erc_types(sch) & ANNOTATION_ERC_TYPES)  # kicad-cli 10.0.7 has no annotation check
    before = _bytes(sch.parent)
    result = tools["fix_annotation"](str(sch))
    assert result["status"] == "incomplete" and result["code"] == "annotation_left", result
    assert result["changed"] is False and _left(result) == expected, result
    assert "not repaired" in result["reason"] and "ERC" in result["reason"]
    assert _bytes(sch.parent) == before
    return result


def test_the_same_reference_twice_on_one_sheet_is_left_and_reported(tools, tmp_path) -> None:
    sch = _root(tmp_path)
    _place(tools, sch, ("Device:R", "R1", 50.8, 50.8, {}), ("Device:R", "R1", 76.2, 50.8, {}))
    _refused_and_untouched(tools, sch, [("R1", "duplicate")])


def test_an_unannotated_resistor_is_left_and_reported(tools, tmp_path) -> None:
    sch = _root(tmp_path)
    _place(tools, sch, ("Device:R", "R?", 50.8, 50.8, {}))
    _refused_and_untouched(tools, sch, [("R?", "unannotated")])


def test_units_one_and_two_of_one_part_are_not_a_duplicate(tools, tmp_path) -> None:
    sch = _root(tmp_path)
    _place(tools, sch, (LM324, "U1", 76.2, 50.8, {"unit": 1}), (LM324, "U1", 76.2, 88.9, {"unit": 2}))
    assert not (_erc_types(sch) & ANNOTATION_ERC_TYPES)
    before = _bytes(sch.parent)
    result = tools["fix_annotation"](str(sch))
    assert result["status"] == "ok" and result["changed"] is False and "annotation_left" not in result, result
    assert _bytes(sch.parent) == before


def test_the_same_unit_twice_is_left_and_reported(tools, tmp_path) -> None:
    sch = _root(tmp_path)
    _place(tools, sch, (LM324, "U1", 76.2, 50.8, {"unit": 1}), (LM324, "U1", 76.2, 88.9, {"unit": 1}))
    _refused_and_untouched(tools, sch, [("U1", "duplicate")])


def _twice_used(tools, tmp_path, second_ref: str) -> Path:
    root = _root(tmp_path)
    assert tools["create_sheets"](str(root), [{"file": "child.kicad_sch"}])["status"] == "ok"
    child = root.parent / "child.kicad_sch"
    _place(tools, child, ("Device:R", "R20", 50.8, 50.8, {}))
    placed = tools["add_sheet_symbols"](str(root), [{"file": "child.kicad_sch", "name": "Child", "x": 101.6, "y": 50.8,
                                                      "pins": [{"name": "X", "direction": "input"}]}])
    assert placed["status"] == "ok", placed
    _use_child_twice(root, child, second_ref)
    return root


def test_a_sheet_file_used_twice_with_the_same_reference_gets_one_reference_per_use(tools, tmp_path) -> None:
    """Issue 183 (former issue 88 item 4): the later use is renumbered, so nothing is left."""
    root = _twice_used(tools, tmp_path, "R20")
    result = tools["fix_annotation"](str(root))
    assert result["status"] == "ok" and "annotation_left" not in result, result
    assert result["references_after"] == ["R1", "R20"] and result["per_use"]["count"] == 1, result


def test_a_sheet_file_used_twice_with_another_reference_per_use_is_clean(tools, tmp_path) -> None:
    root = _twice_used(tools, tmp_path, "R21")
    assert not (_erc_types(root) & ANNOTATION_ERC_TYPES)
    result = tools["fix_annotation"](str(root))
    assert result["status"] == "ok" and result["changed"] is False and "annotation_left" not in result, result


def test_a_duplicated_power_reference_is_repaired_and_nothing_is_left(tools, tmp_path) -> None:
    sch = _root(tmp_path)
    _place(tools, sch, ("power:GND", "#PWR01", 50.8, 50.8, {}), ("power:GND", "#PWR01", 76.2, 50.8, {}))
    assert not (_erc_types(sch) & ANNOTATION_ERC_TYPES)  # the positive control: ERC does not see it either
    result = tools["fix_annotation"](str(sch))
    assert result["status"] == "ok" and result["changed"] is True, result
    assert result["references_before"] == ["#PWR01", "#PWR01"] and result["references_after"] == ["#PWR01", "#PWR02"]
    assert "annotation_left" not in result


def _all_refs(project_sheet: Path) -> list[str]:
    from boardproof import sheet_tree

    return sorted(r for r, _ in sheet_tree.placed_references(sheet_tree.walk(project_sheet)))


def test_a_run_never_gives_a_stock_symbol_a_reference_another_symbol_holds(tools, tmp_path) -> None:
    """The library plans from the stock power symbols only; a reference a symbol outside the stock rule holds
    (here a resistor named #PWR01, in the demo interf_u a project-library GND) was free to it, so the run made
    a duplicate. Issue 184 review: every reference any placed unit holds is taken."""
    sch = _root(tmp_path)
    _place(tools, sch, ("Device:R", "#PWR01", 25.4, 50.8, {}),
           ("power:GND", "#PWR01", 50.8, 50.8, {}), ("power:GND", "#PWR01", 76.2, 50.8, {}))
    result = tools["fix_annotation"](str(sch))
    assert result["status"] == "ok" and result["changed"] is True and "annotation_left" not in result, result
    refs = _all_refs(sch)
    assert refs.count("#PWR01") == 1 and len(set(refs)) == len(refs), refs


def test_a_failing_post_check_is_incomplete_not_ok(tools, tmp_path, monkeypatch) -> None:
    from boardproof import sheet_tree

    sch = _root(tmp_path)
    _place(tools, sch, ("Device:R", "R1", 50.8, 50.8, {}))
    real, calls = sheet_tree.walk, []

    def walk(path, *a, **k):
        calls.append(path)
        if len(calls) == 3:  # 1 before, 2 the references after, 3 the post-check
            raise RuntimeError("boom")
        return real(path, *a, **k)

    monkeypatch.setattr(sheet_tree, "walk", walk)
    result = tools["fix_annotation"](str(sch))
    assert len(calls) == 3 and result["status"] == "incomplete" and "boom" in result["reason"], result


def test_a_reused_sheet_symbol_without_an_entry_for_one_use_is_refused(tools, tmp_path) -> None:
    """Use 2 has no (instances) entry, so its reference falls back to the symbol's own Reference text (R20),
    the same as use 1's: the per-use step cannot write that use and refuses (issue 183), never calls it annotated."""
    root = _twice_used(tools, tmp_path, "R21")
    child = root.parent / "child.kicad_sch"
    ctree = write_layer.load(child)
    sym = next(c for c in ctree.find_children("symbol") if c.find("lib_id") is not None)
    project_node = sym.find_children("instances")[0].find_children("project")[0]
    project_node.children.remove(project_node.find_children("path")[1])
    write_layer.save(ctree, child)
    result = tools["fix_annotation"](str(root))
    assert result["status"] == "incomplete" and result["code"] == "instance_data_unproven", result
