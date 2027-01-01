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


CAP = {"lib": "Lib:CP_Test"}
KA = ("K", "A")


def test_a_capacitor_with_its_plus_pad_on_the_lower_net_is_said(tmp_path: Path) -> None:
    report = check(tmp_path, part("C1", "GND", "+5V", drawn=PLUS_AT_1, **CAP),
                   part("C2", "+5V", "GND", drawn=PLUS_AT_1, y=110, **CAP),
                   part("C3", "+3V3", "+12V", drawn=PLUS_AT_1, y=120, **CAP),
                   part("C4", "GND", "-5V", drawn=PLUS_AT_1, y=130, **CAP))
    assert said(report, "circuit") == [("C1", "1", "GND"), ("C3", "1", "+3V3")]
    assert report["polarised"] == 4 and not report["not_judged"]


def test_nets_that_give_no_order_are_not_judged(tmp_path: Path) -> None:
    report = check(tmp_path, part("C1", "SIG_A", "GND", drawn=PLUS_AT_1, **CAP),
                   part("C2", "VCC", "+5V", drawn=PLUS_AT_1, y=110, **CAP))
    assert not said(report, "circuit")
    assert [n["reference"] for n in report["not_judged"]] == ["C1", "C2"]


def test_a_diode_straight_across_the_rails_the_wrong_way_is_said(tmp_path: Path) -> None:
    report = check(tmp_path, part("D1", "GND", "+5V", KA, BAR_AT_1), part("D2", "+5V", "GND", KA, BAR_AT_1, y=110),
                   part("D3", "+5V", "GND", KA, BAR_AT_1, lib="Lib:LED_Test", y=120),
                   part("D4", "GND", "+5V", KA, BAR_AT_1, lib="Lib:LED_Test", y=130),
                   part("D5", "GND", "-5V", KA, BAR_AT_1, y=140), part("D6", "-5V", "GND", KA, BAR_AT_1, y=150))
    assert said(report, "circuit") == [("D1", "1", "GND"), ("D3", "1", "+5V"), ("D6", "1", "-5V")]


def test_one_diode_turned_against_its_like_is_said(tmp_path: Path) -> None:
    nodes = [part(f"D{i}", "GND", f"SIG{i}", KA, BAR_AT_1, y=100 + 10 * i) for i in (1, 2)]
    report = check(tmp_path, *nodes, part("D3", "SIG3", "GND", KA, BAR_AT_1, y=130))
    assert said(report, "circuit") == [("D3", "2", "GND")]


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
    parts = polarity_check.item(write_layer.load(passive.board(tmp_path / "again", unnamed)))["parts"]
    state, reason = parts[-1]
    assert state == "incomplete" and reason.kind == owner_report.NOT_KNOWN and "1 of 1" in reason and "D1" in reason


def test_the_pre_order_check_says_each_line_and_leaves_the_verdict(tmp_path: Path) -> None:
    pcb = passive.board(tmp_path, part("D1", "GND", "+5V", KA, BAR_AT_1), part("D2", "SIG", "GND", drawn=BAR_AT_1, y=110))
    report = run_pre_order_check(pcb, tmp_path / "out", parity="skip", parity_reason="a test board without a schematic")
    item = report["items"]["polarity"]
    assert item["state"] == report["states"]["polarity"] == "incomplete"
    assert any("D1 pad 1 (GND)" in r and "+5V" in r for r in item["reasons"])
    assert any("D1 pad 1 (GND)" in line_ for line_ in report["small_or_to_judge"])
    assert any("D2" in line_ for line_ in report["not_known"])
    assert any("Polarised parts" in s for s in owner_report.every_entry(report[owner_report.KEY]))
    assert "D1 pad" not in str(report["items"]["board_gate"])
