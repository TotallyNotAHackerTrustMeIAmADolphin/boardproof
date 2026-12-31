"""Audit 860: the Gerber package holds only what this export wrote, and the fab's limits are those of the board's class."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest
from kicad_tools.export.gerber import GerberExporter
from kicad_tools.sexp import SExp
from mcp.server.mcpserver import MCPServer

from boardproof import pre_order_check as poc
from boardproof import write_layer
from boardproof.toolsets import manufacturing as mf
from boardproof.toolsets import verification
from tests.test_fab_export import _project

FOREIGN = {"old-board-PTH.drl": "M48\n", "old-board-In1_Cu.g2": "%FSLAX46Y46*%\n", "notes.txt": "keep me\n"}


def test_files_already_in_the_gerber_folder_are_neither_zipped_nor_deleted(tmp_path):
    pcb = _project(tmp_path)
    folder = tmp_path / "out" / "gerbers"
    folder.mkdir(parents=True)
    (folder / "old-board-PTH.drl").write_text(FOREIGN["old-board-PTH.drl"])
    (folder / "old-board-In1_Cu.g2").write_text(FOREIGN["old-board-In1_Cu.g2"])
    (folder / "notes.txt").write_text(FOREIGN["notes.txt"])
    result = mf.export_manufacturing_package(pcb, tmp_path / "out")
    assert result["status"] == "ok", result
    assert not set(FOREIGN) & set(zipfile.ZipFile(result["gerbers"]).namelist())
    assert {name: (folder / name).read_text() for name in FOREIGN} == FOREIGN
    assert sorted(p.name for p in folder.iterdir()) == sorted([*FOREIGN, "gerbers.zip"])
    [warning] = [w for w in result["warnings"] if "not part of this package" in w]
    assert all(name in warning for name in FOREIGN)


def test_a_failed_gerber_export_leaves_no_earlier_package_behind(tmp_path, monkeypatch):
    pcb = _project(tmp_path)
    first = mf.export_manufacturing_package(pcb, tmp_path / "out")
    assert Path(first["gerbers"]).is_file()

    def broken(*args, **kwargs):
        raise RuntimeError("no drill file")

    monkeypatch.setattr(GerberExporter, "export", broken)
    result = mf.export_manufacturing_package(pcb, tmp_path / "out")
    assert result["status"] == "partial" and result["gerbers"] is None
    assert not Path(first["gerbers"]).exists()
    assert list((tmp_path / "out" / "gerbers").iterdir()) == []


def _copper(pcb: Path, outer_mm: float) -> None:
    """A stackup that states ``outer_mm`` copper on F.Cu and B.Cu (written through kicad_tools' token API)."""
    root = write_layer.load(pcb)
    stack = SExp.list("stackup")
    for name in ("F.Cu", "B.Cu"):
        stack.append(SExp.list("layer", name, SExp.list("type", "copper"), SExp.list("thickness", outer_mm)))
    setup = root.find("setup")
    for old in setup.find_all("stackup"):
        setup.remove(old)
    setup.append(stack)
    write_layer.save(root, pcb)


async def _check(pcb: Path, **kwargs) -> dict:
    mcp = MCPServer("t")
    verification.build(mcp)
    result = await mcp.call_tool("pcb_check_manufacturability", {"pcb_paths": [str(pcb)], "manufacturer": "jlcpcb", **kwargs})
    [board] = json.loads(result.content[0].text)["boards"]
    return board


def test_heavier_copper_in_the_stackup_is_not_judged_with_one_ounce_figures(tmp_path):
    pcb = _project(tmp_path)
    _copper(pcb, 0.035)
    assert poc._fab_choice(write_layer.load(pcb), None, None, None) == (2, 1.0, None)
    _copper(pcb, 0.07)
    root = write_layer.load(pcb)
    with pytest.raises(ValueError, match="copper_weight_oz"):
        poc._fab_choice(root, None, None, None)
    assert poc._fab_choice(root, None, 2.0, None) == (2, 2.0, None)
    assert poc._fab_choice(root, None, None, "2layer_2oz") == (None, None, "2layer_2oz")
    item = poc._guarded(lambda: poc._silkscreen(pcb, "jlcpcb", lambda: poc._fab_choice(root, None, None, None), False))
    assert item["state"] == "incomplete" and "copper_weight_oz" in item["reasons"][0].owner


@pytest.mark.asyncio
async def test_the_manufacturability_tool_asks_for_the_weight_of_heavier_copper(tmp_path):
    pcb = _project(tmp_path)
    _copper(pcb, 0.07)
    board = await _check(pcb)
    assert board["status"] == "incomplete" and "copper_weight_oz" in board["reason"]
    assert (await _check(pcb, copper_weight_oz=2.0))["fab_config_id"] == "2layer_2oz"


@pytest.mark.asyncio
async def test_a_layer_count_above_the_boards_is_not_judged_with_its_looser_limits(tmp_path):
    pcb = _project(tmp_path)
    board = await _check(pcb, layer_count=4)
    assert board["status"] == "incomplete" and "2 copper layers" in board["reason"]
    assert (await _check(pcb, layer_count=2))["fab_config_id"] == "2layer_1oz"
    assert (await _check(pcb, layer_count=1))["fab_config_id"] == "1layer_1oz"


def test_the_fab_figures_that_nothing_compares_are_named_as_not_checked():
    said = " ".join(map(str, poc.NOT_CHECKED))
    for what in ("board size", "non-plated holes", "largest plated drill", "via hole-to-hole", "solder mask bridge", "blind and micro vias"):
        assert what in said, what
