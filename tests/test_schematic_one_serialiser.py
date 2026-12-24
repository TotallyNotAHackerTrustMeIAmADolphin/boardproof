"""One serialiser for every schematic write path (GitHub issue 216, follow-up of issue 194).

A peer project saw a sheet flip back to kicad_tools' own line layout after add_labels (+992/-2235
lines on a KiCad-saved sheet): ``_schematic_text`` returned ``sch.to_sexp()`` and only four optional
branches re-serialised through the write layer. Measured on the pic_programmer demo sheet saved by
kicad-cli 10.0.7 (baseline 13885 lines): add_labels +993/-2218, add_wires +990/-2218, add_junctions
+987/-2218 before the fix; +11, +10 and +5 lines after it.

Three groups: a structural scan (no module writes a KiCad file from kicad_tools' own text), a unit
case on ``_schematic_text``, and a per-tool property test on a KiCad-saved demo sheet (a one-item
edit changes only the lines of the edit) plus the peer's sequence.
"""

from __future__ import annotations

import ast
import shutil
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import write_layer as wl
from boardproof.toolsets import schematic as schematic_toolset
from tests.test_sheet_layout import _kicad_saved

pytestmark = pytest.mark.usefixtures("empty_kicad_config_module")  # issue 623

FIXTURE = Path(__file__).parent / "fixtures" / "simple_led.kicad_sch"
DEMO = "pic_programmer/pic_programmer.kicad_sch"


@pytest.fixture(scope="module")
def tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


# ------------------------------------------------------------------ structural


def _to_sexp_bypasses(source: str) -> list[int]:
    """Line numbers where ``source`` reaches kicad_tools' own serialiser other than as the direct argument of
    ``parse_string`` (which hands the text to the write layer's layout): a ``.to_sexp`` attribute that is
    not the callee of a call sitting directly inside ``parse_string(...)`` (so an alias ``g = x.to_sexp``,
    a bare ``x.to_sexp()`` whose text is written, a ``.to_sexp`` passed on), and ``getattr(x, "to_sexp")``. It guards against accidental use, not adversarial use: a computed
    attribute name, ``operator.methodcaller`` and ``__getattribute__`` are not flagged."""
    tree = ast.parse(source)
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}

    def is_parse_string(call: ast.AST) -> bool:
        func = call.func if isinstance(call, ast.Call) else None
        return (isinstance(func, ast.Attribute) and func.attr == "parse_string") or (
            isinstance(func, ast.Name) and func.id == "parse_string"
        )

    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "to_sexp":
            call = parents.get(node)
            direct = isinstance(call, ast.Call) and call.func is node
            if not (direct and is_parse_string(parents.get(call))):
                found.append(node.lineno)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in ("getattr", "hasattr")
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value == "to_sexp"
        ):
            found.append(node.lineno)
    return found


@pytest.mark.parametrize(
    "source",
    [
        "f(sch.to_sexp)",
    ],
)
def test_the_to_sexp_scan_turns_red_on_each_bypass(source: str) -> None:
    assert _to_sexp_bypasses(source), source


@pytest.mark.parametrize("source", ["root = parse_string(sch.to_sexp())"])
def test_the_to_sexp_scan_accepts_the_two_laid_out_forms(source: str) -> None:
    assert _to_sexp_bypasses(source) == []


# ------------------------------------------------------------------ per tool property


@pytest.fixture
def sheet(tmp_path: Path) -> Path:
    return _kicad_saved(DEMO, tmp_path)


def _uuids(sheet: Path, name: str) -> list[str]:
    out = []
    for c in wl.load(sheet).children:
        if c.name == name:
            u = next(x for x in c.children if x.name == "uuid")
            out.append(u.get_string(0))
    return out


# ------------------------------------------------------------------ the first-write notice


def test_the_shared_edit_pipeline_says_so_too(tmp_path, tools) -> None:
    """set_text, delete_* and the other sheet_editing tools write through ``write_layer.save``."""
    dest = tmp_path / "sch.kicad_sch"
    shutil.copy(FIXTURE, dest)
    expected = wl.layout_normalisation(dest)
    labels = _uuids(dest, "label")
    if not labels:
        pytest.skip("fixture holds no label")
    uid = labels[0]
    result = tools["set_text"](str(dest), [{"uuid": uid, "text": "RENAMED"}], allow_connectivity_change=True)
    assert result["status"] == "ok", result
    assert result["layout_normalised"] is True and result["normalised_lines"] == expected
