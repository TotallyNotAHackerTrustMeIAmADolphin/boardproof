"""Issue 513: set_property_positions takes justify "center", justify words as drawn (as_drawn) and a text size.

Reproduction (base 569311d): justify "center" was refused (invalid_spec, words from left/right/top/bottom/mirror), the only way to
centre a text was ""; the stored left/right swap on turned and mirrored symbols had to be learnt by render-and-retry; no key set the
size. Fixtures are built through the tools on tmp_path; the raw (justify ..) and (size ..) are read from the node and the drawing
from ``kicad-cli sch export svg``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_editing, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests.test_property_arrange import _rendered_texts
from tests._refusal_table import RefusalTable


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture
def tools():
    mcp = MCPServer("t")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _one(tmp_path, tools) -> Path:
    sch = Path(project_toolset._project_create(str(tmp_path / "p"), "demo")["schematic_path"])
    assert tools["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 50.8, "y": 60.0, "ref": "R1", "value": "10k"}])["status"] == "ok"
    return sch


def _prop(sch: Path, ref: str, name: str):
    for n in write_layer.load(sch).children:
        if not n.is_atom and n.name == "symbol" and any(not c.is_atom and c.name == "property" and c.get_string(0) == "Reference"
                                                       and c.get_string(1) == ref for c in n.children):
            return next(c for c in n.children if not c.is_atom and c.name == "property" and c.get_string(0) == name)
    raise AssertionError(ref)


def _justify(sch: Path, ref: str = "R1", name: str = "Value") -> str:
    return " ".join(sheet_editing._raw_justify(_prop(sch, ref, name)))


def _set(tools, sch, change, name="Value", ref="R1", **kw):
    return tools["set_property_positions"](str(sch), [{"references": [ref], "properties": {name: change}}], **kw)


# --------------------------------------------------------------------------- center


def test_center_is_drawn_centred_on_the_anchor_and_left_is_not(tmp_path, tools):
    sch = _one(tmp_path, tools)
    assert _set(tools, sch, {"offset": [0, 8], "justify": "left"}, name="Value")["ok"]
    assert _set(tools, sch, {"offset": [0, -8], "justify": "center"}, name="Reference")["ok"]
    drawn = _rendered_texts(sch, tmp_path / "svg")
    assert drawn["R1"][1] == pytest.approx(50.8, abs=0.01)  # the middle of the text is on the anchor column
    assert drawn["10k"][1] > 50.8 + 0.5  # "left" starts at the anchor and runs right


# --------------------------------------------------------------------------- as_drawn


def test_as_drawn_refuses_a_text_not_drawn_upright_and_writes_nothing(tmp_path, tools):
    """Only the upright rule is measured (stored angle 0 on a symbol turned 0 or 180, 90 on 90 or 270): refuse the rest."""
    sch = _one(tmp_path, tools)
    before = sch.read_bytes()
    r = _set(tools, sch, {"angle": 90, "justify": "left", "as_drawn": True})
    assert r["ok"] is False and r["code"] == "invalid_spec" and "upright" in r["reason"], r
    assert sch.read_bytes() == before
    assert tools["rotate_items"](str(sch), [{"references": ["R1"], "by": 90}])["ok"]
    before = sch.read_bytes()
    r = _set(tools, sch, {"angle": 0, "justify": "left", "as_drawn": True})  # a stored 0 on a symbol turned 90 is drawn sideways
    assert r["ok"] is False and r["code"] == "invalid_spec", r
    assert sch.read_bytes() == before


def test_as_drawn_false_is_the_stored_form(tmp_path, tools):
    sch = _one(tmp_path, tools)
    assert tools["mirror_items"](str(sch), [{"references": ["R1"], "axis": "y"}])["ok"]
    assert _set(tools, sch, {"justify": "left", "as_drawn": False})["ok"]
    assert _justify(sch) == "left"


# --------------------------------------------------------------------------- size


def test_size_sets_both_numbers_of_the_font_and_is_drawn_wider(tmp_path, tools):
    sch = _one(tmp_path, tools)
    assert _set(tools, sch, {"offset": [0, 8]}, name="Value")["ok"]
    narrow = _rendered_texts(sch, tmp_path / "svg1")["10k"][3]
    r = _set(tools, sch, {"size": 2.54}, name="Value")
    assert r["ok"] and r["updated"][0]["size"] == 2.54, r
    font = _prop(sch, "R1", "Value").find_children("effects")[0].find_children("font")[0]
    assert [float(a.value) for a in font.find_children("size")[0].children] == [2.54, 2.54]
    wide = _rendered_texts(sch, tmp_path / "svg2")["10k"][3]
    assert 1.8 * narrow < wide < 2.1 * narrow  # twice the size; the drawn width has a constant part that does not scale


def test_size_keeps_the_rest_of_the_effects(tmp_path, tools):
    sch = _one(tmp_path, tools)
    assert _set(tools, sch, {"justify": "left bottom", "size": 1.0})["ok"]
    assert _justify(sch) == "left bottom"
    assert _set(tools, sch, {"size": 1.5})["ok"]
    assert _justify(sch) == "left bottom"


def test_a_bad_size_is_refused_and_writes_nothing(tmp_path, tools):
    """One project for the whole table: no case writes anything (issue 618)."""
    sch = _one(tmp_path, tools)
    with RefusalTable(sch.parent) as table:
        for bad in (0, 0.05, 50.1, -1, True, "1.27", None, float("nan")):
            with table.case(bad):
                r = _set(tools, sch, {"size": bad})
                assert r["ok"] is False and r["code"] == "invalid_spec", (bad, r)


def test_the_tool_text_names_the_new_keys_and_stays_true():
    mcp = MCPServer("t")
    schematic_toolset.build(mcp)
    text = " ".join(next(t.fn.__doc__ for t in mcp._tool_manager.list_tools() if t.name == "set_property_positions").split())  # type: ignore[attr-defined]
    for sentence in ('"center" for an axis leaves that axis without a word', "`as_drawn` true", "`size`"):
        assert sentence in text, sentence


# --------------------------------------------------------------------------- review round: several symbols in one item, vertical rule, echo


def _row(tmp_path, tools, n=3, lib="Device:R", extra=None):
    sch = Path(project_toolset._project_create(str(tmp_path / "p"), "demo")["schematic_path"])
    specs = [{"lib_id": lib, "x": 30.0 + 30.0 * i, "y": 60.0, "ref": f"R{i + 1}", "value": f"V{i + 1}", **(extra or {})} for i in range(n)]
    assert tools["add_symbols"](str(sch), specs)["status"] == "ok"
    return sch


def test_as_drawn_with_nothing_to_flip_does_not_ask_for_an_upright_angle(tmp_path, tools):
    sch = _one(tmp_path, tools)
    for words in ("", "center", "mirror"):
        r = _set(tools, sch, {"angle": 90, "justify": words, "as_drawn": True})
        assert r["ok"], (words, r)
    assert _justify(sch) == "mirror"


def test_the_tool_text_states_the_vertical_rule_and_as_drawn_without_the_old_overclaim():
    mcp = MCPServer("t")
    schematic_toolset.build(mcp)
    text = " ".join(next(t.fn.__doc__ for t in mcp._tool_manager.list_tools() if t.name == "set_property_positions").split())  # type: ignore[attr-defined]
    for sentence in (
        "The stored top and bottom words are drawn swapped on a symbol turned 90 or 180 degrees, with or without mirror_items axis y, "
        "and on a symbol turned 0 or 270 degrees with axis x",
        "every other turn and mirror draws that axis as stored",
        "justify is the stored word, which under `as_drawn` can differ from the asked word",
        "justify, and size when asked}",
    ):
        assert sentence in text, sentence
    assert "every other turn and mirror draws them as stored" not in text


def test_size_is_echoed_only_when_asked(tmp_path, tools):
    sch = _one(tmp_path, tools)
    r = _set(tools, sch, {"angle": 0})
    assert r["ok"] and "size" not in r["updated"][0], r


def test_as_drawn_flips_a_single_vertical_word(tmp_path, tools):
    sch = _one(tmp_path, tools)
    assert tools["rotate_items"](str(sch), [{"references": ["R1"], "by": 90}])["ok"]
    assert _set(tools, sch, {"angle": 90, "justify": "top", "as_drawn": True})["ok"]
    assert _justify(sch) == "bottom"  # turned 90, no mirror: both axes swapped
