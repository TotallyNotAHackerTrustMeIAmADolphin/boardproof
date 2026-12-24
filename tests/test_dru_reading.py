"""What ``dru.parse`` may call read (issue 571): only a form kicad-cli loads as written, with the value KiCad uses.

Every form in the tables was run through ``kicad-cli pcb drc`` 10.0.9; ``test_kicad_agrees_with_every_table`` runs
them again. The .kicad_dru texts are the one tolerated hand-written KiCad file in tests (P2).
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from boardproof import board_rules, changed_copper, clearance_coverage, dru, kicad_cli, muted_checks, schematic_parity, silk_text_proof, write_layer
from boardproof.toolsets import routing
from tests._table import pick
from tests import _pair_fixture as fx

pytestmark = pytest.mark.usefixtures("empty_kicad_config")  # issue 623

real_kicad = pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="kicad-cli not installed")
V = "(version 1)\n"
C = "(constraint clearance (min 0.5mm))"
W = "(constraint track_width (min 5mm))"
NBSP, WIDE, LINE_SEP = "\u00a0", "\u2003", "\u2028"


def _put(board: Path, text: str) -> None:
    board.with_suffix(".kicad_dru").write_bytes(text.encode("utf-8"))


def _width(value: str) -> str:
    return V + f'(rule "t" (constraint track_width (min {value})))\n'


def _cons(body: str) -> str:
    return V + f'(rule "t" (constraint {body}))\n'


def _cond(text: str) -> str:
    return V + f'(rule "t" (condition "{text}") {W})\n'


def _layer(text: str) -> str:
    return V + f'(rule "t" (layer {text}) {C})\n'


# (min X) of a track_width rule: the value KiCad names in its report, and what parse() must read.
READ = {
    "5mm": 5.0, "05.50mm": 5.5, "200mil": 5.08, "1in": 25.4, "5 mm": 5.0, "5   mm": 5.0, "5 in": 127.0, "200 mil": 5.08,
    "2000mm": 2000.0,
}
# KiCad drops the whole file.
REFUSED_LENGTHS = [
    "5", "5.0", "5.", "5MM", "5Mm", "200MIL", "1IN", "5 MM", "5um", "5000um", "5 um", "5000nm", "5cm", "5m", "1inch", "200mils",
    "200thou", ".5mm", "5e0mm", "1e1mm", "5foo", "5 foo", "5mmx", "5_mm", "5mm;", "1.2.3mm", "0x5mm", "5-mm", "mm", "fast", "",
    "5mm 6mm", "5 mm mm", "5 0mm", "5\tmm", "5 \tmm", "5\nmm", "5 \n mm", f"5{NBSP}mm", f"5{WIDE}mm", '"5"', '"5um"',
    '"5 MM"', "max(5mm,3mm)", "+5", "${X}mm",
]
# KiCad loads the file and uses this value, which parse() does not work out: a problem, and no value.
UNREAD_LENGTHS = {
    "5mm + 1mm": 6.0, "5mm+1mm": 6.0, "5mm-1mm": 4.0, "2*3mm": 6.0, "5mm*2": 10.0, "5mm/2": 2.5, "(5mm)": 5.0, "(5 mm)": 5.0,
    "(2mm + 3mm)": 5.0, '"5mm"': 5.0, '"5 mm"': 5.0, '"2mm+3mm"': 5.0, '5 "mm"': 5.0, '"5" mm': 5.0, "+5mm": 5.0,
    "5.mm": 5.0, "5,5mm": 5.5, "--5mm": 5.0, "3000mm": 2147.4836, "5deg": None, "5 deg": None, "-5": None, "A.Width": None,
}
REFUSED = {
    **{f"length {x!r}": _width(x) for x in REFUSED_LENGTHS},
    **{f"constraint {x}": _cons(x) for x in (
        "clearence (min 1mm)", "via_drill (min 1mm)", "foo", "max_error (max 1mm)",
        "track_width (min 5mm) (foo)", "track_width (min 5mm) (foo 1mm)", "track_width (preferred 5mm)",
        "track_width (within_diff_pairs)", "length (max 1mm) (within_diff_pairs)", "skew (max 1mm) (within_diff_pairs 1)",
        "track_segment_length (min 2)", "solder_mask_sliver (min 2)", "mechanical_clearance (min 2)",
        "solder_paste_rel_margin (opt 5%)", "via_count (max 2mm)", "via_count (max 2deg)", "track_angle (min 45deg)",
        "track_angle (min 45 deg)", "bridged_mask (min 1mm)", "via_dangling (max .5)",
        "min_resolved_spokes", "min_resolved_spokes x", "min_resolved_spokes 2 3", 'min_resolved_spokes "2"',
        "min_resolved_spokes (min 2)", "zone_connection", "zone_connection bogus", "zone_connection solid none",
        "zone_connection Solid", "disallow bogus", "disallow Track", "disallow (track)", "disallow track microvia",
        "assertion", "assertion 5", 'assertion "A.Width > 1mm" "y"', "assertion (min 2mm)",
    )},
    **{f"layer {x}": _layer(x) for x in ("f.cu", "F.Foo", '""', "top", "5", "Outer", "In0.Cu", "In01.Cu", "User.46", '"X*"', '"[F]*"', '"F&B.Cu"')},
    **{f"condition {x!r}": _cond(x) for x in (
        "A.", "A.Foo == 'x'", "A.foo('x')", "foo('x')", "C.NetClass == 'x'", "a.NetClass == 'x'", "AB.NetClass == 'x'",
        "A.NetClass = 'x'", "A.NetClass === 'x'", "A.NetClass == x", "A.NetClass == 'x' and B.NetClass == 'y'",
        "A.NetClass == 'x' &&", "&& A.NetClass == 'x'", "(A.NetClass == 'x'", "A.NetClass == 'x')", "()",
        "A.NetClass == 'x' B.NetClass == 'y'", "A.NetClass 'x'", "A.Width > 1", "A.Width > 1um", "A.Width > 1MM",
        "A.Width > .5mm", "A.Width > 1e1mm", "A.Width > 1\tmm", "A.NetClass\t== 'x'", "A.NetClass ==\r'x'", "A.Pad_Number == 5",
        "A.hasNetclass()", "A.hasNetclass", "A.hasNetclass(x)", "A.hasNetclass(B.NetClass)", "A.fromTo('a')",
        "A.existsOnLayer()", "A.isMicroVia", "A.isPlated() == 1", "true", "1", f"A.Width > 1mm{NBSP}", "l == 'F.Cu'",
        "A.NetClass == 'x'\\nB.NetClass == 'y'", 'A.Type == \\"Track\\"',
    )},
    **{f"empty name in {fn}": _cond(f"A.{fn}('')") for fn in ("hasNetclass", "insideArea", "memberOf", "inDiffPair", "hasComponentClass")},
    **{f"version {x}": f"(version {x})\n" + f'(rule "t" {C})\n' for x in ("1_0", "1_000", "\uff11")},
    **{f"{n} levels of {level}": _cond(level * n + "A.Locked" + ")" * n) for level, n in (
        ("(", 100), ("A.Locked && !(", 26), ("A.Locked || !!(", 20), ("A.Locked && A.Locked || !(", 20), ("!!!!!!!!(", 12))},
    "a kind twice in one rule": V + f'(rule "t" {C} {C})\n',
    "disallow twice in one rule": V + '(rule "t" (constraint disallow track) (constraint disallow via))\n',
    "a string over two lines": V + f'(rule "a\nb" {C})\n',
    "a word that runs into a string": V + f'(rule"t" {C})\n',
    **{f"blank {char!r}": V + f'(rule "t"{char}{C})\n' for char in ("\x0b", "\x0c", "\x1c", "\x85", NBSP, LINE_SEP)},
    **{f"name {x}": V + f"(rule {x} {C})\n" for x in ("5", "-5", "5.", ".5", "1e3", "t|u", "|t|")},
    "an unclosed variable in a comment": V + "# ${X\n" + f'(rule "t" {C})\n',
    "a unit defect after a good rule": V + f'(rule "t" {W})\n(rule "b" (constraint clearance (min 5um)))\n',
    "a unit defect before a good rule": V + f'(rule "b" (constraint clearance (min 5um)))\n(rule "t" {W})\n',
}
# KiCad loads the file; parse() reads it in full and names no problem.
CLEAN = {
    **{f"length {x!r}": _width(x) for x in READ},
    **{f"blanks {x!r}": V + f'(rule "t" (constraint track_width {x}))\n' for x in (
        "(min\t5mm)", "(min\n5mm)", "(min 5mm\n)", "( min 5 mm )", "(min\n# x\n5mm)", "(min 5mm)(max 6mm)")},
    **{f"constraint {x}": _cons(x) for x in (
        "track_width (min 5mm) (min 6mm)", "track_width (max -5mm)", "solder_mask_expansion (opt -0.1mm)", "track_angle (min -45)",
        "track_angle (min 45.5)", "via_count (min 1) (max 2)", "mechanical_clearance (min 2mm)", "mechanical_hole_clearance (min 2mm)",
        "min_resolved_spokes 2", 'zone_connection "solid"', "disallow through_via blind_via", "disallow", "skew (within_diff_pairs)",
        'assertion "A.Width > 1mm"',
    )},
    **{f"layer {x}": _layer(x) for x in ("F.Cu", '"F.Cu"', "In30.Cu", "F.SilkS", '"F.Silkscreen"', "User.45", '"*.Cu"', "*.Cu", '"?.Cu"', "Edge.*", "Margin")},
    **{f"condition {x!r}": _cond(x) for x in (
        "", "   ", "A.NetClass == 'x'", "A.netclass=='x'&&B.NetName!='y'", "A.Net_Class == 'x'", "A.HASNETCLASS( 'x' )",
        "!A.isPlated()", "!(A.NetClass == 'x')", "((A.NetClass == 'x'))", "A.Width > 1mm", "A.Width >= 1 mm && A.Width <= 2 in",
        "A.Width > -1mm", "A.Orientation == 90deg", "A.Type == 'Track'", "A.existsOnLayer('F.Cu')", "A.existsOnLayer(A.Layer)",
        "A.getField('x') == 'y'", "A.getField('') == 'y'", "A.existsOnLayer('')", "((((((A.isPlated()))))))", "A.fromTo('a', 'b')", "L == 'F.Cu' && A.isPlated()", "L == A.Layer", "A.NetName == B.NetName",
        "A.Locked", "!A.Locked", "AB.isCoupledDiffPair()", "A.insideArea('x') || A.intersectsArea('x')", "A.NetClass == 'ä(b)&&'",
        "A.Pad_Type == 'Through-hole'", "A.Via_Type == 'Through'", "A.NetClass == null",
    )},
    "a CR between rules": V + f'(rule "u" {C})\r(rule "t" {W})\n',
    **{f"{n} levels of {level}": _cond(level * n + "A.Locked" + ")" * n) for level, n in (
        ("(", 16), ("A.Locked && A.Locked || !(", 13), ("A.Locked && A.Locked || !!!!(", 8), ("!!!!!!!!(", 6))},
    "20 groups side by side": _cond(" && ".join(["(A.Locked)"] * 20)),
    "names": V + f"(rule 5a {C})\n(rule 5-6 {C})\n(rule - {C})\n",
}
# KiCad loads the file; parse() says what it does not read.
UNREAD = {
    **{f"length {x!r}": _width(x) for x in UNREAD_LENGTHS},
    **{f"constraint {x}": _cons(x) for x in ("via_count (max 1+1)", 'via_count (max "2")', "via_dangling (max 5.)", "min_resolved_spokes 2.5", "solder_paste_rel_margin (opt -5)")},
    **{f"condition {x!r}": _cond(x) for x in ("A.Width > 1mm * 2", "A.NetClass == 'x", "A.Width > 1,5mm", "A.Width > 5.mm", "1mm", "A . NetClass == 'x'")},
    "a layer beyond the known ones": _layer("In33.Cu"),
    "a condition without quotes": V + f'(rule "t" (condition A.Locked) {W})\n',
    "! before a comparison": _cond("!A.NetClass == 'x'"),
    "an escape in a condition": _cond("A.NetClass == 'a\\x27 || A.NetName == \\x27VCC'"),
}
# KiCad loads the file but may see other rules than the text shows.
OBSCURED = {
    "a comment that a CR does not end": V + f'# c\r(rule "t" {W})\n',
    "a # inside a word": V + f'(rule a#b {W})\n',
    "a quote inside a word": V + f'(rule a"b" {W})\n',
    "a variable in a comment": V + f'# ${{X}}\n(rule "t" {W})\n',
    "a NUL at the end": V + f'(rule "t" {W})\n\0',
    "a NUL on a line before the rule": V + f'\0(rule "a" {C})\n(rule "t" {W})\n',
    "a NUL before a rule": V + f'\0(rule "t" {W})\n',
    "an expression in a comment": V + f'# @{{1+1}}\n(rule "t" {W})\n',
}


@pytest.mark.parametrize("text", pick(list(REFUSED.values()), 39, 74, 85, 143, 148), ids=pick(list(REFUSED), 39, 74, 85, 143, 148))
def test_a_form_kicad_refuses_is_a_problem(text: str) -> None:
    assert dru.parse(text)[2]


@pytest.mark.parametrize("value", pick([x for x in [*REFUSED_LENGTHS, *UNREAD_LENGTHS] if not re.search(r"[^\S ]", x)], 16))
def test_a_length_that_is_not_read_has_no_value(value: str) -> None:
    rules, _version, problems = dru.parse(_width(value))
    assert problems and [c.min_mm for r in rules for c in r.constraints] in ([None], [])


@pytest.mark.parametrize("value", pick(list(READ), 8))
def test_a_read_length_has_kicads_value(value: str) -> None:
    rules, _version, problems = dru.parse(_width(value))
    assert problems == [] and rules[0].constraints[0].min_mm == pytest.approx(READ[value]) and not rules[0].constraints[0].unread


@pytest.mark.parametrize("text", pick(list(CLEAN.values()), 27, 57), ids=pick(list(CLEAN), 27, 57))
def test_a_form_kicad_loads_and_parse_reads_has_no_problem(text: str) -> None:
    assert dru.parse(text)[2] == []


@pytest.mark.parametrize("text", pick(list(UNREAD.values()), 24, 36), ids=pick(list(UNREAD), 24, 36))
def test_a_form_kicad_loads_and_parse_cannot_read_is_only_unread(text: str) -> None:
    problems = dru.parse(text)[2]
    assert problems and all(type(p) is dru.Unread for p in problems), problems
    assert not any("ignores the whole file" in p for p in problems)


@pytest.mark.parametrize("text", pick(list(OBSCURED.values()), 6), ids=pick(list(OBSCURED), 6))
def test_a_text_whose_rules_kicad_may_see_otherwise_is_obscured(text: str) -> None:
    problems = dru.parse(text)[2]
    assert any(isinstance(p, dru.Obscured) for p in problems), problems


def test_the_last_value_counts_also_when_it_is_not_read() -> None:
    [rule] = dru.parse(_cons("clearance (min 5mm) (min 1mm + 1mm)"))[0]
    assert rule.clearance().min_mm is None and rule.clearance().unread


# --- KiCad is the judge -----------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["vme-wren"])
def test_the_rules_files_of_kicads_own_demos_are_read_in_full(kicad_demos_dir: Path, name: str) -> None:
    text = (kicad_demos_dir / name / f"{name}.kicad_dru").read_bytes().decode("utf-8")
    rules, _version, problems = dru.parse(text)
    assert rules and problems == []


def test_a_nul_hides_the_rest_of_its_line_only() -> None:
    rules, _version, problems = dru.parse(OBSCURED["a NUL on a line before the rule"])
    assert [r.name for r in rules] == ["t"] and any("rest of its line" in p for p in problems)


@pytest.mark.parametrize("name", ["\\x27"])
def test_a_rendered_string_is_read_back(name: str) -> None:
    assert dru.tokenize(dru.render(["rule", dru.Str(name)])) == [["rule", name]]


# --- who relies on it -----------------------------------------------------------------------------------


@real_kicad
@pytest.mark.parametrize("value", ["100um"])
def test_the_quick_copper_check_is_incomplete_when_a_clearance_is_not_read(tmp_path: Path, value: str) -> None:
    board = fx.build_pair_board(tmp_path, classes=False)
    uuids = [n.find("uuid").get_string(0) for n in write_layer.load(board).children if not n.is_atom and n.name == "segment"]
    _put(board, _cons(f"clearance (min {value})"))
    assert changed_copper.check_changed_copper(board, uuids=uuids)["status"] == "incomplete"
    if "um" not in value:
        assert "clearance" in {v["type"] for v in kicad_cli.run_drc(board)["violations"]}


@real_kicad
@pytest.mark.parametrize("rules", [
    """(rule "t" (constraint clearance (min 0.1mm)))\n(rule "u" (condition "A.hasNetclass('')") (constraint clearance (min 0.1mm)))""",
])
def test_the_quick_copper_check_never_clears_what_kicad_flags(tmp_path: Path, rules: str) -> None:
    """Both rules seem to allow 0.1 mm; for KiCad the class clearance holds."""
    board = fx.build_pair_board(tmp_path, classes=False)
    board_file = board_rules._read_project(board.with_suffix(".kicad_pro"))
    for item in board_file["net_settings"]["classes"]:
        item["clearance"] = 0.4
    write_layer.save_project(board_file, board.with_suffix(".kicad_pro"))
    _put(board, V + rules + "\n")
    assert fx.pair_violations(kicad_cli.run_drc(board))
    uuids = [n.find("uuid").get_string(0) for n in write_layer.load(board).children if not n.is_atom and n.name == "segment"]
    found = changed_copper.check_changed_copper(board, uuids=uuids)
    assert found["status"] == "incomplete" or found["violations"], found


def test_the_quick_copper_check_sees_a_comment_as_kicad_does(tmp_path: Path) -> None:
    board = fx.build_pair_board(tmp_path, classes=False)
    uuids = [n.find("uuid").get_string(0) for n in write_layer.load(board).children if not n.is_atom and n.name == "segment"]
    _put(board, f'{V}# c\r(rule "t" {C})\n')
    assert changed_copper.check_changed_copper(board, uuids=uuids)["status"] == "incomplete"


def test_a_muted_check_is_judged_when_only_a_value_is_not_read() -> None:
    text = V + '(rule "t" (severity ignore) (constraint clearance (min 0.1mm + 0.1mm)))\n'
    lowered, reasons, _zero = muted_checks.rules_file(text, {}, True)
    assert lowered and lowered[0]["check"] == "clearance" and "severity ignore" in reasons[0]
    assert muted_checks.rules_file(text.replace("(severity ignore) ", ""), {}, True)[:2] == ([], [])
    for loaded in (None, False):  # KiCad was not shown to read it
        lowered, reasons, _zero = muted_checks.rules_file(text, {}, loaded)
        assert lowered and "KiCad may ignore the whole .kicad_dru: rule" in reasons[0] and "severity ignore" in reasons[1]
    assert muted_checks.rules_file(V + f'(rule a#b (severity ignore) {C})\n', {}, True)[0] is None  # structure unsure


def test_coverage_names_a_clearance_it_cannot_read(tmp_path: Path) -> None:
    board = fx.build_pair_board(tmp_path, classes=False)
    _put(board, _cons("clearance (min 0.2mm + 0.2mm)"))
    fired = {"violations": [{"description": "boardproof_probe_track"}]}
    for report in (clearance_coverage.report_clearance_coverage(board, drc=lambda *_a, **_k: fired),
                   clearance_coverage.report_clearance_coverage(board, check_loading=False)):
        assert report["status"] == "partial" and report["rules_ignored_by_kicad"] is False
        assert all(pair["may_be_overridden_by"] == ["t"] for pair in report["class_pairs"])
        assert any("not read" in reason for reason in report["partial_reasons"])


@pytest.mark.parametrize("name", ["a quote inside a word"])
def test_coverage_does_not_say_that_kicad_ignores_a_file_it_loads(tmp_path: Path, name: str) -> None:
    board = fx.build_pair_board(tmp_path, classes=False)
    _put(board, {**UNREAD, **OBSCURED}[name])
    report = clearance_coverage.report_clearance_coverage(board, check_loading=False)
    assert report["status"] == "partial" and report["rules_ignored_by_kicad"] is False


def test_a_hand_rule_with_an_unread_clearance_is_unsure() -> None:
    rules = dru.parse(_cons("clearance (min 0.2mm + 0.2mm)"))[0]
    assert board_rules._hand_minimum(rules, "a", "b") == (0.0, ["t"])


def test_a_renamed_net_reads_an_unread_value_only_when_it_can_name_a_net() -> None:
    plain, naming = (dru.parse(_cons(f"clearance (min {x})"))[0][0] for x in ("0.2mm + 0.2mm", "A.NetName"))
    assert schematic_parity._reads_net_names(plain) is False and schematic_parity._reads_net_names(naming) is True


def test_the_renamed_net_check_reads_neither_too_much_nor_too_little() -> None:
    renamed = {"new": SimpleNamespace(as_in_schematic="old")}
    project = {"net_settings": {"classes": [{"name": "Default"}]}}
    unread = _cons("clearance (min 0.2mm + 0.2mm)")
    assert schematic_parity.rules_tell_apart(renamed, project, unread) == []
    hiding = _cond("A.NetClass == 'a\\x27 || A.NetName == \\x27VCC'")
    assert schematic_parity.rules_tell_apart(renamed, project, hiding)


def test_the_silk_reach_refuses_a_text_that_can_hide_a_rule(tmp_path: Path) -> None:
    board = tmp_path / "b.kicad_pcb"
    _put(board, V + '# c\r(rule "t" (constraint silk_clearance (min 9mm)))\n')
    with pytest.raises(silk_text_proof.Capped):
        silk_text_proof.reach_mm(board)


def test_the_silk_reach_refuses_a_limit_it_cannot_read(tmp_path: Path) -> None:
    board = tmp_path / "b.kicad_pcb"
    _put(board, _cons("silk_clearance (min 1mm) (max 2*3mm)"))
    with pytest.raises(silk_text_proof.Capped):
        silk_text_proof.reach_mm(board)


def test_the_router_list_does_not_call_an_unread_value_a_defect(tmp_path: Path) -> None:
    board = tmp_path / "b.kicad_pcb"
    _put(board, _cons("clearance (min 0.2mm + 0.2mm)"))
    assert [entry["name"] for entry in routing.custom_rules_not_seen(board)] == ["t"]
