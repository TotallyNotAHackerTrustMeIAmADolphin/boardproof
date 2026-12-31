"""The readers of the .kicad_pro outside the gate name a value of a wrong JSON type or claim nothing (issue 611).

KiCad says nothing about such a value. The table of types is ``rule_files._FORM`` (issue 576); the edits go through the
write layer on a tmp_path copy.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from boardproof import board_rules, clearance_coverage, kicad_cli, measured_clearance, rule_files, track_bundles, write_layer
from boardproof.toolsets import routing
from tests import _pair_fixture as fx
from tests._kicad_faults import rewrite_bytes
from tests.test_verify_board_project_form import KEYS, WRONG, _projects, _set, real_kicad

RULES = "board.design_settings.rules"
CLASSES = "net_settings.classes"


@pytest.fixture
def board(tmp_path: Path) -> Path:
    """Tracks of VCC (class Mains, 0.6 mm) and GND (Sense) 0.25 mm apart; Default states 0.3 mm."""
    pcb = fx.build_pair_board(tmp_path)
    _set(pcb, f"{CLASSES}.{_index(pcb, 'Mains')}.clearance", 0.6)
    _set(pcb, f"{CLASSES}.{_index(pcb, 'Default')}.clearance", 0.3)
    return pcb


def _project(pcb: Path) -> dict[str, Any]:
    return json.loads(pcb.with_suffix(".kicad_pro").read_text(encoding="utf-8"))


def _index(pcb: Path, name: str) -> int:
    return [c["name"] for c in _project(pcb)["net_settings"]["classes"]].index(name)


def _coverage(pcb: Path) -> dict:
    return clearance_coverage.report_clearance_coverage(pcb, check_loading=False, limit=clearance_coverage.MAX_LIMIT)


def _tracks_mm(report: dict) -> float:
    [item] = [i for i in report["net_pairs"]["items"] if {i["a"], i["b"]} == {"VCC", "GND"}]
    return item["clearance_mm"]


def _target(pcb: Path) -> float | None:
    [bundle] = [b for b in track_bundles.report_track_bundles(pcb)["bundles"] if b["nets"] == ["GND", "VCC"]]
    return bundle["target_pitch_mm"]


def _applied(pcb: Path) -> list[str]:
    """The clearance KiCad names for the two tracks, as its report writes it."""
    found = fx.pair_violations(kicad_cli.run_drc(pcb, refill_zones=False, schematic_parity=False))
    return [v["description"].split("clearance ")[-1].split(" mm")[0] for v in found]


def _named_constraints(pcb: Path) -> dict:
    """The constraints a routing diagnosis of the board names, the same with either backend."""
    read = routing._read_board_constraints(pcb)
    named = routing._diagnose_routing({}, {}, read, None)["board_constraints"]
    assert routing._diagnose_krt_routing({}, {}, read, {}, {}, "board")["board_constraints"] == named
    return named


def _refused(pcb: Path, said: str) -> None:
    """Every reader on a project with a wrong type: named where the tool has a reason, nothing claimed elsewhere."""
    report = _coverage(pcb)
    assert report["status"] == "incomplete" and "class_pairs" not in report and "net_pairs" not in report
    assert pcb.with_suffix(".kicad_pro").name in report["reason"] and said in report["reason"], report["reason"]
    measured = measured_clearance.report_measured_clearances(pcb, [{"a": "Mains", "b": "Sense"}], drc=fx.fake_drc)
    assert measured["status"] == "incomplete" and said in measured["reason"]
    assert _target(pcb) is None
    named = _named_constraints(pcb)  # why there are none, or it reads as a board without constraints
    assert set(named) == {"not_read"} and pcb.with_suffix(".kicad_pro").name in named["not_read"] and said in named["not_read"]


@pytest.mark.parametrize("key", ["", "board", "board.design_settings", RULES, "net_settings", CLASSES, f"{CLASSES}.0"])
@pytest.mark.parametrize("found", WRONG)
def test_a_section_of_the_wrong_type_is_named_and_never_raises(board: Path, key: str, found: str) -> None:
    _set(board, key, WRONG[found])
    said = {"list": "a list", "text": "a text", "number": "a number", "null": "null"}[found]
    if (key, found) == (CLASSES, "list"):
        _refused(board, f"{CLASSES}[0] is a number, not an object")
    else:
        where = key.replace(".0", "[0]") or "its top level"
        _refused(board, f"{where} is {said}, not {'a list' if key == CLASSES else 'an object'}")


@pytest.mark.parametrize(
    "key, value, said",
    [
        (f"{CLASSES}.0.clearance", "0.6", f"{CLASSES}[0].clearance is a text, not a number"),
        (f"{CLASSES}.0.clearance", None, f"{CLASSES}[0].clearance is null, not a number"),
        (f"{CLASSES}.0.clearance", True, f"{CLASSES}[0].clearance is true or false, not a number"),
        (f"{CLASSES}.0.name", 5, f"{CLASSES}[0].name is a number, not a text"),
        (f"{CLASSES}.0.priority", "1", f"{CLASSES}[0].priority is a text, not a whole number"),
        (f"{RULES}.min_clearance", "0.8", f"{RULES}.min_clearance is a text, not a number"),
        ("net_settings.netclass_patterns", [{"netclass": "Mains", "pattern": 5}], "netclass_patterns[0].pattern is a number, not a text"),
        ("net_settings.netclass_assignments", {"VCC": 5}, "netclass_assignments.VCC is a number"),
        ("net_settings.meta.version", "4", "net_settings.meta.version is a text, not a whole number"),
    ],
)
def test_a_value_of_the_wrong_type_is_named(board: Path, key: str, value: Any, said: str) -> None:
    _set(board, key, value)
    _refused(board, said)


@pytest.mark.parametrize("data", [b"", b"{", b'{"board": NaN}', "{}".encode("utf-16")], ids=["empty", "cut off", "NaN", "UTF-16"])
def test_a_file_that_kicad_cannot_read_is_named(board: Path, data: bytes) -> None:
    rewrite_bytes(board.with_suffix(".kicad_pro"), lambda _good: data)
    _refused(board, "is not a readable project file")


def test_the_whole_table_is_asked(board: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every key of the table is judged by the one function, which the readers call: no list of their own."""
    assert KEYS and _coverage(board)["status"] == "complete"
    monkeypatch.setattr(rule_files, "wrong_types", lambda _data: "KEY is a text, not a number")
    _refused(board, "KEY is a text, not a number")


def _broken(data: dict[str, Any], form: str) -> None:
    classes = data["net_settings"]["classes"]
    by_name = {c["name"]: c for c in classes}
    if form == "no net_settings":
        del data["net_settings"]
    elif form == "no classes":
        del data["net_settings"]["classes"]
    elif form == "empty classes":
        classes.clear()
    elif form == "no Default":
        classes.remove(by_name["Default"])
    elif form == "Default without clearance":
        del by_name["Default"]["clearance"]
    elif form == "no name":
        classes.append({"clearance": 0.5})
    elif form == "twice":
        classes.append({**by_name["Mains"], "clearance": 0.1})
    elif form.startswith("version"):  # "version <n or none> <where the members are>"
        _word, version, members = form.split()
        settings = data["net_settings"]
        settings["meta"] = {} if version == "none" else {"version": int(version)}
        if members != "patterns":
            settings["netclass_patterns"] = []
        if members == "nets":
            by_name["Mains"]["nets"], by_name["Sense"]["nets"] = ["VCC"], ["GND"]
        elif members == "assignments":
            settings["netclass_assignments"] = {"VCC": ["Mains"], "GND": ["Sense"]}
        elif members == "both":  # VCC in two classes: Sense ranks first by priority, Mains by its place in the file
            settings["netclass_assignments"] = {"VCC": ["Mains", "Sense"], "GND": ["Sense"]}
            by_name["Mains"]["priority"], by_name["Sense"]["priority"] = 2, 1
            settings["classes"] = [by_name["Default"], by_name["Mains"], by_name["Sense"]]
    elif form.startswith("minimum"):
        data["board"]["design_settings"]["rules"]["min_clearance"] = float(form.split()[1])
    else:
        by_name["Mains"]["clearance"] = float(form.split()[1])


@pytest.mark.parametrize(
    "form, said",
    [
        ("no net_settings", "net_settings.classes is absent or empty"),
        ("no classes", "net_settings.classes is absent or empty"),
        ("empty classes", "net_settings.classes is absent or empty"),
        ("no Default", "there is no class 'Default'"),
        ("Default without clearance", "the class 'Default' states no clearance"),
        ("no name", "has no name"),
        ("twice", "the class 'Mains' is defined 2 times"),
        ("Mains 500.1", "the class 'Mains' states a clearance of 500.1 mm, outside 0 to 500"),
        ("Mains -0.1", "the class 'Mains' states a clearance of -0.1 mm"),
        ("minimum 25.1", "min_clearance is 25.1 mm, outside 0 to 25"),
        ("minimum -1", "min_clearance is -1.0 mm"),
        *[(f"version {n} {members}", f"net_settings.meta.version is {n}") for n in (-1, 0, 1, 2, 7) for members in ("nets", "patterns")],
        *[(f"version none {members}", "net_settings.meta.version is absent") for members in ("nets", "patterns", "assignments", "both")],
        *[(f"version {n} {members}", f"net_settings.meta.version is {n}") for n in (-1, 7) for members in ("assignments", "both")],
    ],
)
def test_a_clearance_that_kicad_does_not_apply_as_written_is_named(board: Path, form: str, said: str) -> None:
    data = _project(board)
    _broken(data, form)
    write_layer.save_project(data, board.with_suffix(".kicad_pro"))
    report = _coverage(board)
    assert report["status"] == "incomplete" and "class_pairs" not in report and "net_pairs" not in report
    assert board.with_suffix(".kicad_pro").name in report["reason"] and said in report["reason"], report["reason"]
    assert _target(board) is None


@pytest.mark.parametrize("form, applied", [("Mains 0", 0.3), ("Mains 500", 500.0), ("minimum 25", 25.0), ("inherits", 0.3), ("no minimum", 0.6)])
def test_the_values_kicad_does_apply_are_still_resolved(board: Path, form: str, applied: float) -> None:
    data = _project(board)
    [sense] = [c for c in data["net_settings"]["classes"] if c["name"] == "Sense"]
    sense["clearance"] = 0.3 if form == "Mains 0" else 0.2
    if form == "inherits":
        del next(c for c in data["net_settings"]["classes"] if c["name"] == "Mains")["clearance"]
    elif form == "no minimum":
        data["board"]["design_settings"]["rules"].pop("min_clearance", None)
    else:
        _broken(data, form)
    write_layer.save_project(data, board.with_suffix(".kicad_pro"))
    report = _coverage(board)
    assert report["status"] == "complete" and _tracks_mm(report) == applied


@pytest.mark.parametrize("version", [0, 1, 2])
def test_assignments_alone_are_resolved_with_an_old_version(board: Path, version: int) -> None:
    data = _project(board)
    _broken(data, f"version {version} assignments")
    write_layer.save_project(data, board.with_suffix(".kicad_pro"))
    report = _coverage(board)
    assert report["status"] == "complete" and _tracks_mm(report) == 0.6


def test_the_texts_name_the_old_versions_only_with_nets_or_patterns() -> None:
    root = Path(__file__).parents[1]
    for file in ("src/boardproof/toolsets/verification.py", ".claude/skills/kicad-verification/clearance.md"):
        text = " ".join((root / file).read_text(encoding="utf-8").replace("`", "").split())
        assert "absent, negative or above 6, or is 0 to 2 with members in nets or netclass_patterns" in text, file


def test_a_sound_project_keeps_its_answers(board: Path) -> None:
    report = _coverage(board)
    assert report["status"] == "complete" and _tracks_mm(report) == 0.6
    assert _target(board) == 0.85
    assert routing._read_board_constraints(board) == _project(board)["board"]["design_settings"]["rules"] != {}
    assert _named_constraints(board) and "not_read" not in _named_constraints(board)
    board.with_suffix(".kicad_pro").unlink()
    assert _named_constraints(board) == {"not_read": f"there is no {board.with_suffix('.kicad_pro').name}"}


def test_every_project_of_the_tests_and_of_kicads_install_is_read_as_before() -> None:
    projects = _projects()
    assert len(projects) > 20
    for path in projects:
        assert rule_files.load_typed(path) == (board_rules._read_project(path), None), path


def test_a_refusing_tool_asks_for_the_default_class_only(board: Path) -> None:
    """``every_value`` is for the gate: the zone fill, the export and the routers do not refuse for another value's type."""
    _set(board, f"{RULES}.min_clearance", "0.8")
    assert rule_files.refusal(board, "autorouting") is None and rule_files.problem(board) is None
    assert "min_clearance is a text" in rule_files.problem(board, every_value=True)


@real_kicad
def test_kicad_applies_another_clearance_than_the_project_states(board: Path) -> None:
    """Why no value is reported: a text clearance is not in force, and a class name that is a number takes the
    sound Default clearance after it away."""
    assert _applied(board) == ["0.6000"]
    _set(board, f"{CLASSES}.{_index(board, 'Mains')}.clearance", "0.6")
    assert _applied(board) == ["0.3000"]
    assert _coverage(board)["status"] == "incomplete"


@real_kicad
@pytest.mark.parametrize("form, applied", [("twice", []), ("Mains 1000", ["500.0000"]), ("Mains 3000", []),
                                           ("Mains 500", ["500.0000"]), ("minimum 25", ["25.0000"]), ("minimum 26", ["0.6000"])])
def test_what_kicad_applies_of_a_doubled_or_large_clearance(board: Path, form: str, applied: list[str]) -> None:
    """The limits of ``rule_files.unsure_clearances``. The tracks are 0.25 mm apart, so 0.2 mm shows no finding."""
    data = _project(board)
    _broken(data, form)
    write_layer.save_project(data, board.with_suffix(".kicad_pro"))
    assert _applied(board) == applied


@real_kicad
@pytest.mark.parametrize(
    "version, applied, resolved",
    [
        ("2", {"nets": "0.6000", "patterns": "0.3000", "assignments": "0.6000", "both": "0.6000"}, {"assignments", "both"}),
        ("3", {"nets": "0.3000", "patterns": "0.6000", "assignments": "0.6000", "both": "0.6000"}, {"nets", "patterns", "assignments", "both"}),
        ("4", {"nets": "0.3000", "patterns": "0.6000", "both": "0.2000"}, {"nets", "patterns", "both"}),
        ("6", {"nets": "0.3000", "patterns": "0.6000", "both": "0.2000"}, {"nets", "patterns", "both"}),
        ("none", {"nets": "0.3000", "patterns": "0.6000", "both": "0.2000"}, set()),
    ],
)
def test_where_kicad_reads_the_members_and_the_order_of_the_classes(tmp_path: Path, version: str, applied: dict, resolved: set) -> None:
    """0.6 mm is Mains, 0.3 Default, 0.2 Sense. Where the report is complete it shows what KiCad applied (tracks 0.05 mm apart)."""
    pcb = fx.build_pair_board(tmp_path)
    root = write_layer.load(pcb)
    [second] = [s for s in root.find_children("segment") if s.find("uuid").values[0] == f"{fx.TRACK_UUID_PREFIX}-0000-4000-8000-000000000001"]
    for end in ("start", "end"):
        write_layer.set_number(second.find(end), 1, 88.3)
    write_layer.save(root, pcb)
    sound = _project(pcb)
    for cls in sound["net_settings"]["classes"]:
        cls["clearance"] = {"Mains": 0.6, "Default": 0.3, "Sense": 0.2}[cls["name"]]
    for members, value in applied.items():
        data = json.loads(json.dumps(sound))
        _broken(data, f"version {version} {members}")
        write_layer.save_project(data, pcb.with_suffix(".kicad_pro"))
        assert _applied(pcb) == [value], members
        report = _coverage(pcb)
        assert report["status"] == ("complete" if members in resolved else "incomplete"), members
        assert members not in resolved or f"{_tracks_mm(report):.4f}" == value, members


@real_kicad
def test_kicad_does_not_apply_a_default_class_after_a_class_with_a_number_as_name(board: Path) -> None:
    data = _project(board)
    [default] = [c for c in data["net_settings"]["classes"] if c["name"] == "Default"]
    default["clearance"] = 0.6
    data["net_settings"]["classes"] = [default]
    write_layer.save_project(data, board.with_suffix(".kicad_pro"))
    assert _applied(board) == ["0.6000"] and _tracks_mm(_coverage(board)) == 0.6
    data["net_settings"]["classes"] = [{"name": 5}, default]
    write_layer.save_project(data, board.with_suffix(".kicad_pro"))
    assert _applied(board) != ["0.6000"]
    _refused(board, f"{CLASSES}[0].name is a number, not a text")
