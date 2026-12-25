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
