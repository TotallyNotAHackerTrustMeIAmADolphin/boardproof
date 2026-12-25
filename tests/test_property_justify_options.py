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
from tests.test_label_justify import TURNS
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


@pytest.mark.parametrize("asked,stored", [("center", ""), ("center top", "top"), ("left center", "left"), ("center center", ""),
                                          ("bottom center mirror", "bottom mirror")])
def test_center_is_the_absence_of_a_word_on_its_axis(tmp_path, tools, asked, stored):
    sch = _one(tmp_path, tools)
    assert _set(tools, sch, {"justify": "left bottom"})["ok"]
    assert _justify(sch) == "left bottom"
    r = _set(tools, sch, {"justify": asked})
    assert r["ok"], r
    assert _justify(sch) == stored


def test_center_is_drawn_centred_on_the_anchor_and_left_is_not(tmp_path, tools):
    sch = _one(tmp_path, tools)
    # angle 0: the texts of a new Device:R stand at the library's angle 90 (issue 721), and "left" then does not run right
    assert _set(tools, sch, {"offset": [0, 8], "angle": 0, "justify": "left"}, name="Value")["ok"]
    assert _set(tools, sch, {"offset": [0, -8], "angle": 0, "justify": "center"}, name="Reference")["ok"]
    drawn = _rendered_texts(sch, tmp_path / "svg")
    assert drawn["R1"][1] == pytest.approx(50.8, abs=0.01)  # the middle of the text is on the anchor column
    assert drawn["10k"][1] > 50.8 + 0.5  # "left" starts at the anchor and runs right


@pytest.mark.parametrize("bad", ["center center center", "left top center", "left right center", "centre", "center left left"])
def test_a_bad_center_form_is_refused_and_writes_nothing(tmp_path, tools, bad):
    sch = _one(tmp_path, tools)
    before = sch.read_bytes()
    r = _set(tools, sch, {"justify": bad})
    assert r["ok"] is False and r["code"] == "invalid_spec", r
    assert sch.read_bytes() == before


@pytest.mark.parametrize("words", ["center", "left center", "center bottom"])
def test_add_labels_and_add_text_still_refuse_center(tmp_path, tools, words):
    """"center" is a property-text form only: the shared word check of labels and free text must not learn it."""
    sch = _one(tmp_path, tools)
    before = sch.read_bytes()
    r = tools["add_labels"](str(sch), [{"kind": "label", "x": 50.8, "y": 30.48, "text": "LA", "justify": words}])
    assert r["status"] != "ok" and sch.read_bytes() == before, r
    r = tools["add_text"](str(sch), [{"x": 50.8, "y": 30.48, "text": "TT", "justify": words}])
    assert not r.get("ok", r.get("status") == "ok") and sch.read_bytes() == before, r


# --------------------------------------------------------------------------- as_drawn


def test_as_drawn_puts_each_side_where_it_is_drawn_on_every_turn_and_mirror(tmp_path, tools):
    """Reference "left bottom" and Value "right top", each 8 mm from the symbol: drawn, the Reference runs right of its anchor and
    lies above it, the Value runs left of its anchor and lies below it, on all 12 turns and mirrors, whatever is stored."""
    sch = Path(project_toolset._project_create(str(tmp_path / "p"), "demo")["schematic_path"])
    specs = [{"lib_id": "Device:R", "x": 30.0 + 30.0 * i, "y": 60.0, "ref": f"X{i}", "value": f"VAL{i}"} for i in range(len(TURNS))]
    assert tools["add_symbols"](str(sch), specs)["status"] == "ok"
    stored = {}
    for i, (by, axis) in enumerate(TURNS):
        if by:
            assert tools["rotate_items"](str(sch), [{"references": [f"X{i}"], "by": by}])["ok"]
        if axis:
            assert tools["mirror_items"](str(sch), [{"references": [f"X{i}"], "axis": axis}])["ok"]
        angle = 90 if by in (90, 270) else 0
        r = tools["set_property_positions"](str(sch), [{"references": [f"X{i}"], "properties": {
            "Reference": {"offset": [0, -8], "angle": angle, "justify": "left bottom", "as_drawn": True},
            "Value": {"offset": [0, 8], "angle": angle, "justify": "right top", "as_drawn": True}}}])
        assert r["ok"], (by, axis, r)
        stored[(by, axis)] = (_justify(sch, f"X{i}", "Reference"), _justify(sch, f"X{i}", "Value"))
    drawn = _rendered_texts(sch, tmp_path / "svg")
    for i, (by, axis) in enumerate(TURNS):
        ax = 30.0 + 30.0 * i
        rot, cx, cy, _w = drawn[f"X{i}"]
        assert not rot and cx > ax and cy < 52.0, (by, axis, "Reference", cx - ax, cy)
        rot, cx, cy, _w = drawn[f"VAL{i}"]
        assert not rot and cx < ax and cy > 68.0, (by, axis, "Value", cx - ax, cy)
    # the stored words are not the drawn ones everywhere (otherwise the option would do nothing)
    assert stored[(0, None)] == ("left bottom", "right top")
    assert stored[(90, None)] == ("right top", "left bottom")
    assert stored[(0, "y")] == ("right bottom", "left top")
    assert stored[(0, "x")] == ("left top", "right bottom")
    assert stored[(180, "y")] == ("left top", "right bottom")  # 180 then y is the mirror about x


def test_without_as_drawn_the_words_are_stored_as_given(tmp_path, tools):
    sch = _one(tmp_path, tools)
    assert tools["rotate_items"](str(sch), [{"references": ["R1"], "by": 180}])["ok"]
    assert _set(tools, sch, {"angle": 0, "justify": "left bottom"})["ok"]
    assert _justify(sch) == "left bottom"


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


@pytest.mark.parametrize("change", [{"as_drawn": True}, {"as_drawn": "yes", "justify": "left"}, {"as_drawn": 1, "justify": "left"}])
def test_as_drawn_needs_a_justify_and_a_bool(tmp_path, tools, change):
    sch = _one(tmp_path, tools)
    before = sch.read_bytes()
    r = _set(tools, sch, change)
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


def test_as_drawn_over_several_symbols_in_one_item_stores_the_same_words_for_each(tmp_path, tools):
    sch = _row(tmp_path, tools)
    assert tools["rotate_items"](str(sch), [{"references": ["R1", "R2", "R3"], "by": 180}])["ok"]
    change = {"offset": [0, -8], "angle": 0, "justify": "left bottom", "as_drawn": True}
    dry = tools["set_property_positions"](str(sch), [{"references": ["R1", "R2", "R3"], "properties": {"Reference": change}}], dry_run=True)
    assert [e["justify"] for e in dry["would_update"]] == ["right top"] * 3, dry
    r = tools["set_property_positions"](str(sch), [{"references": ["R1", "R2", "R3"], "properties": {"Reference": change}}])
    assert r["ok"], r
    assert [_justify(sch, f"R{i}", "Reference") for i in (1, 2, 3)] == ["right top"] * 3
    drawn = _rendered_texts(sch, tmp_path / "svg")
    for i in (1, 2, 3):
        rot, cx, cy, _w = drawn[f"R{i}"]
        assert not rot and cx > 30.0 * i and cy < 52.0, (i, cx, cy)  # drawn running right of the anchor and above it


def test_as_drawn_over_two_units_of_one_part_stores_the_same_words(tmp_path, tools):
    sch = Path(project_toolset._project_create(str(tmp_path / "p"), "demo")["schematic_path"])
    lm = "Amplifier_Operational:LM324"
    assert tools["add_symbols"](str(sch), [
        {"lib_id": lm, "x": 50.8, "y": 60.0, "ref": "U1", "value": "LM324", "unit": 1},
        {"lib_id": lm, "x": 101.6, "y": 60.0, "ref": "U1", "value": "LM324", "unit": 2}])["status"] == "ok"
    assert tools["rotate_items"](str(sch), [{"references": ["U1"], "by": 90}])["ok"]
    r = tools["set_property_positions"](str(sch), [{"references": ["U1"], "properties": {
        "Value": {"offset": [0, 8], "angle": 90, "justify": "left bottom", "as_drawn": True}}}])
    assert r["ok"] and len(r["updated"]) == 2, r
    assert [e["justify"] for e in r["updated"]] == ["right top"] * 2, r  # turned 90, no mirror: both words swapped


def test_as_drawn_decides_per_symbol_when_each_keeps_its_own_angle_and_refuses_a_shared_angle_with_a_true_reason(tmp_path, tools):
    sch = _row(tmp_path, tools, n=2)
    assert tools["rotate_items"](str(sch), [{"references": ["R2"], "by": 90}])["ok"]
    assert _set(tools, sch, {"angle": 90}, name="Reference", ref="R2")["ok"]
    both = [{"references": ["R1", "R2"], "properties": {"Reference": {"justify": "left bottom", "as_drawn": True}}}]
    # R1 is as add_symbols leaves it: at the library's angle 90 (issue 721), so not upright; the refusal says what to give
    before = sch.read_bytes()
    r = tools["set_property_positions"](str(sch), both)
    assert r["ok"] is False and r["code"] == "invalid_spec" and "R1" in r["reason"] and "give 'angle': 0" in r["reason"], r
    assert sch.read_bytes() == before
    assert _set(tools, sch, {"angle": 0}, name="Reference")["ok"]
    r = tools["set_property_positions"](str(sch), both)  # no angle given: each text keeps its own, upright on both
    assert r["ok"], r
    assert (_justify(sch, "R1", "Reference"), _justify(sch, "R2", "Reference")) == ("left bottom", "right top")
    before = sch.read_bytes()
    r = tools["set_property_positions"](str(sch), [{"references": ["R1", "R2"], "properties": {
        "Reference": {"angle": 0, "justify": "left", "as_drawn": True}}}])
    assert r["ok"] is False and r["code"] == "invalid_spec" and "R2" in r["reason"] and "item of its own" in r["reason"], r
    assert sch.read_bytes() == before


def test_as_drawn_with_nothing_to_flip_does_not_ask_for_an_upright_angle(tmp_path, tools):
    sch = _one(tmp_path, tools)
    for words in ("", "center", "mirror"):
        r = _set(tools, sch, {"angle": 90, "justify": words, "as_drawn": True})
        assert r["ok"], (words, r)
    assert _justify(sch) == "mirror"


# measured with kicad-cli sch export svg: the (rotate_items by, mirror_items axis) whose stored top and bottom are drawn swapped
VERTICAL_SWAPPED = {(0, "x"), (90, None), (90, "y"), (180, None), (180, "y"), (270, "x")}


def test_the_stored_top_and_bottom_of_a_property_against_the_drawing(tmp_path, tools):
    sch = Path(project_toolset._project_create(str(tmp_path / "p"), "demo")["schematic_path"])
    specs = [{"lib_id": "Device:R", "x": 30.0 + 30.0 * i, "y": 60.0, "ref": f"X{i}", "value": f"VAL{i}"} for i in range(len(TURNS))]
    assert tools["add_symbols"](str(sch), specs)["status"] == "ok"
    for i, (by, axis) in enumerate(TURNS):
        if by:
            assert tools["rotate_items"](str(sch), [{"references": [f"X{i}"], "by": by}])["ok"]
        if axis:
            assert tools["mirror_items"](str(sch), [{"references": [f"X{i}"], "axis": axis}])["ok"]
        angle = 90 if by in (90, 270) else 0
        assert tools["set_property_positions"](str(sch), [{"references": [f"X{i}"], "properties": {
            "Reference": {"offset": [0, -8], "angle": angle, "justify": "top"}, "Value": {"offset": [0, 8], "angle": angle, "justify": "bottom"}}}])["ok"]
    drawn = _rendered_texts(sch, tmp_path / "svg")
    swapped = set()
    for i, key in enumerate(TURNS):
        top_runs_below = drawn[f"X{i}"][2] > 52.0  # stored "top" is the text hanging below its anchor when drawn as stored
        bottom_runs_above = drawn[f"VAL{i}"][2] < 68.0
        assert top_runs_below == bottom_runs_above, key
        if not top_runs_below:
            swapped.add(key)
    assert swapped == VERTICAL_SWAPPED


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
