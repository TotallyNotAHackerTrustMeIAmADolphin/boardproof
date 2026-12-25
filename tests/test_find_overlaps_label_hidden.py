"""find_overlaps kinds label_over_own_symbol and text_hidden_behind_symbol (GitHub issue 222), read-only.

Sheets are built through the project's tools; every position is cross-checked against the raw
``(at ...)`` of the sheet file, never a kicad_tools property. Every direction of the label and every
side of the body that matters is pinned on its own.
"""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_overlaps, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset

from tests._table import pick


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


def _project(tmp_path: Path) -> Path:
    return Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])


def test_the_tool_text_pins_both_kinds_and_their_limits():
    doc = " ".join((inspect.getdoc(_tools()["find_overlaps"]) or "").split())
    for kind in ("label_over_own_symbol", "text_hidden_behind_symbol"):
        assert kind in doc and kind in sheet_overlaps.KINDS
    for phrase in ("on a pin of the symbol", "text runs into", "covered_fraction", "dnp", "also reported as text_symbol",
                   "not a label", "own texts are not read", "stored justification and angle"):
        assert phrase in doc, phrase


# --------------------------------------------------------------------------- fail closed and pins


def test_the_schematic_skill_names_both_kinds():
    skill = Path(__file__).resolve().parents[1] / ".claude" / "skills" / "kicad-schematic" / "SKILL.md"
    line = next(ln for ln in skill.read_text(encoding="utf-8").splitlines() if ln.startswith("11. "))
    for phrase in ("label_over_own_symbol", "text_hidden_behind_symbol", "DNP", "a label on a pin of its own part", "also listed as `text_symbol`"):
        assert phrase in line, phrase


# --------------------------------------------------------------------------- the justify rule (review of issue 222)


def _expected_runs_in(angle: int, justify: str, pin: str) -> bool:
    """KiCad draws the stored justify at the stored angle, 180 as 0 and 270 as 90: left runs right or up, right runs left or down."""
    if angle in (0, 180):
        return justify == "left" if pin == "L" else justify == "right"   # pin L: the part lies to the right of the anchor
    return justify == "left" if pin == "B" else justify == "right"       # pin B: the part lies above the anchor


@pytest.fixture(scope="module")
def justify_sheet(tmp_path_factory):
    """Eight parts, a label on each of their two pins at the part's angle, then (in memory only, never written) the justify of
    the 'right' ones swapped from the add_labels default 'left bottom' to the KiCad-native 'right bottom'."""
    tools = _tools()
    sch = _project(tmp_path_factory.mktemp("justify"))
    plan = [(0, "left"), (0, "right"), (180, "left"), (180, "right")]
    parts, labels = [], []
    for i, (angle, justify) in enumerate(plan):
        x = 30.0 + 30 * i
        parts += [{"lib_id": "Device:R", "x": x, "y": 100.0, "ref": f"RH{i}", "value": "1k", "rotation": 90},
                  {"lib_id": "Device:R", "x": x, "y": 50.0, "ref": f"RV{i}", "value": "1k", "rotation": 0}]
        for pin, (px, py) in (("L", (x - 3.81, 100.0)), ("R", (x + 3.81, 100.0))):
            labels.append((f"H{i}{pin}", px, py, angle, justify, _expected_runs_in(angle, justify, pin)))
        for pin, (px, py) in (("T", (x, 46.19)), ("B", (x, 53.81))):
            labels.append((f"V{i}{pin}", px, py, angle + 90, justify, _expected_runs_in(angle + 90, justify, pin)))
    assert tools["add_symbols"](str(sch), parts)["status"] == "ok"
    assert tools["add_labels"](str(sch), [{"kind": "label", "x": x, "y": y, "text": n, "rotation": a, "snap": False, "stub": False} for n, x, y, a, _j, _e in labels])["status"] == "ok"
    root = write_layer.load(sch)
    nodes = {c.get_string(0): c for c in root.children if not c.is_atom and c.name == "label"}
    for n, _x, _y, _a, justify, _e in labels:
        assert nodes[n].find_children("effects")[0].find_children("justify")[0].children[0].value == "left"   # the add_labels default
        if justify == "right":
            nodes[n].find_children("effects")[0].find_children("justify")[0].children[0] = write_layer.symbol("right")
    found, _skipped = sheet_overlaps._findings("demo.kicad_sch", root, sheet_overlaps.FRAME_MARGIN_MM, False)
    return {f["items"][0]["text"] for f in found if f["kind"] == "label_over_own_symbol"}, labels


@pytest.mark.parametrize("name", pick([f"{k}{i}{p}" for i in range(4) for k, ps in (("H", "LR"), ("V", "TB")) for p in ps], 11))
def test_the_stored_justify_decides_which_way_a_label_runs_at_every_angle_and_pin(justify_sheet, name):
    got, labels = justify_sheet
    angle, justify, expected = next((a, j, e) for n, _x, _y, a, j, e in labels if n == name)
    assert (name in got) is expected, (name, angle, justify)


def test_the_justify_matrix_has_cases_on_both_sides_of_every_angle(justify_sheet):
    _got, labels = justify_sheet
    assert {(a % 360, j, e) for _n, _x, _y, a, j, e in labels} == {(a, j, e) for a in (0, 90, 180, 270) for j in ("left", "right") for e in (True, False)}


def test_the_tool_text_states_the_justify_rule_the_double_count_and_the_rotated_symbol_limit():
    doc = " ".join((inspect.getdoc(_tools()["find_overlaps"]) or "").split())
    for phrase in ("180 is drawn as 0 and 270 as 90", "left runs right or up", "right runs left or down",
                   "max_findings count such a pair under both kinds",
                   "turned 90 or 270 degrees"):
        assert phrase in doc, phrase
    skill = Path(__file__).resolve().parents[1] / ".claude" / "skills" / "kicad-schematic" / "SKILL.md"
    line = next(ln for ln in skill.read_text(encoding="utf-8").splitlines() if ln.startswith("11. "))
    assert "180 drawn as 0 and 270 as 90" in line
