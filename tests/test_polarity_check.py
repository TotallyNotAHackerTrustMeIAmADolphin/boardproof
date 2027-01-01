"""A polarised part the wrong way round, or whose direction cannot be seen, is said (issue 913)."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import owner_report, polarity_check, write_layer
from boardproof.pre_order_check import run_pre_order_check
from tests import test_passive_distance as passive


def line(x0: float, y0: float, x1: float, y1: float, layer: str = "F.SilkS") -> str:
    return f'(fp_line (start {x0} {y0}) (end {x1} {y1}) (stroke (width 0.12) (type solid)) (layer "{layer}") (uuid "{passive.uid()}"))'


# The pads lie at x 0 and x 4; the body drawn on the fab layer spans x 1 to 3.
BODY = " ".join(line(*p, layer="F.Fab") for p in ((1, -1, 3, -1), (3, -1, 3, 1), (3, 1, 1, 1), (1, 1, 1, -1)))
BAR_AT_1 = line(0.3, -1, 0.3, 1)  # outside the body, nearer pad 1: a diode's cathode bar
BAR_AT_2 = line(3.7, -1, 3.7, 1)
PLUS_AT_1 = line(-1.5, -1.5, -0.5, -1.5) + " " + line(-1, -2, -1, -1)


def part(ref: str, net1: str, net2: str, names: tuple[str, str] = ("", ""), drawn: str = "", *, lib: str = "Lib:D_Test",
         y: float = 100, value: str = "X", extra_pads: str = "") -> str:
    pads = []
    for number, x, net, name in (("1", 0, net1, names[0]), ("2", 4, net2, names[1])):
        pads.append(passive.pad(number, x, 0, net, extra=f'(pinfunction "{name}")' if name else ""))
    return (f'(footprint "{lib}" (layer "F.Cu") (uuid "{passive.uid()}") (at 100 {y} 0) '
            f'(property "Reference" "{ref}" (at 0 0) (layer "F.Fab")) (property "Value" "{value}" (at 0 0) (layer "F.Fab")) '
            f"{BODY} {drawn} {' '.join(pads)} {extra_pads})")


def check(tmp_path: Path, *nodes: str) -> dict:
    return polarity_check.check(write_layer.load(passive.board(tmp_path, *nodes)))


def said(report: dict, fault: str) -> list[tuple[str, str, str]]:
    return [(f["reference"], f["pad"], f["net"]) for f in report["findings"] if f["fault"] == fault]


def reasons(report: dict, reference: str) -> list[str]:
    return [n["why"] for n in report["not_judged"] if n["reference"] == reference]


def item_of(tmp_path: Path, *nodes: str) -> tuple[str, str, str | None]:
    """(state, reason, kind) of the last reason of the item."""
    state, reason = polarity_check.item(write_layer.load(passive.board(tmp_path, *nodes)))["parts"][-1]
    return state, reason, reason.kind


CAP = {"lib": "Lib:CP_Test"}
KA = ("K", "A")


def test_a_capacitor_with_its_plus_pad_on_the_lower_net_is_said(tmp_path: Path) -> None:
    report = check(tmp_path, part("C1", "GND", "+5V", drawn=PLUS_AT_1, **CAP),
                   part("C2", "+5V", "GND", drawn=PLUS_AT_1, y=110, **CAP),
                   part("C3", "+3V3", "+12V", drawn=PLUS_AT_1, y=120, **CAP),
                   part("C4", "GND", "-5V", drawn=PLUS_AT_1, y=130, **CAP),
                   part("C5", "GND", "VBUS", drawn=PLUS_AT_1, y=140, **CAP))
    assert said(report, "circuit") == [("C1", "1", "GND"), ("C3", "1", "+3V3"), ("C5", "1", "GND")]
    assert report["polarised"] == 5


@pytest.mark.parametrize("other", ["VDDNEG", "VCC_NEG", "VCCN", "SIG_A", "VCC_3V3", "5V_NEG", "12VAC"])
def test_a_name_that_does_not_give_the_order_gives_no_circuit_line(tmp_path: Path, other: str) -> None:
    report = check(tmp_path, part("C1", "GND", other, drawn=PLUS_AT_1, **CAP), part("C2", other, "GND", drawn=PLUS_AT_1, y=110, **CAP))
    assert not said(report, "circuit")


def test_a_diode_straight_across_the_rails_the_wrong_way_is_said(tmp_path: Path) -> None:
    report = check(tmp_path, part("D1", "GND", "+5V", KA, BAR_AT_1), part("D2", "+5V", "GND", KA, BAR_AT_1, y=110),
                   part("D3", "+5V", "GND", KA, BAR_AT_1, lib="Lib:LED_Test", y=120),
                   part("D4", "GND", "+5V", KA, BAR_AT_1, lib="Lib:LED_Test", y=130),
                   part("D5", "GND", "-5V", KA, BAR_AT_1, y=140), part("D6", "-5V", "GND", KA, BAR_AT_1, y=150))
    assert said(report, "circuit") == [("D1", "1", "GND"), ("D3", "1", "+5V"), ("D6", "1", "-5V")]


def test_a_mark_on_the_other_pad_than_the_symbol_says_is_said(tmp_path: Path) -> None:
    report = check(tmp_path, part("D1", "SIG", "GND", ("A", "K"), BAR_AT_1), part("D2", "SIG", "GND", KA, BAR_AT_1, y=110),
                   part("C1", "+5V", "GND", ("-", "+"), PLUS_AT_1, y=120, **CAP))
    assert said(report, "footprint") == [("D1", "1", "SIG"), ("C1", "1", "+5V")]


@pytest.mark.parametrize(("drawn", "why"), [
    ("", "no mark"),
    (line(1.3, -1, 1.3, 1), "inside the body"),
    (BAR_AT_1 + " " + BAR_AT_2, "no mark"),
    (BAR_AT_1, None),
])
def test_a_direction_the_silkscreen_does_not_show_is_said(tmp_path: Path, drawn: str, why: str | None) -> None:
    report = check(tmp_path, part("D1", "SIG", "GND", KA, drawn))
    found = [f["why"] for f in report["findings"] if f["fault"] == "unseen"]
    assert (not found) if why is None else (len(found) == 1 and why in found[0])


def test_what_cannot_be_judged_is_counted_and_never_passed(tmp_path: Path) -> None:
    unnamed = part("D1", "SIG", "GND", drawn=BAR_AT_1)
    three = part("D2", "SIG", "GND", KA, BAR_AT_1, y=110, extra_pads=passive.pad("3", 2, 2, "GND"))
    both = part("D3", "SIG", "GND", KA, BAR_AT_1 + " " + line(2.6, -1, 2.6, 1), y=120)
    broken = part("D4", "SIG", "GND", KA, '(fp_poly (pts) (layer "F.SilkS"))', y=130)
    resistor = part("R1", "SIG", "GND", lib="Lib:R_0603", y=140)
    report = check(tmp_path, unnamed, three, both, broken, resistor)
    assert report["polarised"] == 4
    assert [n["reference"] for n in report["not_judged"]] == ["D1", "D2", "D3", "D4"]
    assert reasons(report, "D3") == ["the footprint's marks disagree"] and not said(report, "footprint")
    state, reason, kind = item_of(tmp_path / "again", unnamed)
    assert state == "incomplete" and kind == owner_report.NOT_KNOWN and "1 of 1" in reason and "D1" in reason


# A dot at pad 1 and a triangle are seen on the silkscreen, but neither is a mark that is read.
DOT = '(fp_circle (center -0.8 0.5) (end -0.7 0.5) (stroke (width 0.12) (type solid)) (layer "F.SilkS"))'
TRIANGLE = " ".join(line(*p) for p in ((0.2, -0.6, 0.2, 0.6), (0.2, -0.6, 0.8, 0), (0.2, 0.6, 0.8, 0)))


@pytest.mark.parametrize("node", [
    part("D1", "SIG", "GND", ("A", "K"), DOT),
    part("D1", "SIG", "GND", KA, TRIANGLE),
    part("C1", "SIG", "GND", ("+", "-"), DOT, **CAP),
    part("C1", "SIG", "GND", drawn=PLUS_AT_1, **CAP),  # a mark, and no pin name to compare it with
    part("C1", "SIG", "GND", drawn=DOT, **CAP),  # neither
    part("D1", "SIG", "GND", ("+", ""), BAR_AT_1),
    part("X1", "SIG", "GND", ("+", ""), BAR_AT_1, lib="Lib:Cell"),
    part("X1", "SIG", "GND", ("K", ""), BAR_AT_1, lib="Lib:SMA"),
])
def test_a_mark_that_was_not_compared_is_not_passed(tmp_path: Path, node: str) -> None:
    report = check(tmp_path, node)
    assert report["polarised"] == 1 and report["not_judged"]
    assert item_of(tmp_path / "again", node)[0] == "incomplete"


@pytest.mark.parametrize(("reference", "names"), [
    ("CR1", ("Cathode", "Anode")), ("CR1", ("k", "a")), ("CR1", ("C", "A")), ("X1", ("CATHODE", "anode")), ("ZD1", ("C", "A")),
    ("VD1", ("C", "A")),
])
def test_pin_names_that_read_as_a_pole_make_the_part_counted(tmp_path: Path, reference: str, names: tuple[str, str]) -> None:
    report = check(tmp_path, part(reference, "GND", "+5V", names, BAR_AT_1, lib="Lib:SMA"))
    assert report["polarised"] == 1 and said(report, "circuit") == [(reference, "1", "GND")] and not report["not_judged"]


def test_names_that_are_no_poles_make_no_part_polarised(tmp_path: Path) -> None:
    report = check(tmp_path, part("JP1", "SIG", "GND", ("A", "B"), lib="Lib:SolderJumper"),
                   part("J1", "SIG", "GND", ("C", "B"), lib="Lib:Conn", y=110),
                   part("D1", "SIG", "GND", ("A1", "A2"), lib="Lib:D_TVS", y=120))
    assert report == {"polarised": 0, "findings": [], "not_judged": []}
    state, reason, _ = item_of(tmp_path / "again", part("R1", "SIG", "GND", lib="Lib:R_0603"))
    assert state == "no_findings" and "no part was recognised as polarised" in reason


@pytest.mark.parametrize("node", [
    part("X1", "SIG", "GND", ("+", "-"), lib="Lib:Cell"),
    part("X1", "SIG", "GND", ("K", "A"), lib="Lib:Odd"),
    part("C1", "SIG", "GND", lib="Lib:CP_Test"),
    part("C1", "SIG", "GND", lib="Lib:C_Elec"),
    part("X1", "SIG", "GND", drawn=PLUS_AT_1, lib="Lib:Odd"),
    part("C1", "SIG", "GND", ("+", "-"), PLUS_AT_1, **CAP).replace("(at 4 0)", "(at 0 0)"),
])
def test_each_way_of_recognising_a_part_counts_it(tmp_path: Path, node: str) -> None:
    assert check(tmp_path, node)["polarised"] == 1


@pytest.mark.parametrize(("lib", "names"), [("Lib:SMA", ("Cathode", "Anode")), ("Lib:CP_Test", ("", "")), ("Lib:SOT", ("K", "A")),
                                           ("Lib:SOT", ("+", "-"))])
def test_a_part_with_three_pads_is_counted_and_not_passed(tmp_path: Path, lib: str, names: tuple[str, str]) -> None:
    report = check(tmp_path, part("X1", "SIG", "GND", names, lib=lib, extra_pads=passive.pad("3", 2, 2, "GND")))
    assert report["polarised"] == 1 and "3 pads" in report["not_judged"][0]["why"]


def test_a_name_with_the_pad_number_kicad_appends_is_read(tmp_path: Path) -> None:
    report = check(tmp_path, part("D1", "SIG", "GND", ("A_1", "K_2"), BAR_AT_1, lib="Lib:SMA"))
    assert said(report, "footprint") == [("D1", "1", "SIG")]


def test_nothing_found_says_what_was_looked_at(tmp_path: Path) -> None:
    state, reason, _ = item_of(tmp_path, part("D1", "SIG_A", "SIG_B", KA, BAR_AT_1))
    assert state == "no_findings" and "marks of 1 polarised part" in reason


def test_the_not_judged_parts_are_one_sentence_with_counts_and_five_names(tmp_path: Path) -> None:
    nodes = [part(f"D{i}", "SIG", "GND", drawn=BAR_AT_1, y=100 + 10 * i) for i in range(1, 8)]
    parts = polarity_check.item(write_layer.load(passive.board(tmp_path, *nodes)))["parts"]
    assert len(parts) == 1
    assert "7 of 7" in parts[0][1] and "cathode: 7" in parts[0][1] and "D5" in parts[0][1] and "D6" not in parts[0][1]


def test_two_footprints_of_one_reference_are_counted_apart(tmp_path: Path) -> None:
    nodes = [part("D?", "SIG", "GND", drawn=BAR_AT_1, y=100 + 10 * i) for i in (0, 1)]
    assert "2 of 2" in item_of(tmp_path, *nodes)[1]


def test_a_check_that_raised_stands_against_no_order() -> None:
    raised = owner_report.Said("the check raised", level="incomplete", kind=owner_report.RAISED)
    assert owner_report.side("polarity", raised, "incomplete") == owner_report.UNKNOWN_SIDE
    unmarked = owner_report.Said("not read", level="incomplete")
    assert owner_report.side("polarity", unmarked, "incomplete") == owner_report.UNKNOWN_SIDE


def test_a_back_side_footprint_is_read_on_its_own_layers(tmp_path: Path) -> None:
    node = part("D1", "SIG", "GND", ("A", "K"), BAR_AT_1).replace('"F.', '"B.')
    assert said(check(tmp_path, node), "footprint") == [("D1", "1", "SIG")]


def test_a_hidden_text_is_no_mark(tmp_path: Path) -> None:
    text = '(fp_text user "K" (at -1 0) (layer "F.SilkS") (effects (font (size 1 1)) hide))'
    report = check(tmp_path, part("D1", "SIG", "GND", KA, text))
    assert reasons(report, "D1") and [f["fault"] for f in report["findings"]] == ["unseen"]


def test_a_bar_of_a_filled_rectangle_is_read(tmp_path: Path) -> None:
    box = '(fp_rect (start 0.2 -1) (end 0.4 1) (stroke (width 0.12) (type solid)) (fill yes) (layer "F.SilkS"))'
    assert said(check(tmp_path, part("D1", "SIG", "GND", ("A", "K"), box)), "footprint")


def test_a_minus_text_marks_the_other_pad_as_plus(tmp_path: Path) -> None:
    text = '(fp_text user "-" (at -1 0) (layer "F.SilkS"))'
    assert said(check(tmp_path, part("C1", "SIG", "GND", ("+", "-"), text, **CAP)), "footprint") == [("C1", "2", "GND")]


def test_without_a_body_outline_a_difference_is_not_taken_as_visible(tmp_path: Path) -> None:
    node = part("D1", "SIG", "GND", KA, BAR_AT_1).replace(BODY, "")
    assert any("no body outline" in why for why in reasons(check(tmp_path, node), "D1"))


# KiCad's Diode_SMD:D_SMC (10.0.9): no K or A, a silkscreen bracket closed at pad 1 outside the body, a diode drawn on the fab layer.
SMC = " ".join([line(-4.91, -3.25, 3.6, -3.25), line(-4.91, 3.25, -4.91, -3.25), line(-4.91, 3.25, 3.6, 3.25)] + [
    line(*p, layer="F.Fab") for p in (
        (-3.55, 3.1, -3.55, -3.1), (3.55, -3.1, -3.55, -3.1), (3.55, -3.1, 3.55, 3.1), (3.55, 3.1, -3.55, 3.1),
        (-0.649, -0.799, -0.649, 0.801), (-0.649, 0.001, -1.551, 0.001), (-0.649, 0.001, 0.501, -0.799),
        (-0.649, 0.001, 0.501, 0.75), (0.501, 0.001, 1.499, 0.001), (0.501, 0.75, 0.501, -0.799))])


@pytest.mark.parametrize(("names", "faults"), [(KA, []), (("A", "K"), ["footprint"])])
def test_an_smc_diode_without_a_k_is_judged_by_its_bracket(tmp_path: Path, names: tuple[str, str], faults: list[str]) -> None:
    node = (f'(footprint "Diode_SMD:D_SMC" (layer "F.Cu") (uuid "{passive.uid()}") (at 100 100 0) '
            f'(property "Reference" "D1" (at 0 -4.1) (layer "F.SilkS")) {SMC} '
            + " ".join(passive.pad(n, x, 0, net, extra=f'(pinfunction "{name}")')
                       for n, x, net, name in (("1", -3.4, "SIG", names[0]), ("2", 3.4, "GND", names[1]))) + ")")
    report = check(tmp_path, node)
    assert [f["fault"] for f in report["findings"]] == faults and report["polarised"] == 1 and not report["not_judged"]


def test_the_pre_order_check_says_each_line_and_leaves_the_verdict(tmp_path: Path) -> None:
    pcb = passive.board(tmp_path, part("D1", "GND", "+5V", KA, BAR_AT_1), part("D2", "SIG", "GND", drawn=BAR_AT_1, y=110))
    report = run_pre_order_check(pcb, tmp_path / "out", parity="not_applicable", parity_reason="a test board without a schematic")
    item = report["items"]["polarity"]
    assert item["state"] == report["states"]["polarity"] == "incomplete"
    assert any("D1 pad 1 (GND)" in r and "+5V" in r for r in item["reasons"])
    assert any("D1 pad 1 (GND)" in line_ for line_ in report["small_or_to_judge"])
    assert any("D2" in line_ for line_ in report["not_known"])
    assert not any(s.startswith("Polarised") for s in report[owner_report.KEY]["entries"]) and "Polarised" not in report["order"]
    assert any(s.startswith("Polarised") and "D2" in s for s in report[owner_report.KEY]["not_known"])
    assert any("diode between signal nets is not looked at" in s for s in report["not_checked"])
    assert any("Polarised parts" in s for s in owner_report.every_entry(report[owner_report.KEY]))
    assert "D1 pad" not in str(report["items"]["board_gate"])
