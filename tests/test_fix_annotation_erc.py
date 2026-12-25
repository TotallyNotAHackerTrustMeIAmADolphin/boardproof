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
