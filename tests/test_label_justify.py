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


def test_move_labels_self_check_rejects_overwritten_justify(tmp_path, tools, monkeypatch):
    sch = _with_label(tmp_path, tools, 0, "left bottom")
    before = sch.read_bytes()
    real = sheet_editing._set_justify
    monkeypatch.setattr(sheet_editing, "_set_justify", lambda prop, words: real(prop, ["left", "bottom"]))  # the default written over the ask
    r = tools["move_labels"](str(sch), [{"texts": ["A"], "justify": "right top"}])
    assert not r["ok"] and r["code"] == "write_not_verified", r
    assert sch.read_bytes() == before
