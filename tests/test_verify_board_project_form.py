"""A value of the wrong JSON type in the .kicad_pro is INCOMPLETE with a reason that names file and key (issue 576).

KiCad says nothing about such a value, and a baseline pinned from the broken file agrees with it. The edits go through the write layer on a tmp_path copy of a fixture.
"""

from __future__ import annotations

import collections
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from boardproof import dru, kicad_cli, rule_files, write_layer
from boardproof.verify_board import pin_baseline_file, verify_board
from tests._fixture_copy import copy_fixture
from tests._kicad_faults import rewrite_bytes
from tests.test_verify_board import _FakeDrc, _report, _write_board_dir

TESTS = Path(__file__).parent
DESIGN = "board.design_settings"
WRONG = {"list": [1], "text": "x", "number": 5, "null": None}
real_kicad = pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="kicad-cli not installed")


def _set(board: Path, key: str, value: Any) -> None:
    """``key``: a dotted path from the top level (``""`` is the top level itself); a number is a list index."""
    path = board.with_suffix(".kicad_pro")
    data = json.loads(path.read_text(encoding="utf-8"))
    if key:
        *parents, last = [int(k) if k.isdigit() else k for k in key.split(".")]
        holder = data
        for k in parents:
            holder = holder[k] if isinstance(holder, list) else holder.setdefault(k, {})
        holder[last] = value
    else:
        data = value
    write_layer.save_project(data, path)


def _pin(board: Path) -> str:
    return pin_baseline_file(board, drc=_FakeDrc(_report()))["baseline_path"]


def _grade(board: Path, pinned: str) -> dict:
    return verify_board(board, parity="required", drc=_FakeDrc(_report()), baseline_path=pinned)


def _reason(result: dict, board: Path) -> str:
    assert result["verdict"] == "INCOMPLETE", result["incomplete_reasons"]
    named = [r for r in result["incomplete_reasons"] if board.with_suffix(".kicad_pro").name in r]
    assert named and not any("AttributeError" in r or "TypeError" in r for r in result["incomplete_reasons"]), result["incomplete_reasons"]
    return " ".join(named)


@pytest.mark.parametrize(
    "key, found",
    [(key, found) for key in ("", "board", DESIGN, f"{DESIGN}.rule_severities", f"{DESIGN}.drc_exclusions")
     for found in WRONG if (key, found) != (f"{DESIGN}.drc_exclusions", "list")],
)
def test_a_section_of_the_wrong_type_is_incomplete_and_named(tmp_path: Path, key: str, found: str) -> None:
    board = _write_board_dir(tmp_path)
    pinned = _pin(board)
    _set(board, key, WRONG[found])

    reason = _reason(_grade(board, pinned), board)

    assert (f"{key} is " if key else "one strict UTF-8 JSON object") in reason


@pytest.mark.parametrize(
    "key, value, said",
    [
        *[(f"{DESIGN}.rules", value, "not an object") for value in WRONG.values()],
        (f"{DESIGN}.rules.min_clearance", "0.2", "is a text, not a number"),
        (f"{DESIGN}.rules.min_track_width", True, "is true or false, not a number"),
        (f"{DESIGN}.rules.solder_mask_clearance", None, "is null, not a number"),
        (f"{DESIGN}.rules.allow_microvias", "no", "not true or false"),
        (f"{DESIGN}.rule_severities.clearance", 5, "is a number, not a text"),
        (f"{DESIGN}.drc_exclusions", "x", "is a text, not a list"),
        (f"{DESIGN}.drc_exclusions", [5], "drc_exclusions[0] is a number"),
        (f"{DESIGN}.meta", "x", "not an object"),
        (f"{DESIGN}.meta.version", "2", "not a whole number"),
        ("net_settings", [1], "not an object"),
        ("net_settings.classes", "x", "not a list"),
        ("net_settings.classes.0", 5, "classes[0] is a number, not an object"),
        ("net_settings.classes.0.clearance", "0.2", "is a text, not a number"),
        ("net_settings.classes.0.track_width", [1], "classes[0].track_width is a list, not a number"),
        ("net_settings.classes.0.priority", 1.5, "not a whole number"),
        ("net_settings.netclass_patterns", {"a": 1}, "is an object, not a list"),
        ("net_settings.netclass_patterns", [{"netclass": 5, "pattern": "A"}], "netclass_patterns[0].netclass is a number"),
        ("net_settings.netclass_assignments", [1], "is a list, not null or an object"),
        ("net_settings.netclass_assignments", {"GND": 5}, "netclass_assignments.GND is a number"),
        ("net_settings.meta.version", None, "not a whole number"),
        ("text_variables", [1], "not an object"),
        ("component_class_settings", "x", "not an object"),
        ("component_class_settings", {"assignments": {}}, "assignments is an object, not a list"),
        ("tuning_profiles", 5, "not an object"),
        ("tuning_profiles", {"tuning_profiles_impedance_geometric": [{"layer_entries": [{"width": "1"}]}]},
         "layer_entries[0].width is a text, not a number"),
    ],
)
def test_a_wrong_type_that_was_pinned_too_never_passes(tmp_path: Path, key: str, value: Any, said: str) -> None:
    board = _write_board_dir(tmp_path)
    _set(board, key, value)

    assert said in _reason(_grade(board, _pin(board)), board)


CLASS, EXCLUSION, NETS = "net_settings.classes.0", f"{DESIGN}.drc_exclusions.0", "net_settings.netclass_assignments"
GEOMETRY = "tuning_profiles.tuning_profiles_impedance_geometric"
# Every value of rule_files._FORM, written out so that a key lost from the table turns its case red.
KEYS = [
    "board", DESIGN, f"{DESIGN}.rules", *(f"{DESIGN}.rules.{k}" for k in ("min_*", "max_*", "solder_*", "allow_*", "use_*")),
    f"{DESIGN}.rule_severities", f"{DESIGN}.rule_severities.*", f"{DESIGN}.drc_exclusions", EXCLUSION, f"{EXCLUSION}.0",
    f"{DESIGN}.meta", f"{DESIGN}.meta.version",
    "net_settings", "net_settings.classes", CLASS, *(f"{CLASS}.{k}" for k in (
        "name", "tuning_profile", "priority", "nets", "nets.0", "clearance", "track_width", "via_diameter", "via_drill",
        "microvia_diameter", "microvia_drill", "diff_pair_width", "diff_pair_gap", "diff_pair_via_gap", "bus_width",
        "wire_width", "line_style")),
    *(f"net_settings.netclass_patterns{k}" for k in ("", ".0", ".0.netclass", ".0.pattern")),
    NETS, f"{NETS}.*", f"{NETS}.*.0", "net_settings.meta", "net_settings.meta.version",
    "text_variables", "text_variables.*",
    *(f"component_class_settings{k}" for k in (
        "", ".assignments", ".assignments.0", ".assignments.0.component_class", ".assignments.0.conditions_operator",
        ".assignments.0.conditions", ".assignments.0.conditions.*", ".assignments.0.conditions.*.primary",
        ".assignments.0.conditions.*.secondary", ".sheet_component_classes", ".sheet_component_classes.enabled", ".meta", ".meta.version")),
    "tuning_profiles", "tuning_profiles.meta", "tuning_profiles.meta.version", GEOMETRY, f"{GEOMETRY}.0", *(f"{GEOMETRY}.0.{k}" for k in (
        "profile_name", "type", "target_impedance", "enable_time_domain_tuning", "via_prop_delay", "via_overrides", "via_overrides.0",
        *(f"via_overrides.0.{k}" for k in ("signal_layer_from", "signal_layer_to", "via_layer_from", "via_layer_to", "delay")),
        "layer_entries", "layer_entries.0", *(f"layer_entries.0.{k}" for k in (
            "signal_layer", "top_reference_layer", "bottom_reference_layer", "width", "diff_pair_gap", "delay")))),
]
SAMPLES = {"min_*": "min_clearance", "max_*": "max_error", "solder_*": "solder_mask_clearance", "allow_*": "allow_microvias",
           "use_*": "use_height_for_length_calcs"}


def _keys_of(form: Any, where: str = "") -> set[str]:
    if isinstance(form, tuple):
        return set().union(*(_keys_of(f, where) for f in form))
    inside = {"0": form[0]} if isinstance(form, list) else form if isinstance(form, dict) else {}
    return ({where} - {""}).union(*(_keys_of(f, f"{where}.{k}" if where else k) for k, f in inside.items()))


def test_the_list_of_keys_is_the_whole_table() -> None:
    assert set(KEYS) == _keys_of(rule_files._FORM)


@pytest.mark.parametrize("key", KEYS)
def test_every_key_of_the_table_is_refused_when_the_broken_file_was_pinned(tmp_path: Path, key: str) -> None:
    """The broken value is ``{"odd": 1}`` or, where the form is an object, a number: a wrong type everywhere."""
    parts = key.split(".")
    if len(parts) > 1 and parts[-2] == "rules":
        parts[-1] = SAMPLES[parts[-1]]
    parts = ["GND" if p == "*" else p for p in parts]
    is_object = any(k.startswith(f"{key}.") and not k.startswith(f"{key}.0") for k in KEYS)
    value: Any = 5 if is_object else {"odd": 1}
    board = _write_board_dir(tmp_path)
    path = board.with_suffix(".kicad_pro")
    data = json.loads(path.read_text(encoding="utf-8"))
    holder: Any = data
    for part, following in zip(parts, [*parts[1:], None], strict=True):  # missing or null holders on the way are made
        at: Any = int(part) if isinstance(holder, list) else part
        if isinstance(holder, list) and not holder:
            holder.append(None)
        if following is None:
            holder[at] = value
        else:
            kind = list if following == "0" else dict
            if isinstance(holder, list) or not isinstance(holder.get(at), kind):
                holder[at] = holder[at] if isinstance(holder, list) and isinstance(holder[at], kind) else kind()
            holder = holder[at]
    write_layer.save_project(data, path)
    try:
        pinned = _pin(board)
    except ValueError as exc:  # not even pinned: then grade against the rules of the sound file
        assert path.name in str(exc)
        pinned = _pin(_write_board_dir(tmp_path))
        write_layer.save_project(data, path)

    shown = "".join(f"[{p}]" if p == "0" else f".{p}" for p in parts).lstrip(".")
    assert f"{shown} is {'a number' if is_object else 'an object'}, not " in _reason(_grade(board, pinned), board)


@pytest.mark.parametrize(
    "data", [b"", b"{", b"board", '{"x": "é"}'.encode("latin-1"), "{}".encode("utf-16")],
    ids=["empty", "cut off", "text", "Latin-1", "UTF-16"],
)
def test_a_file_that_is_not_json_or_not_utf8_is_incomplete_and_named(tmp_path: Path, data: bytes) -> None:
    board = _write_board_dir(tmp_path)
    pinned = _pin(board)
    rewrite_bytes(board.with_suffix(".kicad_pro"), lambda _good: data)

    assert "is not a readable project file" in _reason(_grade(board, pinned), board)


def test_a_linked_board_is_also_judged_by_the_project_beside_its_target(tmp_path: Path) -> None:
    (tmp_path / "target").mkdir()
    (tmp_path / "link").mkdir()
    target = _write_board_dir(tmp_path / "target")
    board = _write_board_dir(tmp_path / "link")
    board.unlink()
    board.symlink_to(target)
    pinned = _pin(board)
    assert _grade(board, pinned)["verdict"] == "PASS"
    _set(target, f"{DESIGN}.rules", "x")

    assert "rules is a text, not an object" in _reason(_grade(board, pinned), target)


def test_pinning_names_the_wrong_type(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)
    _set(board, f"{DESIGN}.rules", "x")
    assert "design_settings.rules is a text" in pin_baseline_file(board, drc=_FakeDrc(_report()))["rules_warning"]

    _set(board, "board", [])
    with pytest.raises(ValueError, match=r"kicad_pro.*board is a list, not an object"):
        _pin(board)


WRONG_ON_PURPOSE = TESTS / "fixtures" / "issue643_cases" / "C07" / "C07.kicad_pro"  # its class clearance is a text


def _projects() -> list[Path]:
    found = [*TESTS.rglob("*.kicad_pro"), *Path("/usr/share/kicad").rglob("*.kicad_pro")]
    return [p for p in found if p != WRONG_ON_PURPOSE and rule_files._read_project(p) is not None]


def test_every_project_file_of_the_tests_and_of_kicads_install_has_the_normal_form() -> None:
    projects = _projects()
    assert len(projects) > 20
    assert {str(p): wrong for p in projects if (wrong := rule_files.wrong_types(rule_files._read_project(p)))} == {}
    assert rule_files.wrong_types(rule_files._read_project(WRONG_ON_PURPOSE))


@real_kicad
def test_kicad_drops_a_wrong_type_without_a_word(tmp_path: Path) -> None:
    """What the reason says KiCad may do: the edge clearance of the project is gone, with exit code 0."""
    board = copy_fixture(TESTS / "fixtures" / "verify_pass_base", tmp_path / "b") / "verify_pass_base.kicad_pcb"

    def edge_findings() -> int:
        report = kicad_cli.run_drc(board, refill_zones=False, schematic_parity=False)
        return collections.Counter(v["type"] for v in report["violations"])["copper_edge_clearance"]

    _set(board, f"{DESIGN}.rules.min_copper_edge_clearance", 8.0)
    assert edge_findings() > 0
    _set(board, f"{DESIGN}.rules.min_copper_edge_clearance", "8.0")
    assert edge_findings() == 0


@real_kicad
def test_kicad_drops_a_component_class_that_is_not_a_text(tmp_path: Path) -> None:
    board = copy_fixture(TESTS / "fixtures" / "verify_pass_base", tmp_path / "b") / "verify_pass_base.kicad_pcb"
    dru.save_probed(board, "(version 1)\n", (
        "(rule m (condition \"A.hasComponentClass('MAINS')\") (constraint clearance (min 8mm)))",))
    assigned = {"conditions_operator": "ALL", "conditions": {"REFERENCE": {"primary": "R1"}}}

    def clearance_findings(name: Any) -> int:
        _set(board, "component_class_settings", {
            "assignments": [{**assigned, "component_class": name}], "meta": {"version": 0},
            "sheet_component_classes": {"enabled": False}})
        report = kicad_cli.run_drc(board, refill_zones=False, schematic_parity=False)
        return collections.Counter(v["type"] for v in report["violations"])["clearance"]

    assert clearance_findings("MAINS") > 0
    assert clearance_findings(5) == 0
