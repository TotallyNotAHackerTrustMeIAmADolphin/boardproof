"""Issue 267: justify of add_labels and move_labels is stored as given and read back from the raw node; the stored left and
right of a property text on a symbol turned by 90 degrees is swapped against how kicad-cli draws it.

Reproduction (main c47d871): add_labels with justify "right bottom" at rotation 180 stored "left bottom" (the key was not read);
move_labels had no justify key and its refusal named only selectors. Fixtures are built through the tools on tmp_path; the raw
(justify ..) is read with the write layer and the drawing from ``kicad-cli sch export svg``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_editing
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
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


def _sheet(tmp_path) -> Path:
    return Path(project_toolset._project_create(str(tmp_path / "p"), "demo")["schematic_path"])


def test_add_labels_refuses_a_bad_justify_and_writes_nothing(tmp_path, tools):
    """One project for the whole table: no case writes anything (issue 618)."""
    sch = _sheet(tmp_path)
    with RefusalTable(sch.parent) as table:
        for bad in ["sideways", "left right", "top bottom", "left left", 3, None]:
            with table.case(bad):
                r = tools["add_labels"](str(sch), [{"kind": "label", "x": 50.8, "y": 50.8, "text": "A", "justify": bad}])
                assert r["status"] != "ok" and "justify" in str(r), (bad, r)


def test_add_labels_self_check_compares_the_justify(tmp_path, tools, monkeypatch):
    sch = _sheet(tmp_path)
    before = sch.read_bytes()
    monkeypatch.setattr(schematic_toolset, "_apply_label_justify", lambda *a, **k: None)  # a writer that drops the justify
    r = tools["add_labels"](str(sch), [{"kind": "label", "x": 50.8, "y": 50.8, "text": "A", "justify": "right bottom"}])
    assert r["status"] != "ok" and "label_justify" in str(r), r
    assert sch.read_bytes() == before


def test_add_labels_self_check_compares_the_text_of_the_paired_node(tmp_path, tools, monkeypatch):
    sch = _sheet(tmp_path)
    before = sch.read_bytes()
    real = schematic_toolset._apply_label_justify
    monkeypatch.setattr(schematic_toolset, "_apply_label_justify", lambda root, j, old: real(root, [(k, t, ["right", "top"], n) for k, t, _w, n in j], old))
    r = tools["add_labels"](str(sch), [{"kind": "label", "x": 50.8, "y": 50.8, "text": "A", "justify": "right bottom"}])
    assert r["status"] != "ok" and "label_justify" in str(r), r  # a writer that overwrites the words with another value
    assert sch.read_bytes() == before


# --------------------------------------------------------------------------- move_labels


def _with_label(tmp_path, tools, rotation=0, justify=None):
    sch = _sheet(tmp_path)
    spec = {"kind": "label", "x": 50.8, "y": 50.8, "text": "A", "rotation": rotation}
    if justify:
        spec["justify"] = justify
    assert tools["add_labels"](str(sch), [spec])["status"] == "ok"
    return sch


def test_move_labels_self_check_compares_the_justify(tmp_path, tools, monkeypatch):
    sch = _with_label(tmp_path, tools, 0, "left bottom")
    before = sch.read_bytes()
    monkeypatch.setattr(sheet_editing, "_set_justify", lambda prop, words: None)  # a move that keeps the old justify
    r = tools["move_labels"](str(sch), [{"texts": ["A"], "justify": "right top"}])
    assert not r["ok"] and r["code"] == "write_not_verified" and "label_justify" in str(r), r
    assert sch.read_bytes() == before


def test_move_labels_self_check_rejects_overwritten_justify(tmp_path, tools, monkeypatch):
    sch = _with_label(tmp_path, tools, 0, "left bottom")
    before = sch.read_bytes()
    real = sheet_editing._set_justify
    monkeypatch.setattr(sheet_editing, "_set_justify", lambda prop, words: real(prop, ["left", "bottom"]))  # the default written over the ask
    r = tools["move_labels"](str(sch), [{"texts": ["A"], "justify": "right top"}])
    assert not r["ok"] and r["code"] == "write_not_verified", r
    assert sch.read_bytes() == before


def test_the_tool_text_names_justify():
    add = " ".join(_doc("add_labels").split())
    assert "justify (label, global and hier only" in add and "left bottom" in add


def _doc(name: str) -> str:
    mcp = MCPServer("t")
    schematic_toolset.build(mcp)
    return next(t.fn.__doc__ for t in mcp._tool_manager.list_tools() if t.name == name)  # type: ignore[attr-defined]


def test_the_tool_texts_say_which_turns_swap_the_stored_justify():
    text = " ".join(_doc("set_property_positions").split())
    for sentence in (
        '"left" in a stored justify is the text starting at the anchor and running right',
        "the stored words are drawn swapped (left runs left, right runs right) on a symbol turned 90 or 180 degrees, with or without "
        "mirror_items axis x, and on a symbol turned 0 or 270 degrees with axis y; every other turn and mirror draws left and right as stored",
        "(measured with kicad-cli sch export svg; the tests are tests/test_label_justify.py and tests/test_property_justify_options.py)",
    ):
        assert sentence in text, sentence
    skill = (Path(__file__).resolve().parents[1] / ".claude" / "skills" / "kicad-schematic" / "SKILL.md").read_text(encoding="utf-8")
    assert "stored `left` and `right` justify of a property text is swapped against the drawing" in skill


def test_the_texts_say_the_words_are_stored_in_kicad_order():
    sentence = 'its words in KiCad order (left or right, then top or bottom, then mirror: "bottom right" is stored as "right bottom")'
    for name in ("add_labels", "move_labels"):
        text = " ".join(_doc(name).split())
        assert sentence in text and "written as given" not in text, name
    skill = (Path(__file__).resolve().parents[1] / ".claude" / "skills" / "kicad-schematic" / "SKILL.md").read_text(encoding="utf-8")
    assert "stored with its words in KiCad order (`left` or `right`, then `top` or `bottom`, then `mirror`: `bottom right` is stored as `right bottom`)" in skill
    assert "stored as given" not in skill
