"""A value of the .kicad_pro that KiCad does not apply as written is INCOMPLETE and named, also when it was pinned (issue 615).

The JSON types are right here (tests/test_verify_board_project_form.py has the wrong ones). KiCad exits 0 and says nothing.
The edits go through the write layer on a tmp_path copy of a fixture.
"""

from __future__ import annotations

import collections
import copy
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from kicad_tools.sexp import parse_string

from boardproof import dru, kicad_cli, rule_files, write_layer
from boardproof.verify_board import pin_baseline_file, verify_board
from tests._fixture_copy import copy_fixture
from tests.test_verify_board import _FakeDrc, _report, _write_board_dir
from tests.test_verify_board_project_form import _grade, _pin, _projects, _reason, real_kicad

FIXTURES = Path(__file__).parent / "fixtures"
RULES = "board.design_settings.rules"
Edit = Callable[[dict[str, Any]], Any]
# Written out, not taken from the code: read with KiCad 10.0.9's own loader, one step inside and outside each end.
LIMITS = {
    "min_clearance": (0, 25), "min_track_width": (0, 25), "min_via_annular_width": (0, 25), "min_via_diameter": (0, 25),
    "min_through_hole_diameter": (0, 25), "min_groove_width": (0, 25), "min_text_thickness": (0, 25),
    "solder_mask_to_copper_clearance": (0, 25), "min_microvia_diameter": (0, 10), "min_microvia_drill": (0, 10),
    "min_hole_to_hole": (0, 10), "min_connection": (0, 100), "min_hole_clearance": (0, 100), "min_text_height": (0, 100),
    "min_silk_clearance": (-10, 100), "min_copper_edge_clearance": (-0.01, 25), "max_error": (0.0001, 1), "min_resolved_spokes": (0, 99),
}


def _edit(board: Path, change: Edit) -> None:
    path = board.with_suffix(".kicad_pro")
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    write_layer.save_project(data, path)


def _class(name: str, **values: Any) -> Edit:
    """Adds a class like Default with this name and these values; a value None removes the key."""

    def change(data: dict[str, Any]) -> None:
        classes = data["net_settings"]["classes"]
        made = {**copy.deepcopy(classes[0]), "name": name, "priority": len(classes) - 1, **values}
        classes.append({k: v for k, v in made.items() if v is not None})

    return change


def _all(*changes: Edit) -> Edit:
    return lambda data: [change(data) for change in changes]


def _net(**settings: Any) -> Edit:
    return lambda data: data["net_settings"].update(settings)


def _version(number: int | None) -> Edit:
    return _net(meta={} if number is None else {"version": number})


def _patterns(*pairs: tuple[str, str]) -> Edit:
    return _net(netclass_patterns=[{"pattern": pattern, "netclass": name} for pattern, name in pairs])


def _rule(key: str, value: Any) -> Edit:
    return lambda data: data["board"]["design_settings"]["rules"].update({key: value})


def _design(**settings: Any) -> Edit:
    return lambda data: data["board"]["design_settings"].update(settings)


def _component(*assignments: dict[str, Any]) -> Edit:
    return lambda data: data.update(component_class_settings={
        "assignments": list(assignments), "meta": {"version": 0}, "sheet_component_classes": {"enabled": False}})


MAINS = {"component_class": "MAINS", "conditions_operator": "ALL", "conditions": {"REFERENCE": {"primary": "R1"}}}


def _when(kind: str, primary: str, **more: str) -> dict[str, Any]:
    return {**MAINS, "conditions": {kind: {"primary": primary, **more}}}


def _profile(name: str = "P", kind: int = 0, without: str = "", **layer: Any) -> dict[str, Any]:
    entry = {"signal_layer": "F.Cu", "top_reference_layer": "F.Cu", "bottom_reference_layer": "B.Cu", "width": 500000,
             "diff_pair_gap": 0, "delay": 0, **layer}
    made = {"profile_name": name, "type": kind, "target_impedance": 50.0, "enable_time_domain_tuning": False,
            "via_prop_delay": 0, "via_overrides": [], "layer_entries": [{k: v for k, v in entry.items() if k != without}]}
    return {k: v for k, v in made.items() if k != without}


def _profiles(*profiles: dict[str, Any], version: int = 5) -> Edit:
    return _all(lambda data: data.update(tuning_profiles={"tuning_profiles_impedance_geometric": list(profiles), "meta": {"version": 0}}),
                lambda data: data["net_settings"]["classes"][0].update(tuning_profile="P"), _version(version))


def _twice(*widths: int) -> dict[str, Any]:
    return {**_profile(), "layer_entries": [_profile(width=width)["layer_entries"][0] for width in widths]}


OVERRIDE = {"signal_layer_from": "F.Cu", "signal_layer_to": "B.Cu", "via_layer_from": "F.Cu", "via_layer_to": "B.Cu", "delay": 1}

REFUSED: dict[str, tuple[Edit, str]] = {
    "class twice": (_all(_class("HV"), _class("HV", clearance=0.1)), "the class 'HV' is defined 2 times"),
    "Default twice": (_class("Default"), "the class 'Default' is defined 2 times"),
    "class without a name": (lambda data: data["net_settings"]["classes"].append({"clearance": 0.5}), "classes[1] has no name"),
    "empty class name": (_class(""), "a class has an empty name"),
    "backslash": (_class("HV\\"), "the class name 'HV\\\\' holds a backslash"),
    "backslash in a pattern": (_patterns(("GND", "HV\\")), "the class name 'HV\\\\' holds a backslash"),
    "backslash in an assignment": (_net(netclass_assignments={"GND": ["HV\\"]}), "the class name 'HV\\\\' holds a backslash"),
    "backslash in a text assignment": (_net(netclass_assignments={"GND": "HV\\"}), "the class name 'HV\\\\' holds a backslash"),
    "name of a composite": (_all(_class("A"), _class("B"), _class("A,B")), "the class name 'A,B' can also be the name"),
    "name of a composite with an undefined class": (_all(_class("A,Default"), _patterns(("GND", "A"))), "the class name 'A,Default' can also"),
    "pattern without a class": (_net(netclass_patterns=[{"pattern": "GND"}]), "netclass_patterns[0] has no netclass"),
    "priority": (_class("HV", priority=2**32), "a priority of 4294967296, outside 32 bits"),
    "low priority": (_class("HV", priority=-(2**31) - 1), "a priority of -2147483649, outside 32 bits"),
    "class key": (_class("HV", clearence=0.6), "has the key 'clearence'"),
    "clearance": (_class("HV", clearance=500.1), "a clearance of 500.1 mm, outside 0 to 500"),
    "two values": (_all(_class("HV", clearance=600), _rule("min_track_width", 26)), "min_track_width is 26 mm, outside 0 to 25"),
    **{f"class {key} {value}": (_class("HV", **{key: value}), f"states a {key} of {value} mm, outside 0 to 2147")
       for key in ("track_width", "via_diameter", "via_drill", "microvia_diameter", "microvia_drill", "diff_pair_width",
                   "diff_pair_gap", "diff_pair_via_gap") for value in (-0.1, 2147.1)},
    "nets, version 5": (_all(_class("HV", nets=["GND"]), _version(5)), "is 5, with which KiCad ignores the nets listed in the class 'HV'"),
    "nets, version 3": (_all(_class("HV", nets=["GND"]), _version(3)), "is 3, with which KiCad ignores the nets"),
    "nets, no version": (_all(_class("HV", nets=["GND"]), _version(None)), "is absent, with which KiCad ignores the nets"),
    **{f"patterns, version {n}": (_all(_class("HV"), _patterns(("GND", "HV")), _version(n)), f"is {n}, with which KiCad ignores net_settings.netclass_patterns")
       for n in (0, 1, 2)},
    **{f"members, version {n}": (_all(_class("HV"), _patterns(("GND", "HV")), _version(n)), f"is {n}, with which KiCad is not shown to read") for n in (-1, 7)},
    **{f"priorities, version {n}": (_all(_class("A", priority=5), _class("B", priority=1), _net(netclass_assignments={"GND": ["A", "B"]}), _version(n)),
                                    f"is {n}, with which KiCad ranks the classes by their order") for n in (0, 3)},
    **{f"tuning profile, version {n}": (_profiles(_profile(), version=n), "names a tuning profile, which KiCad is shown to read only with") for n in (3, 4, 7)},
    "spokes": (_rule("min_resolved_spokes", 2.5), "min_resolved_spokes is 2.5, not a whole number"),
    "unknown constraint": (_rule("min_clearence", 0.6), f"{RULES}.min_clearence is not a constraint KiCad is known to read"),
    "severity": (_design(rule_severities={"clearance": "eror"}), "rule_severities.clearance is 'eror', which KiCad reads as error"),
    **{f"component class {name!r}": (_component(MAINS, {**MAINS, "component_class": name}), "assignments[1].component_class is")
       for name in ("", 'a"b', "a\\", "a\nb")},
    "component operator": (_component({**MAINS, "conditions_operator": "all"}), "conditions_operator is 'all', not ALL or ANY"),
    **{f"component without {key}": (_component({k: v for k, v in MAINS.items() if k != key}), f"assignments[0] has no {key}") for key in MAINS},
    "condition type": (_component(_when("REFRENCE", "R1")), "conditions.REFRENCE is of a type KiCad does not know"),
    "condition empty": (_component(_when("REFERENCE", " ")), "conditions.REFERENCE states no value"),
    "condition without a value": (_component({**MAINS, "conditions": {"REFERENCE": {}}}), "conditions.REFERENCE states no value"),
    "field without a value": (_component(_when("FOOTPRINT_FIELD", "Value")), "conditions.FOOTPRINT_FIELD states no value"),
    **{f"condition {text!r}": (_component(_when("REFERENCE", text)), "conditions.REFERENCE holds a quote, a backslash")
       for text in ("R'1", 'R"1', "R1\\", "R1\nR2")},
    "field text": (_component(_when("FOOTPRINT_FIELD", "Value", secondary="1'")), "conditions.FOOTPRINT_FIELD holds a quote"),
    "custom quote": (_component(_when("CUSTOM", 'A.Reference == "R1"')), "conditions.CUSTOM holds a quote"),
    "custom": (_component(_when("CUSTOM", "A.Refrence == 'R1'")), "conditions.CUSTOM is not read here"),
    "side": (_component(_when("SIDE", "Top")), "conditions.SIDE is 'Top', not Any, Front or Back"),
    **{f"rotation {turn}": (_component(_when("ROTATION", turn)), f"conditions.ROTATION is '{turn}', not Any or a plainly written whole number of degrees from -179 to 180")
       for turn in ("45.5", "181", "270", "360", "-180", "99999999999", "+90", "090")},
    "reference list": (_component(_when("REFERENCE", "R1, R2")), "conditions.REFERENCE has a blank beside a comma"),
    "profile twice": (_profiles(_profile(), _profile(width=250000)), "the tuning profile 'P' is defined 2 times"),
    **{f"profile width {width}": (_profiles(_profile(width=width)), f"layer_entries[0].width is {width}, not a whole number")
       for width in (0.5, -1, 2**31)},
    "profile gap": (_profiles(_profile(diff_pair_gap=0.2)), "layer_entries[0].diff_pair_gap is 0.2, not a whole number"),
    "profile layer twice": (_profiles(_twice(9000000, 250000)), "layer_entries states the layer 'F.Cu' 2 times"),
    "profile override twice": (_profiles({**_profile(), "via_overrides": [OVERRIDE, OVERRIDE]}), "via_overrides states the layers 'F.Cu', 'B.Cu', 'F.Cu', 'B.Cu' 2 times"),
    "quote and profile": (_all(_class("a'b"), _profiles(_profile())), "the class name \"a'b\" holds a single quote: when a class of that name, or a net's joined classes, has"),
    "undefined quote and profile": (_all(_profiles(_profile()), _patterns(("GND", "a'b"))), "the class name \"a'b\" holds a single quote"),
    "profile layer": (_profiles(_profile(signal_layer="Top")), "layer_entries[0].signal_layer is 'Top', not KiCad's name"),
    "profile type": (_profiles(_profile(kind=2)), "[0].type is 2, not 0 or 1"),
    "profile pair": (_profiles(_profile(kind=1)), "layer_entries[0].width is stated without a diff_pair_gap"),
    **{f"profile without {key}": (_profiles(_profile(without=key)), f"has no {key}") for key in ("type", "target_impedance", "width", "profile_name")},
    **{f"{key} {value}": (_rule(key, value), f"{RULES}.{key} is {value}{'' if key == 'min_resolved_spokes' else ' mm'}, outside {low} to {high}")
       for key, (low, high) in LIMITS.items() for value in (low - 1 if key == 'min_resolved_spokes' else low - 0.0001, high + 1)},
}


@pytest.mark.parametrize("name", REFUSED)
def test_a_value_kicad_does_not_apply_never_passes_when_it_was_pinned_too(tmp_path: Path, name: str) -> None:
    change, said = REFUSED[name]
    board = _write_board_dir(tmp_path)
    _edit(board, change)

    assert said in _reason(_grade(board, _pin(board)), board)


# Keys KiCad 10 no longer uses and keeps when it saves a project (measured with pcbnew's SaveProject).
LEFTOVERS = {"min_via_annulus": 0.9, "min_via_drill": 0.9, "allow_microvias": False, "allow_blind_buried_vias": False,
             "solder_mask_clearance": 0.3, "solder_mask_min_width": 0.3, "solder_paste_clearance": 0.3, "solder_paste_margin_ratio": 0.3}

# Values at the limits and forms that look odd but that KiCad was measured to apply as written.
APPLIED: dict[str, Edit] = {
    "limits": lambda data: data["board"]["design_settings"]["rules"].update({k: high for k, (_low, high) in LIMITS.items()}),
    "low limits": lambda data: data["board"]["design_settings"]["rules"].update({k: low for k, (low, _high) in LIMITS.items()}),
    "class limits": _class("HV", clearance=500, track_width=2147, via_diameter=0, priority=2**31 - 1),
    "class without sizes": _class("HV", clearance=None, track_width=None, priority=None),
    "odd names": _all(_class("a'b\"(c) ${X} *?"), _class("Ω mains"), _class("default"), _class("x,y"), _class(" ")),
    "undefined class": _all(_patterns(("GND", "Ghost")), _net(netclass_assignments={"VCC": ["Ghost"], "GND": "Ghost"})),
    **{f"nets, version {n}": _all(_class("HV", nets=["GND"]), _version(n)) for n in (0, 1, 2)},
    **{f"patterns, version {n}": _all(_class("HV"), _patterns(("GND", "HV")), _version(n)) for n in (None, 3, 4, 5, 6)},
    **{f"assignments, version {n}": _all(_class("HV"), _net(netclass_assignments={"GND": ["HV"]}), _version(n)) for n in (0, 2, 3, 5)},
    "priorities, version 4": _all(_class("A", priority=5), _class("B", priority=1), _patterns(("GND", "A")), _version(4)),
    "priorities in order, version 3": _all(_class("A", priority=1), _class("B", priority=5), _patterns(("GND", "A")), _version(3)),
    "priorities without members": _all(_class("A", priority=5), _class("B", priority=1), _patterns(), _version(3)),
    "leftovers": _all(*(_rule(key, value) for key, value in LEFTOVERS.items()), _design(meta={"version": 2})),
    "mask of version 1": _all(_rule("solder_mask_min_width", 0.3), _design(meta={"version": 1})),
    "no micro via": _rule("min_microvia_diameter", 0.5),
    "component classes": _component(MAINS, {**MAINS, "conditions": {}}, _when("REFERENCE", "R1,R2"), _when("SIDE", "Back"), _when("ROTATION", "-90"),
                                    _when("ROTATION", "Any"), _when("FOOTPRINT_FIELD", "Value", secondary="1k"),
                                    _when("CUSTOM", "A.Reference == 'R1'"), {**MAINS, "component_class": "it's", "conditions_operator": "ANY"},
                                    {**MAINS, "conditions": {"REFERENCE": {"primary": "R1"}, "REFERENCE-1": {"primary": "R2"}}}),
    "profiles": _profiles(_profile(), _profile("Q", kind=1), _profile("S", kind=1, diff_pair_gap=200000, signal_layer="In30.Cu")),
    "rotation limits": _component(*(_when("ROTATION", turn) for turn in ("-179", "180", "0", "-1", "99"))),
    "profile without a version": _profiles({**_profile(), "via_overrides": [OVERRIDE, {**OVERRIDE, "via_layer_to": "In1.Cu"}]}, version=None),
    "no profile of that name": _profiles(),
}


@pytest.mark.parametrize("name", APPLIED)
def test_a_value_kicad_applies_as_written_still_passes(tmp_path: Path, name: str) -> None:
    board = _write_board_dir(tmp_path)
    _edit(board, APPLIED[name])

    result = _grade(board, _pin(board))

    assert result["verdict"] == "PASS", result["incomplete_reasons"]


def test_a_fail_does_not_hide_the_value(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)
    _edit(board, _rule("min_track_width", 26))
    pinned = _pin(board)
    error = {"type": "clearance", "severity": "error", "description": "Clearance violation", "items": []}

    result = verify_board(board, parity="required", drc=_FakeDrc(_report(violations=[error])), baseline_path=pinned)

    assert result["verdict"] == "FAIL"
    assert any("min_track_width is 26 mm" in reason for reason in result["incomplete_reasons"])


def test_pinning_names_the_value_and_how_to_mend_it(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)
    _edit(board, _rule("min_track_width", 26))

    warned = pin_baseline_file(board, drc=_FakeDrc(_report()))["rules_warning"]

    assert "min_track_width is 26 mm" in warned and "Correct what is named here" in warned and "Copy the project file" not in warned


def test_only_the_gate_asks(tmp_path: Path) -> None:
    """The zone fill, the export and the routers keep refusing for the Default class only."""
    board = _write_board_dir(tmp_path)
    _edit(board, _rule("min_track_width", 26))

    assert rule_files.problem(board) is None and rule_files.refusal(board, "autorouting") is None


def test_every_project_of_the_tests_and_of_kicads_install_is_accepted() -> None:
    """``template/kicad.kicad_pro`` states no net classes: such a project was refused before (issue 480)."""
    named = {}
    for project in _projects():
        board = project.with_suffix(".kicad_pcb")
        if why := rule_files.unapplied_values(rule_files._read_project(project), board if board.is_file() else None):
            named[project.name] = why
    assert named in ({}, {"kicad.kicad_pro": "net_settings.classes is absent or empty"})


def _with_vias(board: Path, *vias: str) -> Path:
    """Vias of the net GND: ``<kind> <size> <drill>``, 3 mm apart, below the parts of ``verify_pass_base``."""
    root = write_layer.load(board)
    net = next(str(n.values[-1]) for n in write_layer.load(board).find_all("net") if "GND" in map(str, n.values))
    for i, via in enumerate(vias):
        kind, size, drill = via.split()
        root.append(parse_string(f'(via {kind if kind != "through" else ""} (at {112 + 3 * i} 112) (size {size}) (drill {drill}) '
                                 f'(layers "F.Cu" "B.Cu") (net "{net}") (uuid "61561561-0000-4000-8000-00000000000{i}"))'))
    write_layer.save(root, board)
    return board


@pytest.mark.parametrize("kind, refused", [("micro", True), ("blind", False), ("buried", False), ("through", False)])
def test_a_class_micro_via_below_the_minimum_counts_only_with_a_micro_via(tmp_path: Path, kind: str, refused: bool) -> None:
    board = _with_vias(_write_board_dir(tmp_path), f"{kind} 0.4 0.2")
    _edit(board, _all(lambda data: data["net_settings"]["classes"][0].update(microvia_diameter=0.3), _rule("min_microvia_diameter", 0.5),
                      _rule("allow_microvias", False), _rule("allow_blind_buried_vias", False)))

    result = _grade(board, _pin(board))

    if refused:
        assert "the class 'Default' states a micro via diameter of 0.3 mm, which KiCad applies in place of" in _reason(result, board)
    else:
        assert result["verdict"] == "PASS", result["incomplete_reasons"]


def test_a_board_that_cannot_be_read_is_not_taken_as_without_vias(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    board = _write_board_dir(tmp_path)
    _edit(board, _rule("min_microvia_diameter", 0.5))
    data = rule_files._read_project(board.with_suffix(".kicad_pro"))

    def broken(_path: Path) -> None:
        raise ValueError("cut off")

    monkeypatch.setattr(write_layer, "load", broken)
    assert "could not be seen in" in rule_files.unapplied_values(data, board)


# --- the same with the real KiCad ---------------------------------------------------------------


def _base(tmp_path: Path) -> Path:
    return copy_fixture(FIXTURES / "verify_pass_base", tmp_path / "b") / "verify_pass_base.kicad_pcb"


HV = _all(_class("HV", clearance=8), _patterns(("*", "HV")))


@real_kicad
@pytest.mark.parametrize("change, said", [
    (_all(HV, _class("HV", clearance=0.1)), "the class 'HV' is defined 2 times"),
    (_all(HV, _class("x\\")), "holds a backslash"),
    (_rule("min_track_width", 26), "min_track_width is 26 mm"),
])
def test_the_real_gate_gives_no_pass_on_a_board_that_breaks_its_stated_rule(tmp_path: Path, change: Edit, said: str) -> None:
    board = _base(tmp_path)
    _edit(board, change)
    pinned = pin_baseline_file(board)["baseline_path"]

    result = verify_board(board, parity="not_applicable", parity_reason="fixture without a schematic", baseline_path=pinned)

    assert result["violations"] == [] and result["unconnected"] == []  # KiCad has nothing to say
    assert said in _reason(result, board)


def _found(board: Path, kind: str = "clearance") -> list[str]:
    report = kicad_cli.run_drc(board, refill_zones=False, schematic_parity=False)
    return [v["description"] for v in report["violations"] if v["type"] == kind]


@real_kicad
def test_kicad_drops_every_class_clearance_for_one_class_name(tmp_path: Path) -> None:
    board = _base(tmp_path)
    _edit(board, HV)
    assert _found(board)
    good = json.loads(board.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    for change, dropped in [(_class(""), True), (_class("x\\"), True), (_patterns(("*", "HV"), ("GND", "x\\")), True),
                            (_net(netclass_assignments={"GND": ["x\\"]}), True), (_class("a'b\"(c) ${X} *?"), False), (_class("Ω"), False)]:
        data = copy.deepcopy(good)
        change(data)
        write_layer.save_project(data, board.with_suffix(".kicad_pro"))
        assert (_found(board) == []) is dropped


@real_kicad
def test_the_limits_of_the_board_constraints_are_kicads(tmp_path: Path) -> None:
    """At its upper limit KiCad names each constraint as stated; 1 above it, none of them."""
    board = _with_vias(_base(tmp_path), "through 0.6 0.3", "micro 0.4 0.2")
    limits = {key: high for key, (_low, high) in LIMITS.items()}
    severities = dict.fromkeys(("text_height", "text_thickness", "hole_to_hole", "connection_width", "silk_overlap"), "error")

    def named(more: int) -> str:
        _edit(board, _all(_design(rules={key: high + more for key, high in limits.items()}, rule_severities=severities),
                          lambda data: data["net_settings"]["classes"][0].pop("microvia_diameter", None)))
        report = kicad_cli.run_drc(board, refill_zones=False, schematic_parity=False)
        return " ".join(v["description"] for v in report["violations"])

    stated = ("board minimum clearance 25", "minimum connection width 100", "min width 25", "min annular width 25", "min diameter 25",
              "min diameter 10", "min hole 25", "min hole 10", "constraints min 10", "hole clearance 100", "silk clearance 100",
              "min height 100", "min thickness 25", "edge clearance 25")
    at, beyond = named(0), named(1)
    assert [text for text in stated if f"{text}.0000 mm" not in at] == []
    assert not any(f"{high + more}.0000 mm" in beyond for high in (10, 25, 100) for more in (0, 1))


@real_kicad
def test_kicad_applies_a_class_micro_via_diameter_in_place_of_the_board_minimum(tmp_path: Path) -> None:
    board = _with_vias(_base(tmp_path), "micro 0.4 0.2")
    _edit(board, _all(_rule("min_microvia_diameter", 0.5), _rule("allow_microvias", False)))
    for size, found in ((0.5, 1), (0.3, 0)):
        _edit(board, lambda data, size=size: data["net_settings"]["classes"][0].update(microvia_diameter=size))
        assert len(_found(board, "via_diameter")) == found


@real_kicad
def test_kicad_drops_or_misreads_a_component_class_assignment(tmp_path: Path) -> None:
    board = _base(tmp_path)
    dru.save_probed(board, "(version 1)\n", (
        "(rule m (condition \"A.hasComponentClass('MAINS')\") (constraint clearance (min 8mm)))",))
    other = {**MAINS, "component_class": "X"}
    seen = collections.OrderedDict()
    for name, assigned in {"sound": [MAINS], "empty name": [MAINS, {**MAINS, "component_class": ""}], "typo": [MAINS, {**other, **_when("CUSTOM", "foo(")}],
                           "rotation": [_when("ROTATION", "45.5")], "side": [_when("SIDE", "Top")]}.items():
        _edit(board, _component(*assigned))
        seen[name] = len(_found(board))
    assert seen["sound"] > 0 and seen["rotation"] > seen["sound"]
    assert seen["empty name"] == seen["typo"] == seen["side"] == 0


@real_kicad
def test_kicad_reads_the_first_of_two_tuning_profiles_in_nanometres(tmp_path: Path) -> None:
    board = _base(tmp_path)
    severity = _design(rule_severities={"tuning_profile_track_geometries": "error"})
    for profiles, version, found in [([_profile(width=9000000)], 5, True), ([_profile(width=0.9)], 5, False), ([_profile(width=9000000)], 4, False),
                                     ([_profile(width=250000), _profile(width=9000000)], 5, False), ([_profile(width=9000000, signal_layer="Top")], 5, False)]:
        _edit(board, _all(_profiles(*profiles, version=version), severity))
        assert any("9.0000 mm" in text for text in _found(board, "track_width")) is found


def _named(board: Path, kind: str) -> str:
    return " | ".join(_found(board, kind))


TUNED = _design(rule_severities={"tuning_profile_track_geometries": "error"})
AB = [_class("A", clearance=8, priority=5), _class("B", clearance=9, priority=1)]
BOTH = _net(netclass_assignments={"GND": ["A", "B"]})
# What KiCad names for the stated value: the change, the check, a text its findings hold and one they do not.
MEASURED: dict[str, tuple[Edit, str, str, str]] = {
    "class once": (HV, "clearance", "clearance 8.0000 mm", "clearance 9."),
    "class twice": (_all(HV, _class("HV", clearance=9)), "clearance", "clearance 9.0000 mm", "clearance 8."),
    "track width 25": (_rule("min_track_width", 25), "track_width", "min width 25.0000 mm", "min width 0.2"),
    "track width 26 is 0.2": (_all(_rule("min_track_width", 26), _rule("min_via_annular_width", 26)), "annular_width", "min annular width 0.5000 mm", "26."),
    "class size 2147": (lambda data: data["net_settings"]["classes"][0].update(microvia_diameter=2147), "via_diameter", "min diameter 2147.0000 mm", "-"),
    "class size 2148": (lambda data: data["net_settings"]["classes"][0].update(microvia_diameter=2148), "via_diameter", "", "min diameter"),
    "priority": (_all(*AB, BOTH, _version(5)), "clearance", "clearance 9.0000 mm", "clearance 8."),
    "priority wrapped to 0": (_all(_class("A", clearance=8, priority=2**32), AB[1], BOTH, _version(5)), "clearance", "clearance 8.0000 mm", "clearance 9."),
    "priority, version 3": (_all(*AB, BOTH, _version(3)), "clearance", "clearance 8.0000 mm", "clearance 9."),
    "composite name": (_all(_class("A", clearance=8), _class("B"), _class("A,B", clearance=9), BOTH, _version(5)), "clearance",
                       "clearance 9.0000 mm", "clearance 8."),
    "nets, version 2": (_all(_class("HV", clearance=8, nets=["GND"]), _version(2)), "clearance", "clearance 8.0000 mm", "clearance 0."),
    "nets, version 5": (_all(_class("HV", clearance=8, nets=["GND"]), _version(5)), "clearance", "", "clearance 8."),
    "patterns, version 2": (_all(HV, _version(2)), "clearance", "", "clearance 8."),
    "unknown constraint": (_rule("min_clearence", 8), "clearance", "", "8."),
    "leftover constraints": (_all(_rule("min_via_annulus", 5), _rule("min_via_drill", 5)), "annular_width", "", "5."),
    "component without a value": (_component(_when("REFERENCE", " ")), "clearance", "clearance 8.0000 mm", "clearance 9."),
    "component unknown type": (_component(_when("REFRENCE", "R1")), "clearance", "clearance 8.0000 mm", "clearance 9."),
    "component quote": (_component(MAINS, {**MAINS, "component_class": 'a"b'}), "clearance", "", "8."),
    "component operator": (_component({**MAINS, "conditions_operator": "all", "conditions": {"REFERENCE": {"primary": "R1"}, "REFERENCE-1": {"primary": "ZZ"}}}),
                           "clearance", "clearance 8.0000 mm", "clearance 9."),
    **{f"profile {name}": (_all(_profiles(*profiles, version=version), *more, TUNED), "track_width", holds, lacks) for name, (profiles, version, more, holds, lacks) in {
        "sound": ([_profile(width=9000000)], 5, [], "9.0000 mm", "-"),
        "without a version": ([_profile(width=9000000)], None, [], "9.0000 mm", "-"),
        "layer twice, small last": ([_twice(9000000, 250000)], 5, [], "", "9."),
        "layer twice, large last": ([_twice(250000, 9000000)], 5, [], "9.0000 mm", "-"),
        "quoted class": ([_profile(width=9000000)], 5, [_patterns(("*", "a'b"))], "", "9."),
        "unrelated quoted class": ([_profile(width=9000000)], 5, [_class("HV", tuning_profile=""), _class("a'b", tuning_profile="")], "9.0000 mm", "-"),
    }.items()},
    "quoted class without a profile": (_all(HV, _class("a'b")), "clearance", "clearance 8.0000 mm", "-"),
    "component rotation 360": (_component(_when("ROTATION", "360")), "clearance", "", "8."),
    "component rotation 0": (_component(_when("ROTATION", "0")), "clearance", "clearance 8.0000 mm", "-"),
    "component rotation dropped": (_component(_when("ROTATION", "99999999999")), "clearance", "clearance 8.0000 mm", "-"),
    "profile without a type": (_all(_profiles(_profile(width=9000000, without="type")), _design(
        rule_severities={"tuning_profile_track_geometries": "error"})), "track_width", "", "9."),
}


@real_kicad
@pytest.mark.parametrize("name", MEASURED)
def test_the_value_kicad_applies(tmp_path: Path, name: str) -> None:
    change, kind, holds, lacks = MEASURED[name]
    board = _with_vias(_base(tmp_path), "through 0.6 0.3", "micro 0.4 0.2")
    dru.save_probed(board, "(version 1)\n", (
        "(rule m (condition \"A.hasComponentClass('MAINS')\") (constraint clearance (min 8mm)))",)) if "component" in name else None
    _edit(board, change)
    found = _named(board, kind)
    assert holds in found and lacks not in found, found


@real_kicad
def test_a_severity_kicad_does_not_know_is_an_error_and_part_of_a_spoke_is_dropped(tmp_path: Path) -> None:
    board = _base(tmp_path)
    _edit(board, _all(HV, _design(rule_severities={"clearance": "ignor"}), _rule("min_resolved_spokes", 8.9)))
    report = kicad_cli.run_drc(board, refill_zones=False, schematic_parity=False)
    assert {v["severity"] for v in report["violations"] if v["type"] == "clearance"} == {"error"}
    assert "min spoke count 8;" in " ".join(v["description"] for v in report["violations"] if v["type"] == "starved_thermal")


@real_kicad
def test_kicad_cli_leaves_the_project_file_as_it_is(tmp_path: Path) -> None:
    """So a leftover stays, and only KiCad's editor writes a project; the gate accepts one with every leftover."""
    board = _base(tmp_path)
    _edit(board, _all(*(_rule(key, value) for key, value in LEFTOVERS.items()), _design(meta={"version": 2})))
    before = board.with_suffix(".kicad_pro").read_bytes()
    kicad_cli.refill_and_save(board, schematic_parity=False)
    assert board.with_suffix(".kicad_pro").read_bytes() == before
    assert rule_files.problem(board, every_value=True) is None
