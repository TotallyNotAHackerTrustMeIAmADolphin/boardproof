"""The readability check as a tool, its two warnings and the ERC pointer (GitHub issue 923).

The warnings are judged on a sheet model built in memory, their wiring being the point; the tool
and the command line run on checked-in sheets. Nothing here writes a KiCad file.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, write_layer
from boardproof import schematic_readability as sr
from boardproof.toolsets import schematic, verification
from tests.test_schematic_readability import SIMPLE_LED, clean_sheet, prop, symbol

RUNG1 = Path(__file__).parents[1] / "evals" / "rung1" / "project" / "rung1_usbc_attiny1616.kicad_sch"


def _pairs(count: int, *, wired: int = 0, gap: float = 20.0, name: str = "N{}") -> sr._Sheet:
    """``count`` pairs of one-pin parts ``gap`` apart: the first ``wired`` joined by a wire, the rest by a stub and a label."""
    sheet = sr._Sheet(name="s")
    for i in range(count):
        a, b = (10.0, 10.0 * i), (10.0 + gap, 10.0 * i)
        sheet.pins += [(f"R{2 * i}", "1", a, False), (f"R{2 * i + 1}", "1", b, False)]
        sheet.owners += [2 * i, 2 * i + 1]
        if i < wired:
            sheet.wires.append((a, b))
            continue
        for end, stub in ((a, (a[0] + 2.54, a[1])), (b, (b[0] - 2.54, b[1]))):
            sheet.wires.append((end, stub))
            sheet.names.append((name.format(i), stub))
    return sheet


def test_a_sheet_wired_only_with_labels_is_warned() -> None:
    found, figures = sr._label_wiring(_pairs(5))
    assert figures == {"connected_pins": 10, "pins_by_label": 10, "near_pins_by_label": 10}
    assert [v.rule for v in found] == ["label_only_wiring"] and "10 of 10" in found[0].message


@pytest.mark.parametrize("sheet", [
    _pairs(5, wired=5),  # wired
    _pairs(5, gap=60.0),  # labels between far blocks
    _pairs(5, name="GND"),  # supplies
    _pairs(4),  # too few pins to judge
    _pairs(10, wired=3),  # under the share by label
], ids=["wired", "far", "supply", "few", "mostly-wired"])
def test_labels_that_the_goal_allows_are_not_warned(sheet: sr._Sheet) -> None:
    assert sr._label_wiring(sheet)[0] == []


def test_a_large_mostly_empty_page_is_warned_and_a4_is_not() -> None:
    root = clean_sheet()
    assert sr.check_sheet(root, name="a4").warnings == ()
    write_layer.set_string(root.find("paper"), 0, "A1")
    report = sr.check_sheet(root, name="a1")
    assert [v.rule for v in report.warnings] == ["poor_page_use"] and report.passed


def test_the_tool_reports_the_label_only_drawing_and_writes_nothing() -> None:
    before = RUNG1.read_bytes()
    out = sr.check_schematic_readability(str(RUNG1))
    assert out["status"] == "ok" and out["passed"] is False and out["warning_counts"]["label_only_wiring"] == 1
    assert out["sheets"][0]["pins_by_label"] == 10 and RUNG1.read_bytes() == before


@pytest.mark.parametrize("edit", [
    lambda root: root.find("wire").__setattr__("name", "text_box"),
    lambda root: root.find("wire").__setattr__("name", "something_new"),
    lambda root: write_layer.set_string(prop(symbol(root, "R1"), "Value"), 1, "${VALUE}"),
], ids=["text_box", "unknown-item", "text-variable"])
def test_what_is_not_compared_never_passes(edit) -> None:
    root = clean_sheet()
    edit(root)
    report = sr.check_sheet(root, name="s")
    assert report.not_measured and not report.passed


def test_a_sheet_that_cannot_be_read_is_incomplete_not_clean(monkeypatch, tmp_path: Path) -> None:
    def broken(*args, **kwargs):
        raise sr.ReadabilityError("no (at x y)")

    monkeypatch.setattr(sr, "check_sheet", broken)
    out = sr.check_schematic_readability(str(RUNG1))
    assert out["status"] == "incomplete" and out["passed"] is False and "no (at x y)" in out["not_measured"][0]["reason"]
    assert sr.check_schematic_readability(str(tmp_path / "gone.kicad_sch"))["ok"] is False


def test_the_command_line_exits_non_zero_for_a_named_file_that_fails(capsys, tmp_path: Path) -> None:
    assert sr.main([str(SIMPLE_LED)]) == 1  # its diagonal wire
    assert sr.main([str(tmp_path)]) == 1  # a directory with no project: nothing was graded
    assert "FAIL" in capsys.readouterr().out


def test_erc_and_connectivity_carry_the_readability_result(monkeypatch) -> None:
    raw = {"sheets": [{"path": "/", "violations": []}]}
    monkeypatch.setattr(kicad_cli, "run_erc", lambda path: raw)
    server = MCPServer("t")
    verification.build(server)
    schematic.build(server)
    for name in ("sch_run_erc", "check_connectivity"):
        out = server._tool_manager.get_tool(name).fn(str(RUNG1))
        note = out["readability"]
        assert note["verdict"] == "findings" and note["counts"]["label_only_wiring"] == 1, name
        assert note["worst"][0]["rule"] == "label_only_wiring" and len(note["worst"]) == 5, name
    assert out["status"] != "findings"  # the readability result is beside the tool's own status


def test_a_readability_check_that_stops_is_incomplete(tmp_path: Path) -> None:
    assert sr.readability_note(tmp_path / "gone.kicad_sch")["verdict"] == "incomplete"
