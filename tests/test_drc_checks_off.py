"""Issue 784: a tool that compares a DRC before and after names the checks of its kind that the project switched off."""

from __future__ import annotations

import importlib
import json
import re
import shutil
from pathlib import Path

import pytest

from boardproof import board_outline, checkpoint, drc_compare, guided_route, placement_drc_gate, project_rename, track_edit, track_widening
from boardproof import fab_rules, write_layer
from boardproof.manufacturing_profiles.compare import compare_to_profile
from tests import test_board_outline as _outline
from tests.test_track_merge import CLEAN, NET, _board, _seg
from tests import test_track_width_edit as _width
from tests import test_track_edit as _edit
from tests import test_track_widening as _widening
from tests.test_zone_outline_edit import A, TAB, _two

board, demo, narrow, short = _outline.board, _widening.demo, _width.board, _edit.board  # fixtures


def _project(tmp_path: Path, severities: dict, *, rules: str = "", clearance: float | None = None) -> Path:
    pcb = tmp_path / "p.kicad_pcb"
    shutil.copy(Path(__file__).parent / "fixtures" / "simple_led.kicad_pcb", pcb)
    data: dict = {"board": {"design_settings": {"rule_severities": severities}}}
    if clearance is not None:
        data["net_settings"] = {"classes": [{"name": "Default", "clearance": clearance}]}
    write_layer.save_project(data, pcb.with_suffix(".kicad_pro"))
    if rules:
        (tmp_path / "p.kicad_dru").write_text(rules, encoding="utf-8")
    return pcb


def _off(pcb: Path, severities: dict) -> Path:
    pro = pcb.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    data["board"]["design_settings"].setdefault("rule_severities", {}).update(severities)
    write_layer.save_project(data, pro)
    return pcb


_SEVERITIES = {"clearance": "ignore", "track_width": "warning", "silk_overlap": "ignore", "via_dangling": "ignore",
               "unconnected_items": "ignore", "missing_courtyard": "ignore"}


@pytest.mark.parametrize(("judges", "named"), [
    ({}, ["clearance", "track_width (warning)"]),
    ({"links": True, "judged": ("via_dangling",)}, ["clearance", "track_width (warning)", "unconnected_items", "via_dangling"]),
    ({"judged": ("track_width",)}, ["clearance"]),
    ({"warnings": True}, ["clearance", "silk_overlap", "via_dangling"]),
    ({"warnings": True, "unaffected": ("silk_overlap",)}, ["clearance", "via_dangling"]),
    ({"kinds": ("via_dangling",)}, ["via_dangling"]),
    ({"kinds": ("track_dangling",)}, []),
])
def test_only_the_kinds_a_tool_judges_are_named(tmp_path: Path, judges: dict, named: list[str]) -> None:
    # missing_courtyard is off by KiCad's default, so the project switched nothing off there
    assert drc_compare.checks_off(_project(tmp_path, _SEVERITIES), **judges) == named


def test_a_rule_a_tiny_clearance_and_unreadable_settings_are_named(tmp_path: Path) -> None:
    rule = '(version 1)\n(rule "r" (severity ignore) (constraint edge_clearance (min 0.5mm)))'
    pcb = _project(tmp_path, {}, rules=rule, clearance=0)
    by_rule = 'edge_clearance (ignore, rule "r" of the .kicad_dru)'
    [first, shorts] = drc_compare.checks_off(pcb)
    assert first == by_rule and shorts.startswith("shorts: a clearance below 0.01 mm is set by net class Default")
    assert drc_compare.checks_off(pcb, shorts=False) == [by_rule]
    assert drc_compare.checks_off(pcb, ("copper_edge_clearance",), rules=("edge_clearance",)) == [by_rule]
    assert drc_compare.checks_off(pcb, ("track_dangling",), rules=()) == []
    write_layer.save_project({"board": 1}, pcb.with_suffix(".kicad_pro"))
    assert any(entry.startswith("not known: ") for entry in drc_compare.checks_off(pcb, ("track_dangling",)))


_EL, _ALL = {"links": True}, {"warnings": True, "links": True}
_VIA = {"links": True, "judged": ("via_dangling",)}
_DECORATED = {
    "zone_outline_edit": {"propose_zone_outline_edits": _EL, "confirm_zone_outline_edits": _EL},
    "zone_add_merge": {"propose_add_or_merge_zones": _EL},
    "schematic_import": {"propose_schematic_import": _EL, "confirm_schematic_import": _EL},
    "track_end_snaps": {"propose_track_end_snaps": _EL, "confirm_track_end_snaps": _EL},
    "testpoint_placement": {"propose_testpoint_placement": _EL, "confirm_testpoint_placement": _EL},
    "stitching_vias": {"propose_stitching_vias": _EL, "confirm_stitching_vias": _EL},
    "via_reduction": dict.fromkeys(("propose_via_reduction", "confirm_via_reduction"), {"links": True, "shorts": False}),
    "pour_step": dict.fromkeys(("propose_pour_step", "confirm_pour_step"), {**_ALL, "shorts": False}),
    "track_widening": {"propose_track_widening": {}, "confirm_track_widening": {}},
    "courtyard_rewrite": dict.fromkeys(("propose_courtyard_rewrite", "confirm_courtyard_rewrite",
                                        "propose_board_courtyard_rewrite", "confirm_board_courtyard_rewrite"), {}),
    "pad_stitching_vias": {"propose_pad_stitching_vias": _VIA, "confirm_pad_stitching_vias": _VIA},
    "via_grid": {"propose_via_grid": _VIA},
    "via_fill_move": {"propose_via_fill_moves": _VIA, "confirm_via_fill_moves": _VIA},
    "track_width_edit": {"propose_track_width_edits": {"judged": (
        "clearance", "copper_edge_clearance", "hole_clearance", "shorting_items", "track_width", "tracks_crossing")}},
    "reference_text_placement": dict.fromkeys(("propose_reference_text_placement", "confirm_reference_text_placement"),
                                              {"judged": ("silk_overlap", "silk_over_copper", "silk_edge_clearance")}),
    "board_title_block": {"propose_board_title_block": _ALL, "confirm_board_title_block": _ALL},
    "connector_pin_labels": {"propose_connector_pin_labels": _ALL, "confirm_connector_pin_labels": _ALL},
    "passive_placement": {"propose_passive_placement": _ALL, "confirm_passive_placement": _ALL},
    "board_texts": dict.fromkeys(("propose_board_texts", "confirm_board_texts"), {"warnings": True}),
    "jog_straightening": dict.fromkeys(("propose_jog_straightening", "confirm_jog_straightening"), "jog"),
    "track_merge": dict.fromkeys(("propose_track_cleanup", "confirm_track_cleanup"), {"kinds": ("track_dangling",), "rules": ()}),
    "isolation": dict.fromkeys(("propose_keepouts_and_slots", "confirm_keepouts_and_slots"), {
        "kinds": ("invalid_outline", "malformed_outline", "copper_edge_clearance", "items_not_allowed"),
        "rules": ("edge_clearance", "disallow")}),
    "project_rename": {"propose_rename_project": _ALL, "confirm_rename_project": _ALL},
}


@pytest.mark.parametrize("module", sorted(_DECORATED))
def test_each_proposal_and_confirm_declares_what_it_judges(module: str) -> None:
    loaded = importlib.import_module(f"boardproof.{module}")
    for function, judges in _DECORATED[module].items():
        if judges == "jog":
            judges = {**_ALL, "unaffected": loaded.UNAFFECTED_CHECKS}
        declared = getattr(loaded, function).judges
        assert {k: sorted(v) if isinstance(v, (tuple, frozenset)) else v for k, v in declared.items()} == {
            k: sorted(v) if isinstance(v, (tuple, frozenset)) else v for k, v in judges.items()}, function


# Modules that compare two DRC runs and declare nothing, each for its reason.
_NOTHING_TO_NAME = {
    "drc_compare",  # the comparison itself
    "dangling_copper",  # refuses an ignored dangling check and an ignored unconnected_items
    "guided_route",  # sets an ignored check to warning on its scratch copy; a rule that ignores refuses
    "part_move",  # guided_route's runs (ignored checks become warnings); a copper check counts at any severity, a rule that ignores refuses
    "placement_drc_gate",  # passive_placement declares for it
    "silk_text_proof",  # reference_text_placement declares for it
}


def test_a_module_that_compares_two_drc_runs_declares_its_checks() -> None:
    source = Path(drc_compare.__file__).parent
    comparing = {p.stem for p in source.glob("*.py")
                 if re.search(r"\b(judged_run|new_findings|compare_graded)\(", p.read_text(encoding="utf-8"))}
    assert comparing - _NOTHING_TO_NAME - {"known_warnings"} <= set(_DECORATED), "add names_checks_off"


def test_track_widening_and_its_confirm_name_the_check_that_is_off(demo: Path, tmp_path: Path) -> None:
    pcb = _board(demo, _seg(1, (10, 50), (15, 50), width=0.25, net=NET))
    answers = []
    for off in ({}, {"clearance": "ignore"}):
        _off(pcb, off)
        proposal = track_widening.propose_track_widening(pcb, [NET], 0.5, output_dir=tmp_path / f"out{len(off)}", drc=lambda *_a, **_k: CLEAN)
        done = track_widening.confirm_track_widening(pcb, proposal["revision_token"], drc=lambda *_a, **_k: CLEAN)
        assert done["status"] == "widened", done
        answers.append([proposal.get("checks_off"), done.get("checks_off")])
    # the demo's own project lowers these two errors, which an errors-only comparison then does not see
    own = ["npth_inside_courtyard (warning)", "pth_inside_courtyard (warning)"]
    assert answers == [[own, own], [["clearance", *own], ["clearance", *own]]]


def test_a_zone_edit_names_the_check_that_is_off(tmp_path: Path) -> None:
    pcb = _off(_two(tmp_path), {"clearance": "ignore"})
    proposal = importlib.import_module("boardproof.zone_outline_edit").propose_zone_outline_edits(
        pcb, [{"uuid": A, "add_rect": TAB}], output_dir=tmp_path / "out")
    assert (proposal["status"], proposal["checks_off"]) == ("proposed", ["clearance"]), proposal


def test_the_outline_is_refused_with_invalid_outline_off(board: Path, tmp_path: Path) -> None:
    outline = {"x": 100, "y": 100, "width": 60, "height": 50}
    proposal = board_outline.propose_board_outline(board, outline, output_dir=tmp_path / "out")
    assert proposal["status"] == "proposed", proposal
    _off(board, {"invalid_outline": "ignore"})
    for answer, status in ((board_outline.propose_board_outline(board, outline, output_dir=tmp_path / "out2"), "refused"),
                           (board_outline.confirm_board_outline(board, proposal["revision_token"]), "error")):
        assert answer["status"] == status and "invalid_outline" in answer["reason"], answer
    assert not (tmp_path / "out").exists()


def test_the_rename_reads_the_board_of_a_folder_and_of_a_project_file(tmp_path: Path) -> None:
    pcb = _project(tmp_path, {"clearance": "ignore"})
    for given in (tmp_path, pcb.with_suffix(".kicad_pro")):
        assert drc_compare.checks_off(project_rename._board_of(str(given))) == ["clearance"]


def test_guided_route_takes_no_report_without_its_ignored_checks() -> None:
    assert guided_route._ignored({"ignored_checks": []}) == []
    with pytest.raises(checkpoint.Failed, match="does not say which checks"):
        guided_route._ignored({})


def test_a_clearance_of_zero_refuses_a_placement_without_claiming_an_extra_run(tmp_path: Path) -> None:
    [problem] = placement_drc_gate._settings_problems(_project(tmp_path, {}, clearance=0))
    assert problem == "a clearance below 0.01 mm is set by net class Default: KiCad may report no short there"


def test_the_fab_comparisons_name_an_ignored_or_lowered_check_of_a_compared_value(tmp_path: Path) -> None:
    pcb = _project(tmp_path, {}, rules="(version 1)")
    shutil.copy(Path(__file__).parent / "fixtures" / "simple_led.kicad_pro", pcb.with_suffix(".kicad_pro"))  # with net classes
    _off(pcb, dict.fromkeys(("track_width", "clearance", "silk_overlap"), "error"))
    for answer in (fab_rules.check_fab_rules(pcb, "jlcpcb"), compare_to_profile(pcb, "jlcpcb")):
        assert "checks_off" not in answer, answer
    _off(pcb, {"track_width": "warning", "clearance": "ignore", "silk_overlap": "ignore"})
    expected = ["clearance", "track_width (warning)"]
    assert fab_rules.check_fab_rules(pcb, "jlcpcb")["checks_off"] == expected  # its rules hold no silk value
    assert compare_to_profile(pcb, "jlcpcb")["checks_off"] == expected
    assert drc_compare.fab_checks_off(pcb, ["a_new_value_mm"]) == ["not known: which DRC check judges a_new_value"]


def test_the_confirm_of_a_width_edit_says_the_same_as_its_proposal(narrow: Path) -> None:
    _off(narrow, {"solder_mask_bridge": "ignore"})
    proposal = _width._propose(narrow, _width._by_uuid(0.5, 1))
    done = track_edit.confirm_track_edit(narrow, proposal["revision_token"])
    assert (done["status"], done["checks_off"]) == ("edited", proposal["checks_off"]) == ("edited", ["solder_mask_bridge"]), done


@pytest.mark.parametrize("rules", ["(version 1)\n(rule x (constraint clearance (min ${MIN})))", "(version 1)\n(rule x"])
def test_a_rules_file_that_cannot_be_read_does_not_refuse_the_outline(board: Path, tmp_path: Path, rules: str) -> None:
    write_layer.save_bytes(rules.encode(), board.with_suffix(".kicad_dru"), verify=lambda _p: None)
    proposal = board_outline.propose_board_outline(board, {"x": 100, "y": 100, "width": 60, "height": 50}, output_dir=tmp_path / "out")
    assert proposal["status"] == "proposed", proposal


def test_an_unreadable_project_refuses_the_outline_with_that_reason(board: Path, tmp_path: Path) -> None:
    write_layer.save_project({"board": 1}, board.with_suffix(".kicad_pro"))
    proposal = board_outline.propose_board_outline(board, {"x": 100, "y": 100, "width": 60, "height": 50}, output_dir=tmp_path / "out")
    assert proposal["status"] == "refused" and "could not be read" in proposal["reason"], proposal


def test_the_checks_are_read_before_the_call_which_may_rename_the_files(tmp_path: Path) -> None:
    pcb = _project(tmp_path, {"clearance": "ignore"})

    @drc_compare.names_checks_off()
    def confirm(path: Path) -> dict:
        path.rename(path.with_name("renamed.kicad_pcb"))
        return {"status": "ok"}

    assert confirm(pcb) == {"status": "ok", "checks_off": ["clearance"]}


@pytest.mark.parametrize(("constraint", "severity", "judges", "named"), [
    ("silk_clearance", "ignore", {}, False),
    ("silk_clearance", "ignore", {"warnings": True}, True),
    ("hole_to_hole", "ignore", {}, False),
    ("clearance", "warning", {}, True),
    ("clearance", "warning", {"judged": ("clearance",)}, False),
    ("clearance", "ignore", {"judged": ("clearance",)}, True),
    ("track_width", "ignore", {"unaffected": ("track_width",), "warnings": True}, False),
    ("a_later_constraint", "ignore", {}, True),
])
def test_a_rule_is_named_only_for_a_kind_the_tool_judges(tmp_path: Path, constraint: str, severity: str, judges: dict, named: bool) -> None:
    pcb = _project(tmp_path, {}, rules=f'(version 1)\n(rule "r" (severity {severity}) (constraint {constraint} (min 0.5mm)))')
    assert bool([e for e in drc_compare.checks_off(pcb, shorts=False, **judges) if constraint in e]) is named


@pytest.mark.parametrize("raised_by", ["project", "rule"])
def test_a_rule_is_named_where_the_project_or_a_rule_makes_its_check_an_error(tmp_path: Path, raised_by: str) -> None:
    raising = '(rule "up" (severity error) (constraint hole_to_hole (min 0.5mm)))\n' if raised_by == "rule" else ""
    pcb = _project(tmp_path, {"hole_to_hole": "error"} if raised_by == "project" else {},
                   rules=f'(version 1)\n{raising}(rule "r" (severity ignore) (constraint hole_to_hole (min 0.5mm)))')
    assert drc_compare.checks_off(pcb) == ['hole_to_hole (ignore, rule "r" of the .kicad_dru)']


def test_the_confirm_of_another_track_edit_names_nothing(short: Path) -> None:
    _off(short, {"solder_mask_bridge": "ignore"})
    proposal = track_edit.propose_track_window_clear(short, [{**_edit.WINDOW, "expected": 2}])
    done = track_edit.confirm_track_edit(short, proposal["revision_token"])
    assert done["status"] == "edited" and "checks_off" not in done, done


def test_the_outline_confirm_of_no_board_is_refused_not_raised(tmp_path: Path) -> None:
    assert board_outline.confirm_board_outline("", "no-token")["status"] == "error"
