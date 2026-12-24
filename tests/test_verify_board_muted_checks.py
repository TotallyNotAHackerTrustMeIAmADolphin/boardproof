"""A copper check that is switched off or lowered never gives a PASS (issue 591).

Every claim about KiCad runs the real kicad-cli on a tmp_path copy of a fixture. The .kicad_pro edits go through json;
the .kicad_dru texts are the tolerated hand-written KiCad file in tests (P2).
"""

from __future__ import annotations

import json
import shutil
from collections import Counter
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp, parse_string

from boardproof import dru as dru_file
from boardproof import kicad_cli, muted_checks, write_layer
from boardproof.verify_board import _Progress, _short_run, _short_run_needed, pin_baseline_file, shape_for_display, snapshot_rules, verify_board
from tests._fixture_copy import copy_fixture
from tests._kicad_faults import rewrite_bytes
from tests.test_verify_board import GOLDEN_PCB, _FakeDrc, _report, _write_board_dir

pytestmark = pytest.mark.usefixtures("empty_kicad_config")  # issue 623

FIXTURES = Path(__file__).parent / "fixtures"
FOUR = ("shorting_items", "clearance", "tracks_crossing", "hole_clearance")
real_kicad = pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="kicad-cli not installed")


def _rule(body: str) -> str:
    return f'(version 1)\n(rule "mute" {body})\n'


def _edit_project(board: Path, severities: dict | None = None, *, class_clearance: object = None, minimum: object = None) -> None:
    path = board.with_suffix(".kicad_pro")
    data = json.loads(path.read_text(encoding="utf-8"))
    design = data["board"]["design_settings"]
    if severities is not None:
        design["rule_severities"] = severities
    if class_clearance is not None:
        for item in data["net_settings"]["classes"]:
            item["clearance"] = class_clearance
    if minimum is not None:
        design.setdefault("rules", {})["min_clearance"] = minimum
    path.write_text(json.dumps(data), encoding="utf-8")


def _board(tmp_path: Path, name: str, severities: dict | None = None, *, dru: str | None = None,
           cut: tuple[str, str] | None = None, refill: bool = True, **project: object) -> Path:
    folder = name if name == "verify_pass_base" else "verify_b2_b3"
    copy_fixture(FIXTURES / folder, tmp_path / "board")
    board = tmp_path / "board" / f"{name}.kicad_pcb"
    _edit_project(board, severities, **project)
    if dru is not None:
        board.with_suffix(".kicad_dru").write_text(dru, encoding="utf-8")
    if cut is not None:  # the first (segment or via) of that net
        root = write_layer.load(board)
        root.remove(next(s for s in root.find_children(cut[0]) if s.find_children("net")[0].get_string(0) == cut[1]))
        write_layer.save(root, board)
    if refill and (cut is not None or dru is not None or project):
        kicad_cli.refill_and_save(board)  # the stored fill follows the edit, so only the muted check is left
    return board


def _gate(board: Path) -> dict:
    """Muted before the pin: the baseline sees no change."""
    pinned = pin_baseline_file(board)["baseline_path"]
    return verify_board(board, parity="not_applicable", parity_reason="fixture", baseline_path=pinned)


def _kinds(entries: list[dict]) -> set[str]:
    return {entry["type"] for entry in entries}


# --- the table of issue 591, real kicad-cli ------------------------------------------------------


@real_kicad
def test_an_open_net_with_its_check_ignored_is_not_a_pass(tmp_path: Path) -> None:
    result = _gate(_board(tmp_path, "verify_pass_base", {"unconnected_items": "ignore"}, cut=("segment", "LED_ANODE")))

    assert result["verdict"] == "INCOMPLETE"
    assert result["unconnected"] == []  # KiCad does not say it: only the reason does
    assert any("unconnected_items is set to ignore" in reason for reason in result["incomplete_reasons"])


@real_kicad
@pytest.mark.parametrize("severity", [None, "warning"])
def test_an_open_net_kicad_lists_fails(tmp_path: Path, severity: str | None) -> None:
    muted = {"unconnected_items": severity} if severity else None
    result = _gate(_board(tmp_path, "verify_pass_base", muted, cut=("segment", "LED_ANODE")))

    assert result["verdict"] == "FAIL"
    assert [item["net"] for item in result["unconnected"]] == ["LED_ANODE"]
    assert bool(result["incomplete_reasons"]) is (severity is not None)


@real_kicad
def test_a_short_with_the_four_checks_ignored_is_not_a_pass(tmp_path: Path) -> None:
    result = _gate(_board(tmp_path, "b3_short", dict.fromkeys(FOUR, "ignore")))

    assert result["verdict"] == "INCOMPLETE"
    for check in FOUR:
        assert any(f"{check} is set to ignore" in reason for reason in result["incomplete_reasons"]), check


@real_kicad
def test_a_short_with_the_four_checks_at_warning_is_a_listed_violation(tmp_path: Path) -> None:
    result = _gate(_board(tmp_path, "b3_short", dict.fromkeys(FOUR, "warning")))

    assert result["verdict"] == "FAIL"
    shown = {v["type"]: v["severity"] for v in result["violations"]}
    assert shown == dict.fromkeys(("shorting_items", "tracks_crossing", "hole_clearance"), "warning")
    assert not _kinds(result["warnings"]) & set(FOUR)
    for check in FOUR:
        assert any(f"{check} is set to warning" in reason for reason in result["incomplete_reasons"]), check


@real_kicad
@pytest.mark.parametrize(
    "severity, verdict, found", [("ignore", "INCOMPLETE", 0), ("warning", "FAIL", 2), ("error", "FAIL", 2)]
)
def test_a_clearance_error_under_a_rule_with_a_severity(tmp_path: Path, severity: str, verdict: str, found: int) -> None:
    dru = _rule(f"(severity {severity}) (constraint clearance (min 0.2mm))")
    result = _gate(_board(tmp_path, "b2_clearance", dru=dru))

    assert result["verdict"] == verdict
    assert Counter(v["type"] for v in result["violations"])["clearance"] == found
    assert "clearance" not in _kinds(result["warnings"])
    named = [r for r in result["incomplete_reasons"] if 'rule "mute"' in r and f"severity {severity}" in r]
    assert bool(named) is (severity != "error")


ZERO, SOME = "(rule zero {} (constraint clearance (min 0mm)))", "(rule some {} (constraint clearance (min 0.2mm)))"
RUN = "DRC for shorts at any clearance and for a .kicad_dru that KiCad ignores"


def _crossing(tmp_path: Path, *rules: str, classes: list[tuple[str, object]] = (), pattern: str = "", minimum: object = 0,
              last_line_open: bool = False, board_class: bool = False, touch: bool = False) -> Path:
    """b3_short without its via: the VCC track crosses the GND track (``touch``: its end only touches it)."""
    board = _board(tmp_path, "b3_short", dru="\n".join(["(version 1)", *rules, *([] if last_line_open else [""])]) if rules else None, minimum=minimum, refill=False)
    path = board.with_suffix(".kicad_pro")
    data = json.loads(path.read_text(encoding="utf-8"))
    settings = data["net_settings"]
    default = settings["classes"][0]
    for name, clearance in classes:
        if name == "Default":
            default["clearance"] = clearance
        else:
            settings["classes"].append({**default, "name": name, "clearance": clearance, "priority": 0})
    if pattern:
        settings["netclass_patterns"] = [{"netclass": "X", "pattern": pattern}]
    path.write_text(json.dumps(data), encoding="utf-8")
    root = write_layer.load(board)
    root.remove(root.find_children("via")[0])
    if touch:
        ends = [s.find_children("end")[0] for s in root.find_children("segment")]
        (end,) = [e for e in ends if (e.get_float(0), e.get_float(1)) == (143.0, 88.77)]
        write_layer.set_number(end, 1, 88.52)  # half of each 0.25 mm track lies between the two centre lines
    if board_class:
        values = "(trace_width 0.25) (via_dia 0.6) (via_drill 0.3) (uvia_dia 0.3) (uvia_drill 0.1)"
        root.append(parse_string(f'(net_class "Default" "" (clearance 0) {values} (add_net "VCC") (add_net "GND"))'))
    write_layer.save(root, board)
    kicad_cli.refill_and_save(board)
    if board_class:  # KiCad drops the old section when it saves; the stored fill stays the one of the refill
        root = write_layer.load(board)
        root.append(parse_string(f'(net_class "Default" "" (clearance 0) {values} (add_net "VCC") (add_net "GND"))'))
        write_layer.save(root, board)
    return board


HIDDEN = {  # each hides the short from KiCad's own runs
    "rule": {"rules": [ZERO.format("")]},
    "rule against the board minimum": {"rules": [ZERO.format("")], "minimum": 0.1},
    "rule on one layer": {"rules": [ZERO.format("(layer F.Cu)")]},
    "class": {"classes": [("Default", 0)]},
    "or binds tighter than and": {"rules": [ZERO.format(""), SOME.format(
        "(condition \"A.NetName != 'NONE' || A.NetName != 'NONE' && A.NetName == 'NONE'\")")]},
    "not binds tighter than ==": {"rules": [ZERO.format(""), SOME.format("(condition \"!A.NetName == 'OTHER'\")")]},
    "escape": {"rules": [ZERO.format("(condition \"A.NetName == '\\x56CC'\")")]},
    "lone CR in a comment": {"rules": [ZERO.format(""), "# note\r" + SOME.format("")]},
    "lone CR at the end": {"rules": [ZERO.format(""), "# end\r"], "last_line_open": True},
    "class in the board file": {"board_class": True},
    "class beyond KiCad's range": {"classes": [("X", 2200)], "pattern": "*"},
    "two classes of one name": {"classes": [("X", 0.2), ("X", 0)], "pattern": "*"},
    "touching copper": {"classes": [("Default", 0.0004)], "touch": True},
}


@real_kicad
@pytest.mark.parametrize("how", HIDDEN.values(), ids=HIDDEN.keys())
def test_a_short_that_a_clearance_near_zero_hides_is_found(tmp_path: Path, how: dict) -> None:
    how = dict(how)
    board = _crossing(tmp_path, *how.pop("rules", []), **how)
    shorts = {"shorting_items", "tracks_crossing"}
    assert not _kinds(kicad_cli.run_drc(board, refill_zones=True)["violations"]) & shorts  # KiCad does not say it
    result = _gate(board)
    assert result["verdict"] == "FAIL"
    found = [v for v in result["violations"] if v["type"] in shorts]
    assert found and all(v["short_run_only"] for v in found)


def _local_clearances(root: SExp, holder: str, value: float) -> None:
    for footprint in root.find_children("footprint"):
        for node in [footprint] if holder == "footprint" else footprint.find_children("pad"):
            node.append(parse_string(f"(clearance {value})"))


def _poured_up_to_the_pads(tmp_path: Path, holder: str) -> Path:
    """KiCad pours the GND zone to 0.0006 mm from the pads of the other nets and reports nothing."""
    board = _board(tmp_path, "verify_pass_base")
    root = write_layer.load(board)
    _local_clearances(root, holder, 0.0001)
    write_layer.save(root, board)
    kicad_cli.refill_and_save(board)
    return board


@real_kicad
def test_a_comment_line_in_the_board_file_is_not_certified(tmp_path: Path) -> None:
    """KiCad skips the line and reads the clearance around it."""
    board = _poured_up_to_the_pads(tmp_path, "pad")
    rewrite_bytes(board, lambda data: data.replace(b"(clearance 0.0001)", b"(clearance\n# c\n0.0001)"))
    assert b"# c" in board.read_bytes()
    assert not _kinds(kicad_cli.run_drc(board)["violations"]) & {"shorting_items", "clearance"}
    result = _gate(board)
    assert result["verdict"] == "INCOMPLETE"
    assert any("the board file has a comment line" in reason for reason in result["incomplete_reasons"])


@real_kicad
@pytest.mark.parametrize("holder", ["pad", "footprint"])
@pytest.mark.parametrize("dru", [None, "(version 1)\n(rule a (constraint clearance (min 0.2mm)))\n"], ids=["plain project", "custom rule"])
def test_a_track_that_touches_a_pad_with_a_tiny_local_clearance_fails(tmp_path: Path, holder: str, dru: str | None) -> None:
    board = _board(tmp_path, "verify_pass_base", dru=dru, refill=False)
    root = write_layer.load(board)
    _local_clearances(root, holder, 0.0004)
    # Pad 1 (VCC) of R1 ends at y = 86.15; half of the 0.25 mm GND track lies above its centre line.
    root.append(parse_string('(segment (start 147.2 86.275) (end 147.8 86.275) (width 0.25) (layer "F.Cu") (net "GND"))'))
    write_layer.save(root, board)
    kicad_cli.refill_and_save(board)

    result = _gate(board)
    assert result["verdict"] == "FAIL"
    assert any({"Track [GND]", "Pad 1 [VCC]"} <= {item["description"][:11] for item in v["items"]} for v in result["violations"])
    assert all(v["short_run_only"] for v in result["violations"])


@real_kicad
@pytest.mark.parametrize("holder", ["pad", "footprint"])
def test_a_zone_poured_up_to_a_pad_with_a_tiny_local_clearance_fails(tmp_path: Path, holder: str) -> None:
    result = _gate(_poured_up_to_the_pads(tmp_path, holder))
    assert result["verdict"] == "FAIL"
    assert any("Zone [GND]" in item["description"] for v in result["violations"] for item in v["items"])


@real_kicad
@pytest.mark.parametrize("gap_nm, found", [(9_000, True), (11_000, False)])
def test_the_stated_limit_is_the_one_the_run_has(tmp_path: Path, gap_nm: int, found: bool) -> None:
    board = _board(tmp_path, "verify_pass_base")
    root = write_layer.load(board)
    y = (85_500_000 + 250_000 + gap_nm) / 1e6  # below the 0.25 mm wide VCC track at y = 85.5
    root.append(parse_string(f'(segment (start 143 {y}) (end 145 {y}) (width 0.25) (layer "F.Cu") (net "GND"))'))
    write_layer.save(root, board)
    report = _short_run(board, None, _Progress(None), kicad_cli.run_drc)["report"]
    pairs = [{item["description"][:11] for item in v["items"]} for v in report["violations"] if muted_checks.is_short(v)]
    assert ({"Track [GND]", "Track [VCC]"} in pairs) is found


@real_kicad
def test_a_short_kicad_reports_itself_is_not_said_to_come_from_the_extra_run(tmp_path: Path) -> None:
    result = _gate(_board(tmp_path, "b3_short", dru="(version 1)\n(rule a (constraint clearance (min 0.2mm)))\n"))
    assert "shorting_items" in _kinds(result["violations"])
    assert not any("short_run_only" in v for v in result["violations"] if v["type"] in FOUR)


@real_kicad
def test_a_zone_filled_up_to_another_net_fails(tmp_path: Path) -> None:
    """With a clearance of zero KiCad pours the GND zone to 0.0005 mm from the other nets and reports nothing."""
    result = _gate(_board(tmp_path, "verify_pass_base", dru=_rule("(constraint clearance (min 0mm))")))
    assert result["verdict"] == "FAIL"
    assert {(v["type"], v["short_run_only"]) for v in result["violations"]} == {("clearance", True)}
    assert any("Zone [GND]" in item["description"] for v in result["violations"] for item in v["items"])


@real_kicad
def test_a_clearance_of_zero_without_a_short_passes_and_is_named(tmp_path: Path) -> None:
    pair = "(condition \"A.NetName == 'VCC' && B.NetName == 'LED_ANODE'\")"
    result = _gate(_board(tmp_path, "verify_pass_base", dru=_rule(f"{pair} (constraint clearance (min 0mm))")))
    assert (result["verdict"], result["incomplete_reasons"]) == ("PASS", [])
    assert any('a clearance below 0.01 mm is set by rule "mute"' in note for note in result["notes"])
    assert [run["kind"] for run in result["progress"]["runs"]].count(RUN) == 1


@real_kicad
def test_a_project_with_plain_clearances_gets_no_extra_run(tmp_path: Path) -> None:
    result = _gate(_board(tmp_path, "verify_pass_base"))
    assert result["verdict"] == "PASS"
    kinds = [run["kind"] for run in result["progress"]["runs"]]
    assert RUN not in kinds and len(kinds) == result["progress"]["planned_runs"]


WIDE = "(rule wide (constraint clearance (min 5mm)))"  # 25 clearance errors on verify_pass_base


@real_kicad
@pytest.mark.parametrize("defect", ["(rule b (constraint clearance (min 5)))",
                                    "(rule b (condition \"A.nofunc('x')\") (constraint clearance (min 1mm)))"],
                         ids=["boardproof sees it", "only KiCad sees it"])
def test_a_rules_file_kicad_ignores_is_not_a_pass(tmp_path: Path, defect: str) -> None:
    board = _board(tmp_path, "verify_pass_base", dru=f"(version 1)\n{WIDE}\n{defect}\n")
    result = _gate(board)

    assert result["violations"] == []  # the rule "wide" is gone too, and KiCad does not say so
    assert result["verdict"] == "INCOMPLETE"
    assert any("KiCad ignores the whole .kicad_dru" in reason for reason in result["incomplete_reasons"])


@real_kicad
def test_a_rules_file_kicad_reads_is_checked_with_one_more_run(tmp_path: Path) -> None:
    board = _board(tmp_path, "verify_pass_base", dru=f"(version 1)\n{WIDE}\n")
    result = _gate(board)

    assert (result["verdict"], result["incomplete_reasons"]) == ("FAIL", [])
    assert Counter(v["type"] for v in result["violations"])["clearance"] == 25
    kinds = [run["kind"] for run in result["progress"]["runs"]]
    assert kinds.count(RUN) == 1
    assert len(kinds) == result["progress"]["planned_runs"]


@real_kicad
def test_the_probe_is_not_blamed_on_the_file_when_the_project_mutes_the_probe(tmp_path: Path) -> None:
    muted = {"track_width": "ignore", "drill_out_of_range": "ignore"}
    result = _gate(_board(tmp_path, "verify_pass_base", muted, dru=f"(version 1)\n{WIDE}\n"))
    assert not any("KiCad ignores the whole" in reason for reason in result["incomplete_reasons"])
    assert any("(the project ignores drill_out_of_range and track_width)" in reason for reason in result["incomplete_reasons"])


@real_kicad
def test_the_other_checks_may_be_lowered_and_are_named(tmp_path: Path) -> None:
    dru = _rule("(severity ignore) (constraint silk_clearance (min 0.2mm))")
    severities = {"silk_overlap": "ignore", "courtyards_overlap": "warning", "missing_courtyard": "ignore", "clearance": "error"}
    result = _gate(_board(tmp_path, "verify_pass_base", severities, dru=dru))

    assert (result["verdict"], result["incomplete_reasons"]) == ("PASS", [])
    assert result["lowered_checks"] == [
        {"check": "courtyards_overlap", "severity": "warning", "kicad_default": "error", "set_by": "project"},
        {"check": "silk_overlap", "severity": "ignore", "kicad_default": "warning", "set_by": "project"},
        {"check": "silk_clearance", "severity": "ignore", "kicad_default": None, "set_by": 'rule "mute"'},
    ]
    short = shape_for_display(result, detail=False)
    assert list(short)[:4] == ["verdict", "incomplete_reasons", "notes", "lowered_checks"]
    assert any("silk_overlap ignore" in note and "courtyards_overlap warning" in note for note in short["notes"])


@real_kicad
def test_the_gate_asks_kicad_cli_for_schematic_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    """The audit (issue 589): with parity switched off inside the gate every gate test stayed green."""
    commands: list[list[str]] = []
    real = kicad_cli._run

    def spy(args: list[str], timeout: float | None = None):
        commands.append(args)
        return real(args, timeout)

    monkeypatch.setattr(kicad_cli, "_run", spy)
    result = verify_board(GOLDEN_PCB, parity="required")

    refilled = [args for args in commands if args[:2] == ["pcb", "drc"] and "--refill-zones" in args]
    assert len(refilled) == result["runs"] == 3
    assert all("--schematic-parity" in args for args in refilled)
    # What only the parity check reports, from the real tool: it reached the answer.
    assert "footprint_symbol_mismatch" in _kinds(result["warnings"])


# --- the list of checks against KiCad's own ------------------------------------------------------


@real_kicad
def test_the_list_holds_exactly_the_checks_kicad_knows(tmp_path: Path) -> None:
    """All of them set to ignore come back as ignored: a check KiCad adds or drops turns this red."""
    everything = [*muted_checks.KICAD_DEFAULTS, "via_diameter", "assertion_failure"]
    board = _board(tmp_path, "verify_pass_base", dict.fromkeys(everything, "ignore"))
    ignored = [c["key"] for c in kicad_cli.run_drc(board)["ignored_checks"]]
    # The project cannot lower via_diameter and assertion_failure; only a rule can.
    assert sorted(ignored) == sorted(muted_checks.KICAD_DEFAULTS)


def test_the_defaults_are_the_ones_kicad_wrote() -> None:
    """The golden board's project was saved by KiCad with its default severities."""
    data = json.loads(GOLDEN_PCB.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    assert data["board"]["design_settings"]["rule_severities"] == muted_checks.KICAD_DEFAULTS


def test_every_check_is_either_a_copper_check_or_left_out_with_a_reason() -> None:
    copper, left_out = muted_checks.COPPER_CHECKS, muted_checks.LEFT_OUT
    assert not copper & left_out.keys()
    assert copper | left_out.keys() == muted_checks.KICAD_DEFAULTS.keys() | {"via_diameter", "assertion_failure"}
    assert all(left_out.values())
    assert {"unconnected_items", *FOUR} <= copper


# --- each condition alone (canned reports in the shape of the real one) --------------------------


def _ignored(*checks: str) -> list[dict]:
    return [{"key": check, "description": check} for check in checks]


NO_SCHEMATIC = {"parity": "not_applicable", "parity_reason": "canned reports"}


def _canned_board(tmp_path: Path) -> Path:
    """The golden board without its schematic, so that no kicad-cli call is left."""
    board = _write_board_dir(tmp_path)
    board.with_suffix(".kicad_sch").unlink()
    return board


def _grade(board: Path, *reports: dict) -> dict:
    """The gate on canned reports, pinned with the board as it is."""
    reports = reports or (_report(),)
    pinned = snapshot_rules(board, drc=_FakeDrc(reports[0]))
    return verify_board(board, **NO_SCHEMATIC, baseline=pinned, drc=_FakeDrc(*reports))


@real_kicad
def test_the_canned_report_has_the_shape_of_the_real_one(tmp_path: Path) -> None:
    board = _board(tmp_path, "b3_short", {"clearance": "ignore", "shorting_items": "warning"})
    real = kicad_cli.run_drc(board, schematic_parity=True)
    assert _report().keys() <= real.keys()
    assert {"key", "description"} == set(real["ignored_checks"][0]) == set(_ignored("clearance")[0])
    finding = next(v for v in real["violations"] if v["type"] == "shorting_items")
    assert finding["severity"] == "warning" and {"items", "description"} <= finding.keys()


@pytest.mark.parametrize("severity", ["ignore", "warning"])
@pytest.mark.parametrize("check", sorted(muted_checks.COPPER_CHECKS & muted_checks.KICAD_DEFAULTS.keys()))
def test_each_copper_check_below_error_is_incomplete_and_named(tmp_path: Path, check: str, severity: str) -> None:
    board = _canned_board(tmp_path)
    _edit_project(board, {check: severity})
    result = _grade(board, {**_report(), "ignored_checks": _ignored(check) if severity == "ignore" else []})

    assert result["verdict"] == "INCOMPLETE"
    assert any(f"{check} is set to {severity}" in reason for reason in result["incomplete_reasons"])
    assert [entry["check"] for entry in result["lowered_checks"]] == [check]


@pytest.mark.parametrize("check", sorted(muted_checks.LEFT_OUT.keys() & muted_checks.KICAD_DEFAULTS.keys()))
def test_each_check_left_out_keeps_the_pass(tmp_path: Path, check: str) -> None:
    board = _canned_board(tmp_path)
    _edit_project(board, {check: "ignore"})
    result = _grade(board, {**_report(), "ignored_checks": _ignored(check)})

    assert result["verdict"] == "PASS", result["incomplete_reasons"]
    named = [entry["check"] for entry in result["lowered_checks"]]
    assert named == ([check] if muted_checks.KICAD_DEFAULTS[check] != "ignore" else [])


@pytest.mark.parametrize("which", [0, 1, 2])
def test_a_check_only_one_run_reports_as_ignored_counts(tmp_path: Path, which: int) -> None:
    """KiCad's own list decides, not the key in the project file, and in every run."""
    board = _canned_board(tmp_path)
    reports = [_report() for _ in range(3)]
    reports[which] = {**_report(), "ignored_checks": _ignored("clearance")}
    result = _grade(board, *reports)
    assert result["verdict"] == "INCOMPLETE"
    assert any("clearance is set to ignore" in reason for reason in result["incomplete_reasons"])


def test_an_ignored_check_boardproof_does_not_know_is_incomplete(tmp_path: Path) -> None:
    result = _grade(_canned_board(tmp_path), {**_report(), "ignored_checks": _ignored("a_check_of_a_later_kicad")})
    assert result["verdict"] == "INCOMPLETE"
    assert any("a_check_of_a_later_kicad" in reason for reason in result["incomplete_reasons"])


def test_a_report_without_the_ignored_checks_is_incomplete(tmp_path: Path) -> None:
    board = _canned_board(tmp_path)
    report = {key: value for key, value in _report().items() if key != "ignored_checks"}
    result = _grade(board, report)
    assert result["verdict"] == "INCOMPLETE"
    assert any("ignored_checks" in reason for reason in result["incomplete_reasons"])


@pytest.mark.parametrize("check", sorted(muted_checks.COPPER_CHECKS - {"unconnected_items"}))
def test_a_copper_finding_at_warning_is_a_violation(tmp_path: Path, check: str) -> None:
    finding = {"type": check, "severity": "warning", "description": check, "items": []}
    result = _grade(_canned_board(tmp_path), {**_report(violations=[finding])})
    assert result["verdict"] == "FAIL"
    assert [(v["type"], v["severity"]) for v in result["violations"]] == [(check, "warning")]
    assert result["warnings"] == []


@pytest.mark.parametrize("text", ['(rule "m" (severity ignore) (constraint {kind} (min 0.2mm)))',
                                  '(rule "m" (constraint {kind} (min 0.2mm)) (severity warning))'])
@pytest.mark.parametrize("kind, passes", [
    *((kind, False) for kind in ("clearance", "creepage", "hole_clearance", "edge_clearance", "track_width", "annular_width",
                                 "via_diameter", "hole_size", "physical_clearance", "physical_hole_clearance", "diff_pair_gap",
                                 "a_kind_of_a_later_kicad")),
    *((kind, True) for kind in sorted(muted_checks.OTHER_CONSTRAINTS)),
])
def test_a_rule_severity_blocks_by_its_constraint(tmp_path: Path, text: str, kind: str, passes: bool) -> None:
    board = _canned_board(tmp_path)
    limit = {"assertion": '"A.Width > 1mm"', "via_dangling": "(max 1)"}.get(kind, "(min 0.2mm)")  # what KiCad loads (issue 571)
    text = text.replace("{kind}", kind).replace("(min 0.2mm)", limit)
    board.with_suffix(".kicad_dru").write_text(f"(version 1)\n{text}\n", encoding="utf-8")
    result = _grade(board)
    assert result["verdict"] == ("PASS" if passes else "INCOMPLETE"), result["incomplete_reasons"]
    assert [entry["set_by"] for entry in result["lowered_checks"]] == ['rule "m"']
    assert any('rule "m"' in reason for reason in result["incomplete_reasons"]) is not passes


@pytest.mark.parametrize(
    "rules, variables, reason",
    [
        ('(rule m (constraint silk_clearance (min 0.2mm)) (constraint clearance (min 0.2mm)) (severity ignore))', {}, "rule m"),
        ('(rule m (severity error) (severity ignore) (constraint clearance (min 0.2mm)))', {}, "rule m"),
        ('(rule m (severity ignore) (severity error) (constraint clearance (min 0.2mm)))', {}, "rule m"),
        ('(rule m (severity ignore) (constraint disallow track))', {}, "rule m"),
        ('(rule m (severity ${S}) (constraint clearance (min 0.2mm)))', {"S": "ignore"}, "rule m"),
        ('(rule m ${S} (constraint clearance (min 0.2mm)))', {"S": "(severity ignore)"}, "rule m"),
        ('(rule m (severity Ignore) (constraint clearance (min 0.2mm)))', {}, "may ignore the whole .kicad_dru"),
        ('(rule m (constraint clearance (min 0.2)))', {}, "may ignore the whole .kicad_dru"),
        ('(rule m (constraint clearance (min 0.2mm))', {}, "may ignore the whole .kicad_dru"),
        ('(rule m (constraint clearance (min ${T})))', {}, "variable"),
    ],
)
def test_a_rules_file_that_can_mute_a_copper_check_is_incomplete(tmp_path: Path, rules: str, variables: dict, reason: str) -> None:
    reasons = muted_checks.rules_file(f"(version 1)\n{rules}\n", variables)[1]
    assert any(reason in found for found in reasons), reasons


@pytest.mark.parametrize(
    "rules, variables",
    [
        ("# (rule m (severity ignore) (constraint clearance (min 0mm)))", {}),
        ('(rule m (condition "A.Name == \'(severity ignore)\'") (constraint clearance (min 0.2mm)))', {}),
        ("(rule m (severity error) (constraint clearance (min 0.2mm)))", {}),
        ("(rule m (severity exclusion) (constraint clearance (min 0.2mm)))", {}),  # stays an error in the report
        ("(rule m (constraint clearance (min ${S})))", {"S": "0.2mm"}),
        ("(rule m (constraint clearance (max 1mm)))", {}),
        ("(rule m (constraint hole_clearance (min 0mm)))", {}),
    ],
)
def test_a_rules_file_that_mutes_nothing_gives_no_reason(rules: str, variables: dict) -> None:
    assert muted_checks.rules_file(f"(version 1)\n{rules}\n", variables) == ([], [], [])


def _plain(classes: object, *, raw: str | None = None, board: str = "(kicad_pcb (pad (options (clearance outline)) (clearance 0) (clearance 0.2)))",
           profiles: object = None, minimum: object = 0) -> bool:
    rules = {"net_settings": {"classes": classes}, "tuning_profiles": profiles or {}, "constraints": {"min_clearance": minimum}}
    return muted_checks.clearances_are_plain(rules, raw, board)


@pytest.mark.parametrize("raw", [None, "", "(version 1)\n"])
def test_plain_clearances_need_no_extra_run(raw: str | None) -> None:
    assert _plain([{"name": "Default", "clearance": 0.2, "diff_pair_gap": 0.25}, {"name": "BARE"}], raw=raw)


@pytest.mark.parametrize("value", [0, 0.0009, 0.0099, -1, "0.2", True, [0.2], 2200, 4294.967296])
@pytest.mark.parametrize("key", ["clearance", "diff_pair_gap"])
def test_a_class_value_that_is_not_plainly_large_enough_needs_the_run(key: str, value: object) -> None:
    assert not _plain([{"name": "Default", "clearance": 0.2}, {"name": "HV", key: value}])


@pytest.mark.parametrize("other", [
    {"raw": "(version 1)\n# note\n"}, {"raw": "(version 1)(rule a (constraint clearance (min 1mm)))"}, {"raw": "junk"},
    {"board": '(kicad_pcb ( net_class "Default" ""))'}, {"profiles": {"meta": {}}}, {"minimum": -1}, {"minimum": 2200},
    {"minimum": "0.1"}, *({"board": f"(kicad_pcb (pad (clearance {value})))"} for value in ("0.0004", "-0.1", "2200", "x")),
    {"board": "(kicad_pcb (pad (clearance\n# c\n0.0004)))"}, {"board": '(kicad_pcb (\n  # c\r\nnet_class "Default" ""))'},
    {"board": "(kicad_pcb (pad (\n#\nclearance 0.0004)))"},
])
def test_any_other_source_of_a_clearance_needs_the_run(other: dict) -> None:
    assert not _plain([{"name": "Default", "clearance": 0.2}], **other)


def test_classes_that_cannot_be_read_need_the_run(tmp_path: Path) -> None:
    assert not _plain(None) and not _plain(["x"])
    assert _short_run_needed(tmp_path / "missing.kicad_pcb", None)


@pytest.mark.parametrize("raw", [None, "(version 1)\n"])
def test_without_a_rules_file_nothing_is_said_about_a_defect_in_it(raw: str | None) -> None:
    rules = {"rule_severities": {}, "net_settings": {}, "constraints": {}}
    (reason,) = muted_checks.judge(rules, [_report()], raw, {}, {"loaded": False, "reason": "did not fire"})[1]
    assert "could not be shown" in reason and "ignores the whole" not in reason


def test_a_pad_offset_is_no_hole_the_probe_could_fire_on() -> None:
    for drill, target in (("(drill (offset 0.1 0))", False), ("(drill 0.3)", True), ("(drill oval 1 2)", True), ("(drill 1 (offset 1 0))", True)):
        assert bool(dru_file._BOARD_HAS_TARGET.search(f"(footprint (pad {drill}))")) is target, drill


def test_the_boards_of_the_repository_need_no_extra_run() -> None:
    """Both rungs among them: their measured duration stays what it was."""
    rung1 = Path(__file__).parents[1] / "evals/rung1/layout_run/07_poured/rung1_usbc_attiny1616.kicad_pcb"
    rung2 = FIXTURES / "uw/r2krt/in/pic_programmer.kicad_pcb"
    for board in (rung1, rung2, GOLDEN_PCB, FIXTURES / "verify_pass_base/verify_pass_base.kicad_pcb"):
        assert not _short_run_needed(board, None), board.name


def test_a_scratch_copy_loses_its_local_clearances_only_with_an_odd_one(tmp_path: Path) -> None:
    board = _canned_board(tmp_path)
    root = write_layer.load(board)
    pads = root.find_children("footprint")[0].find_children("pad")
    pads[0].append(parse_string("(clearance 0.3)"))
    write_layer.save(root, board)
    before = board.read_bytes()
    muted_checks.drop_local_clearances(board)
    assert board.read_bytes() == before

    pads[1].append(parse_string("(clearance 0.0004)"))
    write_layer.save(root, board)
    muted_checks.drop_local_clearances(board)
    left = muted_checks._LOCAL_CLEARANCE.findall(board.read_text(encoding="utf-8"))
    assert set(left) == {"outline"}  # the shape of a custom pad's zone outline stays


def test_only_contact_between_two_nets_counts_in_the_extra_run() -> None:
    named = {"type": "clearance", "description": f"Clearance violation (rule '{muted_checks.SHORT_RULE_NAME}' clearance 0.01 mm)"}
    assert muted_checks.is_short(named) and muted_checks.is_short({"type": "shorting_items"})
    assert not muted_checks.is_short({"type": "clearance", "description": "netclass 'Default'"})
    assert not muted_checks.is_short({"type": "track_width", "description": "rule 'boardproof_probe_short'"})


@pytest.mark.parametrize("minimum, zero", [("0mm", True), ("0.0004mm", True), ("-1mm", True), ("0.2mm", False),
                                           ('"5mm"', False), ("0.1mm+0.1mm", False)])
def test_only_a_plainly_stated_zero_is_called_zero(minimum: str, zero: bool) -> None:
    named = muted_checks.rules_file(f"(version 1)\n(rule m (constraint clearance (min {minimum})))\n", {})[2]
    assert named == (["rule m"] if zero else [])


@pytest.mark.parametrize("ignored, loading, text", [
    ((), {"loaded": None, "reason": "no track, via or hole"}, "could not be shown that KiCad reads the design rules and looks for every short (no track"),
    ((), {"loaded": False, "reason": "x"}, "KiCad ignores the whole .kicad_dru"),
    (("track_width",), {"loaded": False, "reason": "x"}, "(the project ignores track_width)"),
])
def test_a_run_that_does_not_show_the_file_loads_is_a_reason(ignored: tuple, loading: dict, text: str) -> None:
    rules = {"rule_severities": {}, "net_settings": {}, "constraints": {}}
    raw = f"(version 1)\n{WIDE}\n"
    report = {**_report(), "ignored_checks": _ignored(*ignored)}
    reasons = muted_checks.judge(rules, [report], raw, {}, loading)[1]
    assert [text in reason for reason in reasons].count(True) == 1
    assert ignored == () or not any("KiCad ignores the whole" in reason for reason in reasons)


@pytest.mark.parametrize("rules", ["# see ${NOPE}\n(rule m (severity ignore) (constraint clearance (min 0.2mm)))",
                                   "(rule m (severity Ignore) (constraint clearance (min 0.2mm)))"])
def test_lowered_checks_is_null_when_the_rules_were_not_judged(rules: str) -> None:
    lowered, reasons, _ = muted_checks.judge(
        {"rule_severities": {}, "net_settings": {}}, [_report()], f"(version 1)\n{rules}\n", {}, None)
    assert lowered is None and reasons


def test_a_rule_severity_without_a_constraint_is_a_reason() -> None:
    lowered, reasons, _ = muted_checks.rules_file("(version 1)\n(rule m (severity ignore))\n", {})
    assert lowered and "no constraint read" in reasons[0]


def test_a_failed_run_is_not_read_as_loaded(tmp_path: Path) -> None:
    def broken(*args: object, **kwargs: object) -> dict:
        raise kicad_cli.KicadCliError("no report")

    found = _short_run(_canned_board(tmp_path), "(version 1)\n", _Progress(None), broken)
    assert found["loaded"] is None and "no report" in found["reason"]


@pytest.mark.parametrize("report", [{}, [], {"violations": []}, {"violations": None, "unconnected_items": []}])
def test_a_report_of_the_extra_run_that_cannot_be_read_is_a_failed_run(tmp_path: Path, report: object) -> None:
    found = _short_run(_canned_board(tmp_path), None, _Progress(None), lambda *_a, **_k: report)
    assert found["loaded"] is None and "report" not in found and "not read as clean" in found["reason"]


@pytest.mark.installed_library_tables  # issue 623: a real run as a user's machine has it
@real_kicad
def test_an_extra_run_that_fails_turns_a_pass_into_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    board = _board(tmp_path, "verify_pass_base", dru="(version 1)\n(rule a (constraint clearance (min 0.2mm)))\n")
    real = kicad_cli._run_report

    def cut_off(subcommand: list[str], path: Path, **kwargs: object) -> dict:
        if muted_checks.SHORT_RULE_NAME in Path(path).with_suffix(".kicad_dru").read_text(encoding="utf-8"):
            raise kicad_cli.KicadCliError("kicad-cli timed out")
        return real(subcommand, path, **kwargs)

    pinned = pin_baseline_file(board)["baseline_path"]
    asked = {"parity": "not_applicable", "parity_reason": "fixture", "baseline_path": pinned}
    assert verify_board(board, **asked)["verdict"] == "PASS"
    monkeypatch.setattr(kicad_cli, "_run_report", cut_off)
    result = verify_board(board, **asked)
    assert result["verdict"] == "INCOMPLETE"
    assert any("the run failed" in reason and "timed out" in reason for reason in result["incomplete_reasons"])


def test_settings_that_cannot_be_judged_are_incomplete() -> None:
    lowered, reasons, _ = muted_checks.judge({"rule_severities": []}, [_report()], None, {}, None)
    assert lowered is None and "could not be judged" in reasons[0]


def test_an_answer_without_a_run_does_not_claim_that_nothing_is_lowered(tmp_path: Path) -> None:
    def broken(*args: object, **kwargs: object) -> dict:
        raise kicad_cli.KicadCliError("no report")

    result = verify_board(_canned_board(tmp_path), **NO_SCHEMATIC, drc=broken)
    assert (result["verdict"], result["lowered_checks"]) == ("INCOMPLETE", None)


# --- a rules file that boardproof reads only in part (issue 571) ----------------------------------


@real_kicad
@pytest.mark.parametrize(
    "value, verdict", [("0.1mm", "PASS"), ("0.05mm + 0.05mm", "PASS"), ("100um", "INCOMPLETE"), ("0.1 MM", "INCOMPLETE")]
)
def test_the_verdict_follows_kicad_on_a_length_boardproof_does_not_read(tmp_path: Path, value: str, verdict: str) -> None:
    rule = f'(version 1)\n(rule "t" (condition "A.NetClass == \'nosuch\'") (constraint clearance (min {value})))\n'
    result = _gate(_board(tmp_path, "verify_pass_base", dru=rule))
    assert result["verdict"] == verdict, result["incomplete_reasons"]
    assert any("KiCad ignores the whole .kicad_dru" in r for r in result["incomplete_reasons"]) is (verdict == "INCOMPLETE")
