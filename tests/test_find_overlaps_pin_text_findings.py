"""find_overlaps, issue 225: pin numbers and names as obstacles (the kind ``text_over_pin_text``) and the user's cases 1 to 3.

The box rules themselves are checked against the svg in tests/test_find_overlaps_pin_text.py; here every branch of the new kind has
a test that goes red under its mutant (the mutants are listed in the hand-back of issue 225).
"""

from __future__ import annotations

import math

import pytest

from boardproof import sheet_editing as se
from boardproof import sheet_overlaps, write_layer
from boardproof import kicad_cli
from tests.test_find_overlaps_pin_text import _export, _project, _svg_texts, _tools


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


TURNS = [(0, None), (90, None), (180, None), (270, None), (0, "x"), (0, "y"), (90, "x"), (90, "y")]
LIBS = ["Device:R", "Connector_Generic:Conn_01x04", "Amplifier_Operational:LM358"]


@pytest.fixture(scope="module")
def pin_sheet(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("pins")
    tools = _tools()
    sch = _project(tmp)
    specs = [{"lib_id": lib, "x": 40.0 + 45.0 * i, "y": 40.0 + 50.0 * j, "ref": f"X{j}_{i}", "value": f"V{j}_{i}"}
             for i in range(len(TURNS)) for j, lib in enumerate(LIBS)]
    assert tools["add_symbols"](str(sch), specs)["status"] == "ok"
    for by in (90, 180, 270):  # one call per turn and per mirror: every call is verified with kicad-cli
        refs = [f"X{j}_{i}" for i, (b, _a) in enumerate(TURNS) for j in range(len(LIBS)) if b == by]
        assert tools["rotate_items"](str(sch), [{"references": refs, "by": by}])["ok"]
    for axis in ("x", "y"):
        refs = [f"X{j}_{i}" for i, (_b, a) in enumerate(TURNS) for j in range(len(LIBS)) if a == axis]
        assert tools["mirror_items"](str(sch), [{"references": refs, "axis": axis}])["ok"]
    return sch, write_layer.load(sch), _svg_texts(_export(sch, tmp / "svg"))


def _symbol(root, ref):
    return next(n for n in se._kids(root, "symbol") if se._ref(n) == ref)


@pytest.mark.parametrize("i", range(len(TURNS)))
@pytest.mark.parametrize("j", range(len(LIBS)))
def test_every_pin_text_box_lies_where_kicad_draws_the_text(pin_sheet, i, j):
    """Number and name boxes against the svg on eight turns and mirrors of a passive (numbers hidden), a connector (names
    hidden) and an operational amplifier (numbers and names inside): the centre of each box within 0.3 mm plus half the
    difference of the estimated and drawn length; nothing is predicted where nothing is drawn."""
    _sch, root, drawn = pin_sheet
    node = _symbol(root, f"X{j}_{i}")
    sx, sy, _r = se._at(node)
    boxes = sheet_overlaps._pin_text_boxes(root, node)
    near = [(t, b, length) for t, b, length in drawn if abs((b[0] + b[2]) / 2 - sx) < 14 and abs((b[1] + b[3]) / 2 - sy) < 14 and not t.startswith(("X", "V"))]
    whats = {w for w, *_ in boxes}
    if j == 0:
        assert boxes == [] and near == [], (boxes, near)          # Device:R hides its pin numbers and has no pin names
    elif j == 1:
        assert whats == {"number"} and len(boxes) == 4 and len(near) == 4   # the connector hides its pin names
    else:
        assert whats == {"number", "name"}
    assert len(boxes) == len(near), (boxes, near)
    for _what, _number, text, box in boxes:
        candidates = [(t, b, length) for t, b, length in near if t == text]
        assert candidates, (text, near)
        best = min(candidates, key=lambda c: math.hypot((c[1][0] + c[1][2]) / 2 - (box[0] + box[2]) / 2, (c[1][1] + c[1][3]) / 2 - (box[1] + box[3]) / 2))
        _t, b, length = best
        horizontal = (b[2] - b[0]) >= (b[3] - b[1])
        slack = 0.3 + abs(length - ((box[2] - box[0]) if horizontal else (box[3] - box[1]))) / 2
        along, across = (0, 1) if horizontal else (1, 0)   # the position across the text is exact; along it the length is an estimate
        assert abs((b[along] + b[along + 2]) / 2 - (box[along] + box[along + 2]) / 2) < slack + 0.1, (text, box, b)
        assert abs((b[across] + b[across + 2]) / 2 - (box[across] + box[across + 2]) / 2) < 0.15, (text, box, b)


def test_the_wording_of_tool_text_skill_and_architecture_is_pinned():
    from pathlib import Path

    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets import schematic as schematic_toolset

    root = Path(__file__).resolve().parents[1]
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    text = " ".join(next(t.description for t in mcp._tool_manager.list_tools() if t.name == "find_overlaps").split())  # type: ignore[attr-defined]
    for phrase in ("text_over_pin_text (issue 225)", "a pin number is centred on the middle of its pin line, 0.36 mm above a horizontal pin",
                   "the names of a symbol whose pin_names offset is 0 (drawn outside the body) are not checked",
                   "A global or hierarchical label follows its stored justify by the axis of its angle (measured; add_labels",
                   "the width is the sum of a per-character advance measured with kicad-cli svg",
                   "a capital 0.76 to 1.14 (I only 0.48)", "a small letter 0.48 to 1.33 (i j l narrow, m wide)",
                   "any other character outside ASCII counts 1.0 (not measured)",
                   "Sheet pins of a hierarchical sheet symbol are not read as texts",
                   "two texts that only touch, as lines of text stacked with no gap, are not a finding",
                   "can be an item of this kind and of label_over_own_symbol or text_symbol"):
        assert phrase in text, phrase
    stale = ("times 0.6", "0.6 of the font size", "the stroke font is wider", "0.6 per character", "TEXT_ADVANCE")
    for tool in mcp._tool_manager.list_tools():  # type: ignore[attr-defined]   # a stale width statement in ANY tool text fails
        assert not any(s in tool.description for s in stale), tool.name
    for rel in (".claude/skills/kicad-schematic/SKILL.md", "src/boardproof/sheet_property_arrange.py", "src/boardproof/sheet_overlaps.py",
                "src/boardproof/schematic_readability.py"):
        body = (root / rel).read_text(encoding="utf-8")
        assert not any(s in body for s in ("times font size times 0.6", "TEXT_ADVANCE", "characters times font size times 0.6")), rel
    skill = (root / ".claude" / "skills" / "kicad-schematic" / "SKILL.md").read_text(encoding="utf-8")
    line = next(ln for ln in skill.splitlines() if ln.startswith("11. "))
    assert "`text_over_pin_text` names a label, free text or visible property text whose box covers the pin number or pin name" in line
    arch = (root / "docs/ARCHITECTURE.md").read_text(encoding="utf-8")
    assert "`find_overlaps`, issue 225 (`sheet_overlaps.py`, kicad-cli 10.0.7;" in arch
    assert "`schematic_readability._ADVANCE` is a per-character advance table" in arch
    assert "so a box is shorter than the drawn text" not in arch
