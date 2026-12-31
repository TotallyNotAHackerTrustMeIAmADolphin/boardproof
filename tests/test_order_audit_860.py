"""Audit 860: the Gerber package holds only what this export wrote, and the fab's limits are those of the board's class."""

from __future__ import annotations

import itertools
import json
import re
import zipfile
from pathlib import Path

import pytest
from kicad_tools.export.gerber import GerberExporter
from kicad_tools.sexp import SExp
from mcp.server.mcpserver import MCPServer

from boardproof import export_checks
from boardproof import pre_order_check as poc
from boardproof import write_layer
from boardproof.manufacturing_profiles import CANONICAL_FROM_FAB_FIELD, list_profiles
from boardproof.manufacturing_profiles.compare import CopperWeight, stated_copper
from boardproof.toolsets import manufacturing as mf
from boardproof.toolsets import verification
from tests.test_fab_export import _project
from tests import test_pre_order_check as checked

stubbed = checked.stubbed  # the fixture of the pre-order check's tests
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


def _copper(pcb: Path, front_mm: float, back_mm: float | None = None) -> None:
    """A stackup that states the copper of F.Cu and B.Cu (written through kicad_tools' token API)."""
    root = write_layer.load(pcb)
    stack = SExp.list("stackup")
    for name, thick in (("F.Cu", front_mm), ("B.Cu", front_mm if back_mm is None else back_mm)):
        stack.append(SExp.list("layer", name, SExp.list("type", "copper"), SExp.list("thickness", thick)))
    setup = root.find("setup")
    for old in setup.find_all("stackup"):
        setup.remove(old)
    setup.append(stack)
    write_layer.save(root, pcb)


async def _answer(pcb: Path, **kwargs) -> dict:
    mcp = MCPServer("t")
    verification.build(mcp)
    result = await mcp.call_tool("pcb_check_manufacturability", {"pcb_paths": [str(pcb)], "manufacturer": "jlcpcb", **kwargs})
    return json.loads(result.content[0].text)


async def _check(pcb: Path, **kwargs) -> dict:
    [board] = (await _answer(pcb, **kwargs))["boards"]
    return board


def test_the_pre_order_check_takes_the_copper_weight_the_board_states(tmp_path):
    pcb = _project(tmp_path)
    root = write_layer.load(pcb)  # no stackup
    assert poc._fab_choice(root, None, None, None) == (2, 1.0, None)
    assert "assumed" in poc._copper_said(lambda: root, "jlcpcb", None, None, None)
    _copper(pcb, 0.07)
    root = write_layer.load(pcb)
    assert poc._fab_choice(root, None, None, None) == (2, 2.0, None)
    assert poc._fab_choice(root, None, 2.0, None) == (2, 2.0, None)
    assert poc._fab_choice(root, None, None, "2layer_2oz") == (None, None, "2layer_2oz")
    assert poc._copper_said(lambda: root, "jlcpcb", None, None, None) == "2 oz, from the board's stackup"


def _choice(pcb: Path, given: float | None = None, config_id: str | None = None, manufacturer: str = "jlcpcb") -> tuple:
    return poc._fab_choice(write_layer.load(pcb), None, given, config_id, manufacturer=manufacturer)


def _said(pcb: Path, manufacturer: str = "jlcpcb") -> str:
    return poc._copper_said(lambda: write_layer.load(pcb), manufacturer, None, None, None)


@pytest.mark.parametrize(
    ("front", "back", "used", "named"),
    [
        (0.018, None, 1.0, "states 0.5 oz, and the JLCPCB profile has no figures for it: JLCPCB delivers 1 oz in this profile"),
        (0.012, None, 1.0, "0.012 mm, below the lightest known weight, taken as 0.5 oz"),
        (0.035, 0.07, 2.0, "F.Cu: 1 oz; B.Cu: 2 oz"),
        (0.055, None, 2.0, "0.055 mm, between the known weights, taken as 2 oz"),
        (0.026, None, 1.0, "0.026 mm, between the known weights, taken as 1 oz"),
    ],
)
def test_the_heaviest_stated_copper_or_the_next_with_figures_is_judged_and_named(tmp_path, front, back, used, named):
    pcb = _project(tmp_path)
    _copper(pcb, front, back)
    assert _choice(pcb) == (2, used, None)
    said = _said(pcb)
    assert named in said and f"{used:g} oz" in said, said


@pytest.mark.parametrize(
    ("front", "given", "config_id", "said"),
    [
        (0.07, 1.0, None, "copper_weight_oz is 1, below"),
        (0.07, None, "2layer_1oz", "heavier than the 1 oz"),
        (0.105, None, None, "more than any figures"),
        (0.2, None, None, "more than any figures"),
        (-0.035, None, None, "cannot be read"),
        (0.0, None, None, "cannot be read"),
    ],
)
def test_a_copper_weight_that_would_pass_too_much_is_refused_by_name(tmp_path, front, given, config_id, said):
    pcb = _project(tmp_path)
    _copper(pcb, front)
    root = write_layer.load(pcb)
    item = poc._guarded(lambda: poc._silkscreen(
        pcb, "jlcpcb", lambda: poc._fab_choice(root, None, given, config_id), False))
    assert item["state"] == "incomplete" and said in item["reasons"][0].owner, item["reasons"]


def test_a_weight_at_or_above_the_stated_one_is_accepted(tmp_path):
    pcb = _project(tmp_path)
    _copper(pcb, 0.035)
    assert _choice(pcb, given=2.0) == (2, 2.0, None)
    assert _choice(pcb, config_id="2layer_2oz") == (None, None, "2layer_2oz")
    _copper(pcb, 0.018)
    assert _choice(pcb, given=1.0) == (2, 1.0, None)
    said = poc._copper_said(lambda: write_layer.load(pcb), "jlcpcb", 2, None, "2layer_2oz")
    assert said == "2 oz, from config_id; the board's stackup states 0.5 oz"


def test_no_figure_of_any_profile_gets_looser_from_a_weight_to_the_next_heavier():
    compared = {*CANONICAL_FROM_FAB_FIELD.values(), "min_npth_drill_mm", "min_via_hole_to_hole_mm"}
    groups: dict[tuple, list] = {}
    for profile in list_profiles():
        for config_id, rules in profile.configs.items():
            groups.setdefault((profile.id, re.sub(r"_(18um|35um|70um|[0-9.]+oz)", "", config_id)), []).append(rules)
    pairs = 0
    for key, rules in groups.items():
        for light, heavy in itertools.pairwise(sorted(rules, key=lambda r: r.copper_weight_oz)):
            pairs += 1
            for name, value in light.values_mm.items():
                other = heavy.values_mm[name]
                if value is None:
                    continue
                if other is None:
                    assert name not in compared, (key, name, "no figure at the heavier weight")
                else:
                    assert (other <= value) if name.startswith("max_") else (other >= value), (key, name, value, other)
    assert pairs > 40


def test_a_copper_thickness_that_cannot_be_read_is_no_weight(tmp_path):
    pcb = _project(tmp_path)
    _copper(pcb, 0.035)
    root = write_layer.load(pcb)
    back = root.find("setup").find("stackup").children[1]
    back.find("thickness").set_value(0, "thick")  # in memory only: KiCad does not load such a file
    with pytest.raises(CopperWeight, match=r"B\.Cu cannot be read"):
        stated_copper(root)


@pytest.mark.asyncio
async def test_the_manufacturability_tool_takes_the_boards_copper_weight_and_layer_count(tmp_path):
    pcb = _project(tmp_path)
    _copper(pcb, 0.07)
    board = await _check(pcb)
    assert (board["fab_config_id"], board["copper_weight_basis"]) == ("2layer_2oz", "2 oz, from the board's stackup")
    refused = await _check(pcb, copper_weight_oz=1.0)
    assert refused["status"] == "incomplete" and "below what the board's stackup states (2 oz)" in refused["reason"]


@pytest.mark.asyncio
async def test_a_left_out_layer_count_is_the_boards_own(tmp_path):
    pcb = _project(tmp_path)
    root = write_layer.load(pcb)
    table = root.find("layers")
    for number, name in ((4, "In1.Cu"), (6, "In2.Cu")):
        table.children.insert(number // 2 - 1, SExp.list(str(number), name, "signal"))
    write_layer.save(root, pcb)
    board = await _check(pcb)
    assert (board["layer_count"], board["fab_config_id"]) == (4, "4layer_1oz")
    whole = await _answer(pcb)
    assert (whole["layer_count"], whole["copper_weight_oz"]) == (4, 1.0)


def test_the_pre_order_answer_says_which_copper_weight_it_took(tmp_path, stubbed):
    pcb = checked._project(tmp_path)
    assert "1 oz is assumed" in checked._run(pcb, tmp_path / "o")["copper_weight"]


@pytest.mark.asyncio
async def test_a_layer_count_above_the_boards_is_not_judged_with_its_looser_limits(tmp_path):
    pcb = _project(tmp_path)
    board = await _check(pcb, layer_count=4)
    assert board["status"] == "incomplete" and "2 copper layers" in board["reason"]
    assert (await _check(pcb, layer_count=2))["fab_config_id"] == "2layer_1oz"
    assert (await _check(pcb, layer_count=1))["fab_config_id"] == "1layer_1oz"


def test_the_fab_figures_that_are_measured_now_are_no_longer_named_as_not_checked():  # issue 864 built the checks
    said = " ".join(map(str, poc.NOT_CHECKED))
    for what in ("board size", "non-plated holes", "largest plated drill", "via hole-to-hole", "solder mask bridge", "blind and micro vias"):
        assert what not in said, what


def test_a_rule_set_that_names_base_copper_judges_a_1_oz_stackup(tmp_path):
    pcb = _project(tmp_path)
    config = "2layer_18um_pattern6_drillC"
    for thick in (0.018, 0.035):
        _copper(pcb, thick)
        assert poc._fab_choice(write_layer.load(pcb), None, None, config, manufacturer="eurocircuits") == (None, None, config)
    _copper(pcb, 0.07)
    with pytest.raises(CopperWeight, match="states 2 oz"):
        poc._fab_choice(write_layer.load(pcb), None, None, config, manufacturer="eurocircuits")


def test_a_side_without_a_thickness_counts_as_1_oz(tmp_path):
    pcb = _project(tmp_path)
    for front, used in ((0.018, 1.0), (0.07, 2.0)):
        _copper(pcb, front)
        root = write_layer.load(pcb)
        back = root.find("setup").find("stackup").children[1]
        back.remove(back.find("thickness"))
        oz, said = stated_copper(root)
        assert oz == used and "B.Cu: no thickness, taken as 1 oz" in said, (oz, said)


def test_the_pre_order_check_judges_with_the_callers_manufacturer(tmp_path, stubbed):
    pcb = checked._project(tmp_path)
    _copper(pcb, 0.035)
    result = checked._run(pcb, tmp_path / "o", manufacturer="eurocircuits", config_id="2layer_35um_pattern6_drillC")
    assert result["copper_weight"] == "1 oz, from config_id"
    assert "the check raised" not in str(result["items"]["silkscreen_minimums"]["reasons"])


@pytest.mark.asyncio
async def test_the_manufacturability_echo_is_what_the_board_was_judged_with(tmp_path):
    pcb = _project(tmp_path)
    _copper(pcb, 0.07)
    whole = await _answer(pcb)
    assert (whole["layer_count"], whole["copper_weight_oz"]) == (2, 2.0)
    _copper(pcb, 0.105)
    refused = await _answer(pcb)
    assert (refused["layer_count"], refused["copper_weight_oz"]) == (None, None)


def test_the_export_answer_says_which_copper_weight_its_checks_took(tmp_path, monkeypatch):
    pcb = _project(tmp_path)
    _copper(pcb, 0.07)
    monkeypatch.setattr(export_checks, "run", lambda *a, **k: export_checks.Checked())
    result = mf._export_manufacturing_package(pcb, tmp_path / "out")
    assert result["copper_weight"] == "2 oz, from the board's stackup"


@pytest.mark.asyncio
async def test_a_config_id_of_more_layers_than_the_board_has_is_refused(tmp_path):
    pcb = _project(tmp_path)
    board = await _check(pcb, config_id="4layer_1oz", layer_count=4)
    assert board["status"] == "incomplete" and "2 copper layers" in board["reason"]
    assert (await _check(pcb, config_id="2layer_2oz", copper_weight_oz=2.0, layer_count=2))["fab_config_id"] == "2layer_2oz"
