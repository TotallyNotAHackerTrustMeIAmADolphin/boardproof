"""find_overlaps places the Reference and Value boxes as KiCad draws them on turned and mirrored symbols (issue 223).

KiCad stores a field's angle relative to the symbol and draws the justify words swapped on 90 and 180 degree turns (a mirror
swaps one word more): the rule of issue 221 (``sheet_property_arrange.drawn_box``). The fixtures are built with the schematic tools only.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_overlaps
from boardproof import sheet_property_arrange as spa
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset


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


def _sheet(tmp_path: Path, tools: dict, turns: list[tuple[str, int | None, str | None]], lib_id: str = "Device:LED") -> Path:
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    sch = Path(made["schematic_path"])
    specs = [{"lib_id": lib_id, "x": 30.0 + 30.0 * i, "y": 60.0, "ref": f"X{i}", "value": f"VAL{i}"} for i in range(len(turns))]
    assert tools["add_symbols"](str(sch), specs)["status"] == "ok"
    for i, (_name, by, axis) in enumerate(turns):
        if by:
            assert tools["rotate_items"](str(sch), [{"references": [f"X{i}"], "by": by}])["ok"]
        if axis:
            assert tools["mirror_items"](str(sch), [{"references": [f"X{i}"], "axis": axis}])["ok"]
    return sch


def _text_text(tools: dict, sch: Path) -> list:
    return tools["find_overlaps"](str(sch), ["text_text"])["findings"]


def test_one_shared_rule_not_a_second_copy():
    src = Path(sheet_overlaps.__file__).read_text(encoding="utf-8")
    assert "_upright_flips" not in src and "_flip(" not in src
    assert spa.drawn_box is sheet_overlaps.drawn_box


def test_the_wording_of_tool_text_skill_and_architecture_is_pinned(tools):
    root = Path(__file__).resolve().parents[1]
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    text = next(t.description for t in mcp._tool_manager.list_tools() if t.name == "find_overlaps")  # type: ignore[attr-defined]
    text = " ".join(text.split())
    for phrase in ("placed as KiCad draws it: the symbol's turn and mirror applied to the field's stored angle and justify words",
                   "the two texts of a part turned 90 or 270 degrees that stand side by side are not a finding",
                   "the box of a hierarchical sheet symbol's text is not turned",
                   "so covered_fraction has the right shape there",
                   "Not measured: which unit copy of a multi-unit symbol KiCad draws"):
        assert phrase in text, phrase
    assert "Known limit: on a symbol turned 90 or 270" not in text and "which this check does not" not in text
    skill = (root / ".claude" / "skills" / "kicad-schematic" / "SKILL.md").read_text(encoding="utf-8")
    assert "the Reference and Value boxes of a turned or mirrored part are placed as KiCad draws them" in skill
    arch = (root / "docs/ARCHITECTURE.md").read_text(encoding="utf-8")
    assert "`find_overlaps` places a placed symbol's property boxes as drawn (issue 223;" in arch
    assert "since issue 223 `find_overlaps` uses the same `drawn_box`" in arch
    assert "`find_overlaps` places a box by the stored angle alone" not in arch
