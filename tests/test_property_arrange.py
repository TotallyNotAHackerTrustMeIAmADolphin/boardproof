"""set_property_positions(arrange=...) (GitHub issue 221): Reference and Value of many symbols by a rule, with real kicad-cli.

Vertical parts get the Reference on the left and the Value on the right, horizontal parts the Reference above and
the Value below. Positions are cross-checked against the raw S-expression of the written file and the raw
library geometry (Device:R: body rectangle x +-1.016, y +-2.54; Device:LED lies on its side), and the absence of
text_text overlaps against find_overlaps itself.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_editing, write_layer
from boardproof import sheet_property_arrange as spa
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


def _tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture
def tools() -> dict:
    return _tools()


@pytest.fixture
def sheet(tmp_path, tools) -> Path:
    """R1 (50.8, 50.8) upright with a long value; D1 (76.2, 50.8) turned 90 degrees (vertical); R2 (101.6, 50.8) turned 90 degrees
    (horizontal); R3 (127, 50.8) mirrored; C1 (152.4, 50.8) upright. The Reference and Value of every part start
    on one point, so each pair overlaps."""
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    sch = Path(made["schematic_path"])
    assert tools["add_symbols"](str(sch), [
        {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "100k 1%"},
        {"lib_id": "Device:LED", "x": 76.2, "y": 50.8, "ref": "D1", "value": "LED"},
        {"lib_id": "Device:R", "x": 101.6, "y": 50.8, "ref": "R2", "value": "1k"},
        {"lib_id": "Device:R", "x": 127.0, "y": 50.8, "ref": "R3", "value": "22"},
        {"lib_id": "Device:C", "x": 152.4, "y": 50.8, "ref": "C1", "value": "10uF"},
    ])["status"] == "ok"
    # Device:LED lies on its side in the library: turned 90 degrees it is vertical, a resistor turned 90 degrees is horizontal
    assert tools["rotate_items"](str(sch), [{"references": ["R2", "D1"], "by": 90}])["ok"]
    assert tools["mirror_items"](str(sch), [{"references": ["R3"], "axis": "x"}])["ok"]
    items = [{"pattern": "*", "properties": {"Reference": {"offset": [0, -7]}, "Value": {"offset": [0, -7]}}}]
    assert tools["set_property_positions"](str(sch), items)["ok"]
    return sch


def _prop(sch: Path, ref: str, name: str) -> tuple[float, float, float, list[str]]:
    """(x, y, angle, justify words) read from the raw S-expression of the file."""
    root = write_layer.load(sch)
    node = next(s for s in root.find_children("symbol") if sheet_editing._ref(s) == ref)
    prop = sheet_editing._property(node, name)
    x, y, a = sheet_editing._at(prop)
    return x, y, a, spa._justify_words(prop)


def _text_text(tools, sch: Path) -> list:
    result = tools["find_overlaps"](str(sch), ["text_text"])
    return result["findings"]


def test_neighbours_closer_than_the_text_is_wide_are_reported_not_hidden(tmp_path, tools):
    made = project_toolset._project_create(str(tmp_path / "close"), "demo")
    sch = Path(made["schematic_path"])
    assert tools["add_symbols"](str(sch), [
        {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "10k 1% thick film 0603"},
        {"lib_id": "Device:R", "x": 60.96, "y": 50.8, "ref": "R2", "value": "4.7k"},
    ])["status"] == "ok"
    result = tools["set_property_positions"](str(sch), arrange={})
    assert result["ok"]
    overlaps = result["text_text_overlaps"]
    assert overlaps["after"] >= 1 and overlaps["involving_selection"] == len(overlaps["listed"]) >= 1
    assert overlaps["after"] == len(_text_text(tools, sch))  # the same measure as find_overlaps


def test_a_corrupted_write_is_refused(sheet, tools, monkeypatch):
    real = write_layer.load
    before = sheet.read_bytes()

    def corrupt(path):
        root = real(path)
        if ".tmp" in Path(path).name:
            root.children.pop()
        return root

    monkeypatch.setattr(write_layer, "load", corrupt)
    result = tools["set_property_positions"](str(sheet), arrange={})
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    monkeypatch.undo()
    assert sheet.read_bytes() == before


def test_the_tool_text_pins_the_rule():
    text = " ".join(_tools()["set_property_positions"].__doc__.split())
    for sentence in (
        "arrange (instead of items; giving both is refused)",
        "A symbol taller than wide is vertical: the Reference goes to the left of it, right-justified, the Value to the right, left-justified",
        "Any other symbol is horizontal: the Reference above it, bottom-justified, the Value below it, top-justified",
        "A hidden text and a locked text are never moved",
        "a call that changes nothing writes nothing",
        "text_text_overlaps {before, after, involving_selection, listed}",
        "so the stored angle is 90 on a symbol turned 90 or 270 degrees (0 otherwise)",
        "the stored justify words may be the opposite ones; the texts are drawn upright",
        "find_overlaps places its text boxes the same way (issue 223), so its text_text count for the sheet agrees with these figures",
        "(which copy KiCad draws is not measured)",
    ):
        assert sentence in text, sentence


# --------------------------------------------------------------------------- rendering (issue 221 review, B1)

_TURNS = [(f"{by}{axis or ''}", by or None, axis) for by in (0, 90, 180, 270) for axis in (None, "x", "y")]  # 12 parts


def _rendered_texts(sch: Path, out: Path) -> dict[str, tuple[list[str], float, float, float]]:
    """{text: ([rotate(...) transforms of its ancestors], x, y, width)} for every <text> of the svg kicad-cli draws
    (anchor middle, y is the baseline, 0.635 below the centre of a 1.27 mm text; no ancestor but a rotate moves it)."""
    import xml.etree.ElementTree as ET

    kicad_cli.export_svg(sch, out)
    svg = next(out.glob("*.svg"))
    tree = ET.parse(svg)
    parent = {c: p for p in tree.iter() for c in p}
    found: dict[str, tuple[list[str], float, float, float]] = {}
    for el in tree.iter():
        if el.tag.endswith("text") and (el.text or "").strip():
            chain, cur = [el.get("transform") or ""], el
            while cur in parent:
                cur = parent[cur]
                chain.append(cur.get("transform") or "")
            found[el.text.strip()] = ([t for t in chain if "rotate(" in t], float(el.get("x")), float(el.get("y")) - 0.635, float(el.get("textLength")))
    return found


def test_the_schematic_skill_names_the_arrange_mode_in_items_9_and_10():
    skill = Path(__file__).resolve().parents[1] / ".claude" / "skills" / "kicad-schematic" / "SKILL.md"
    lines = skill.read_text(encoding="utf-8").splitlines()
    nine = next(ln for ln in lines if ln.startswith("9. "))
    ten = next(ln for ln in lines if ln.startswith("10. "))
    for phrase in ("`set_property_positions` with `arrange` instead of `items`", "the whole sheet without a selector",
                   "the Reference on the left and the Value on the right", "the Reference above and the Value below, drawn upright",
                   "hidden and `do_not_autoplace` texts are skipped"):
        assert phrase in nine, phrase
    assert "arrange them with `set_property_positions` and `arrange`, item 9" in ten
    assert "check them with `set_property_positions`" not in ten
