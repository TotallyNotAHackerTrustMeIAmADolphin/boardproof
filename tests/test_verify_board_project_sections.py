"""The rule baseline pins tuning_profiles and the version of the design settings in the .kicad_pro (issue 588).

Both change a DRC result while every key pinned before stays equal: a profile that a netclass names adds rules of its
own, and below version 2 KiCad applies the solder mask values left in the pinned ``rules``. The .kicad_pro edits go
through json on a tmp_path copy of a fixture.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from boardproof import kicad_cli, rule_loosening
from boardproof.dru_diff import compare_custom_rules
from boardproof.verify_board import pin_baseline_file, rules_digest, verify_board
from tests._fixture_copy import copy_fixture
from tests.test_verify_board import _FakeDrc, _report, _write_board_dir
from tests.test_verify_board_rules_text import _grade

PROFILES = "tuning_profiles"
VERSION = "design_settings_version"
ABSENT = object()
real_kicad = pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="kicad-cli not installed")


def _profiles(*widths: int, version: int = 0) -> dict:
    layer = {"signal_layer": "F.Cu", "top_reference_layer": "F.Cu", "bottom_reference_layer": "B.Cu", "diff_pair_gap": 0, "delay": 0}
    return {"meta": {"version": version}, "tuning_profiles_impedance_geometric": [
        {"profile_name": "P", "type": 0, "target_impedance": 50.0, "enable_time_domain_tuning": False, "via_prop_delay": 0,
         "via_overrides": [], "layer_entries": [{**layer, "width": width}]} for width in widths]}


def _edit(board: Path, *, profiles: object = None, named: object = None, meta: object = None, rules: dict | None = None,
          severity: str | None = None) -> None:
    """Each argument that is not None is set; ABSENT removes the key."""
    path = board.with_suffix(".kicad_pro")
    data = json.loads(path.read_text(encoding="utf-8"))
    design = data["board"]["design_settings"]
    for holder, key, value in ((data, PROFILES, profiles), (design, "meta", meta),
                               (data["net_settings"]["classes"][0], "tuning_profile", named)):
        if value is ABSENT:
            holder.pop(key, None)
        elif value is not None:
            holder[key] = value
    if named is not None:
        data["net_settings"]["meta"] = {"version": 5}  # KiCad 10 blanks the profile names of an older version
    if rules is not None:
        design["rules"] = {k: v for k, v in design["rules"].items() if not k.startswith("solder_")} | rules
    if severity is not None:
        design.setdefault("rule_severities", {})["tuning_profile_track_geometries"] = severity
    path.write_text(json.dumps(data), encoding="utf-8")


def _pinned(tmp_path: Path, **settings: object) -> tuple[Path, str]:
    board = _write_board_dir(tmp_path)
    _edit(board, **settings)
    return board, pin_baseline_file(board, drc=_FakeDrc(_report()))["baseline_path"]


def _as_before_588(path: str) -> None:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    for key in ("component_class_settings", PROFILES, VERSION):
        data.pop(key, None)
    data["rules_digest"] = rules_digest(data)
    Path(path).write_text(json.dumps(data), encoding="utf-8")


MASK = {"solder_mask_clearance": 0.6, "solder_mask_min_width": 0.5}
ZERO = {"solder_mask_clearance": 0.0, "solder_mask_min_width": 0.0}


@pytest.mark.parametrize(
    "before, now, key",
    [
        ({"profiles": _profiles(500000)}, {"profiles": _profiles()}, PROFILES),
        ({"profiles": _profiles(500000)}, {"profiles": ABSENT}, PROFILES),
        ({"profiles": _profiles(500000)}, {"profiles": _profiles(250000)}, PROFILES),
        ({"profiles": _profiles()}, {"profiles": _profiles(250000)}, PROFILES),
        ({"profiles": _profiles()}, {"profiles": "x"}, PROFILES),
        ({"rules": MASK, "meta": {"version": 1}}, {"meta": {"version": 2}}, VERSION),
        ({"rules": MASK, "meta": {"version": 1}}, {"meta": ABSENT}, VERSION),
        ({"rules": MASK, "meta": {"version": 2}}, {"meta": {"version": 1}}, VERSION),
        ({"rules": MASK, "meta": {"version": 2}}, {"meta": {"version": True}}, VERSION),
        ({"rules": MASK, "meta": {"version": 2}}, {"meta": {"version": 1.9}}, VERSION),
        ({"rules": MASK, "meta": {"version": 2}}, {"meta": {"version": 2**32 + 1}}, VERSION),
        ({"rules": MASK, "meta": {"version": 2}}, {"meta": "x"}, VERSION),
        ({"rules": {"solder_paste_clearance": 1.0}, "meta": {"version": 2}}, {"meta": {"version": 1}}, VERSION),
        ({"rules": {"solder_paste_margin_ratio": 0.1}, "meta": {"version": 2}}, {"meta": {"version": 1}}, VERSION),
    ],
)
def test_a_changed_setting_never_passes_and_is_listed(tmp_path: Path, before: dict, now: dict, key: str) -> None:
    board, pinned = _pinned(tmp_path, **before)
    _edit(board, **now)

    result = _grade(board, baseline_path=pinned)

    assert result["verdict"] == "INCOMPLETE"
    assert f"rules changed since pinning: {key}" in result["incomplete_reasons"]
    assert result["rule_loosening"]["status"] == "unproven"
    assert {change["subject"] for change in result["rule_loosening"]["changes"]} == {key}


@pytest.mark.parametrize("old", [False, True], ids=["new baseline", "old baseline"])
@pytest.mark.parametrize(
    "before, now",
    [
        ({"profiles": ABSENT}, {"profiles": _profiles()}),
        ({"profiles": _profiles()}, {"profiles": _profiles(version=2)}),
        ({"profiles": _profiles()}, {"profiles": {}}),
        ({"profiles": ABSENT, "named": ""}, {"named": ""}),
        ({"rules": {}, "meta": {"version": 1}}, {"meta": {"version": 2}}),
        ({"rules": ZERO, "meta": ABSENT}, {"meta": {"version": 2}}),
        ({"rules": ZERO, "meta": {"version": 2}}, {"meta": {"version": 3}}),
    ],
)
def test_a_project_without_such_settings_passes_as_before(tmp_path: Path, old: bool, before: dict, now: dict) -> None:
    board, pinned = _pinned(tmp_path, **before)
    if old:
        _as_before_588(pinned)
    _edit(board, **now)

    result = _grade(board, baseline_path=pinned)

    assert result["verdict"] == "PASS", result["incomplete_reasons"]
    assert result["rule_loosening"]["status"] == "none_found"


@pytest.mark.parametrize("settings", [{"profiles": _profiles(500000), "named": "P"}, {"named": "P"}, {"rules": MASK, "meta": {"version": 1}},
                                      {"rules": MASK, "meta": {"version": 2}}])
def test_the_settings_as_pinned_pass(tmp_path: Path, settings: dict) -> None:
    board, pinned = _pinned(tmp_path, **settings)

    assert _grade(board, baseline_path=pinned)["verdict"] == "PASS"


@pytest.mark.parametrize(
    "settings, name, wrong_type",
    [
        ({"profiles": _profiles(500000)}, PROFILES, None),
        ({"profiles": _profiles(), "named": "P"}, PROFILES, None),
        ({"profiles": ABSENT, "named": 1}, PROFILES, "tuning_profile is a number"),
        ({"rules": MASK, "meta": {"version": 1}}, "board.design_settings.meta.version", None),
        ({"rules": MASK, "meta": {"version": 2}}, "board.design_settings.meta.version", None),
        ({"rules": {**ZERO, "solder_mask_min_width": 0.1}, "meta": ABSENT}, "board.design_settings.meta.version", None),
        ({"rules": {"solder_mask_clearance": "0"}, "meta": {"version": 2}}, "board.design_settings.meta.version",
         "solder_mask_clearance is a text"),
    ],
)
def test_an_old_baseline_is_refused_where_the_setting_can_matter(
    tmp_path: Path, settings: dict, name: str, wrong_type: str | None
) -> None:
    board, pinned = _pinned(tmp_path, **settings)
    _as_before_588(pinned)

    result = _grade(board, baseline_path=pinned)

    assert result["verdict"] == "INCOMPLETE"
    reasons = list(result["incomplete_reasons"])
    if wrong_type is not None:  # its own reason, first (issue 576)
        assert wrong_type in reasons.pop(0)
    assert len(reasons) == 1 and name in reasons[0] and "pin again with pin_rule_baseline" in reasons[0]
    assert result["rule_loosening"]["status"] == "unproven"


@pytest.mark.parametrize("meta", ["x", {"version": True}, {"version": "0"}, {"version": 0, "more": 1}])
def test_a_section_with_an_odd_meta_is_not_taken_for_an_absent_one(meta: object) -> None:
    pinned = rule_loosening.project_sections({PROFILES: {"meta": meta, "tuning_profiles_impedance_geometric": []}})
    assert pinned[PROFILES] == {"meta": meta, "tuning_profiles_impedance_geometric": []}


@pytest.mark.parametrize("version", ["1", "2", 2.5, [2]])
def test_a_version_that_is_no_whole_number_is_pinned_as_it_stands(version: object) -> None:
    design = {"rules": MASK, "meta": {"version": version}}
    assert rule_loosening.project_sections({"board": {"design_settings": design}})[VERSION] == version


@pytest.mark.parametrize("classes", [None, [], [{"name": "Default"}], [{"tuning_profile": ""}, {"tuning_profile": None}]])
def test_net_classes_that_name_no_profile(classes: object) -> None:
    assert not rule_loosening._names_a_profile({"classes": classes})


@pytest.mark.parametrize("settings", [[], {"classes": {}}, {"classes": [1]}, {"classes": [{}, {"tuning_profile": "P"}]}])
def test_net_classes_that_name_a_profile_or_cannot_be_read(settings: object) -> None:
    assert rule_loosening._names_a_profile(settings)


@pytest.mark.parametrize(
    "text, other",
    [
        ("(setup)", False),
        ("(setup (pad_to_mask_clearance 0) (solder_mask_min_width 0.0))", False),
        ("(setup (pad_to_mask_clearance 0.05))", True),
        ("(setup\n(pad_to_mask_clearance\n-0.05\n))", True),
        ("(setup (solder_mask_min_width 0.1))", True),
        ("(setup (pad_to_mask_clearance 0) (pad_to_mask_clearance 0.05))", True),
        ("(setup (pad_to_mask_clearance x))", True),
    ],
)
def test_a_left_over_zero_matters_only_where_the_board_says_something_else(text: str, other: bool) -> None:
    assert rule_loosening._mask_or_paste_differs(ZERO, text) is other


def test_rules_that_are_no_object_leave_the_version_pinned() -> None:
    assert rule_loosening.project_sections({"board": {"design_settings": {"rules": [], "meta": {"version": 1}}}})[VERSION] == 1


def test_an_old_baseline_without_the_board_text_is_unproven() -> None:
    old = {"rule_severities": {}, "drc_exclusions": [], "ignored_checks": [], "dru_sha256": None, "net_settings": {}, "constraints": ZERO}
    now = {**old, **rule_loosening.project_sections({})}

    assert rule_loosening.diff(old, now, None, current_variables={})["status"] == "unproven"
    assert rule_loosening.diff(old, now, None, current_variables={}, board_text=lambda: "(setup)")["status"] == "none_found"


def test_compare_custom_rules_reads_the_board_for_an_old_baseline(tmp_path: Path) -> None:
    board, pinned = _pinned(tmp_path, rules=ZERO, meta={"version": 2})
    _as_before_588(pinned)

    assert compare_custom_rules(str(board.with_suffix(".kicad_dru")), baseline_path=pinned)["status"] == "none_found"


# --- real kicad-cli ------------------------------------------------------------


def _count(board: Path, kind: str) -> int:
    report = kicad_cli.run_drc(board, refill_zones=False, schematic_parity=False)
    return sum(v["type"] == kind and v["severity"] == "error" for v in report["violations"])


@real_kicad
@pytest.mark.parametrize("old", [False, True], ids=["new baseline", "old baseline"])
@pytest.mark.parametrize(
    "kind, before, now",
    [
        ("track_width", {"named": "P", "severity": "error", "profiles": _profiles(500000)}, {"profiles": _profiles()}),
        # at KiCad's default severity (ignore) the profile's own rule replaces the board minimum and says nothing
        ("track_width", {"named": "P", "severity": "ignore", "rules": {"min_track_width": 0.5}}, {"profiles": _profiles(250000)}),
        ("solder_mask_bridge", {"rules": MASK, "meta": {"version": 1}}, {"meta": {"version": 2}}),
    ],
    ids=["profile emptied", "profile added", "version raised"],
)
def test_the_real_gate_does_not_pass_on_the_lost_violations(tmp_path: Path, old: bool, kind: str, before: dict, now: dict) -> None:
    copy_fixture(Path(__file__).parent / "fixtures" / "verify_pass_base", tmp_path / "board")
    board = tmp_path / "board" / "verify_pass_base.kicad_pcb"
    _edit(board, **before)
    assert _count(board, kind) > 0
    pinned = pin_baseline_file(board)["baseline_path"]
    if old:
        _as_before_588(pinned)
    _edit(board, **now)
    assert _count(board, kind) == 0

    result = verify_board(board, parity="not_applicable", parity_reason="fixture", baseline_path=pinned)

    assert (result["violations"], result["unconnected"]) == ([], [])
    assert result["verdict"] == "INCOMPLETE"
    assert result["rule_loosening"]["status"] == "unproven"


@real_kicad
def test_real_kicad_applies_the_mask_values_below_version_two_only(tmp_path: Path) -> None:
    copy_fixture(Path(__file__).parent / "fixtures" / "verify_pass_base", tmp_path / "board")
    board = tmp_path / "board" / "verify_pass_base.kicad_pcb"
    applied = {}
    for meta in (ABSENT, {"version": 1}, {"version": True}, {"version": 2**32 + 1}, {"version": 3}):
        _edit(board, rules=MASK, meta=meta)
        applied[repr(meta) if meta is not ABSENT else "absent"] = _count(board, "solder_mask_bridge") > 0
    assert applied == {"absent": False, "{'version': 1}": True, "{'version': True}": True,
                       "{'version': 4294967297}": True, "{'version': 3}": False}
