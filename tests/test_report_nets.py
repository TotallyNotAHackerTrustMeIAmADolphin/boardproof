"""The net of a DRC report item, as the board file names it (src/boardproof/report_nets.py, issue 593)."""

from __future__ import annotations

import pytest

from boardproof.report_nets import BoardNets, printed

from tests._table import pick

ESCAPED = {
    "slash": "/", "dblquote": '"', "quote": "'", "lt": "<", "gt": ">", "backslash": "\\", "bar": "|", "comma": ",",
    "colon": ":", "space": " ", "dollar": "$", "tab": "\t", "return": "\n", "brace": "{",
}
# file name -> what kicad-cli prints; the real kicad-cli confirms every row below
PRINTED = {f"A{{{word}}}B": f"A{char}B" for word, char in ESCAPED.items()} | {
    "/VPP{slash}MCLR": "/VPP/MCLR",
    "T{slash}{slash}U": "T//U",
    "{dot}x": "{dot}x",  # no escape word of KiCad
    "{SLASH}x": "{SLASH}x",
    "X{slash": "X{slash",
    "{brace}slash}": "{slash}",  # one pass, not two
    "P_{slash}Q": "P_{slash}Q",  # behind ~ ^ _ $ the brace opens markup
    "P^{slash}Q": "P^{slash}Q",
    "P~{slash}Q": "P~{slash}Q",
    "P${slash}Q": "P${slash}Q",
    "~{R{slash}W}": "~{R/W}",
    "D[0]": "D[0]",
    "I[J": "I[J",
    "G]H": "G]H",
    "{slash}": "/",
}


@pytest.mark.parametrize(("name", "text"), pick(PRINTED.items(), 12))
def test_a_name_is_printed_as_kicad_prints_it(name: str, text: str) -> None:
    assert printed(name) == text


def _item(text: str, uuid: str = "x") -> dict:
    return {"uuid": uuid, "description": text}


def test_two_nets_that_print_alike_are_told_apart_only_by_uuid() -> None:
    both = BoardNets({"A/B", "A{slash}B", "C"}, {"u1": "A{slash}B"})
    assert both.of_item(_item("Pad 1 [A/B] of R1")) is None
    assert both.of_item(_item("Pad 1 [A/B] of R1", "u1")) == "A{slash}B"
    assert both.of_item(_item("Pad 1 [C] of R1")) == "C"
    assert both.of_entry({"items": [_item("Pad 1 [A/B] of R1", "u1"), _item("Pad 1 [A/B] of R2")]}) is None


@pytest.mark.parametrize("text", [
    "",
])
def test_a_text_without_exactly_one_net_of_the_board_is_unknown(text: str) -> None:
    assert BoardNets({"GND", "VCC", ""}).of_item(_item(text)) is None


# other nets of the board, each named like a stretch of a text below that holds KiCad's own [GND]
LONGER = ("GND] en x", "N [GND], U1", "N [GND], viite U1", "N의 PTH 패드[GND]U1", "x '[GND]' y")


@pytest.mark.parametrize(("text", "net"), [
    ("Rectángulo[D[0]] en F.Cu", "D[0]"),  # no space around it, but inside no longer name
])
def test_a_bracketed_part_of_a_longer_name_is_left_out_only_when_it_cannot_be_kicads_own_bracket(text: str, net: str | None) -> None:
    nets = BoardNets({"D[0]", "0", "I[J", "J", "G]H", "G", "[AB]", "AB", "GND", "N [GND] of U1", "0] x", *LONGER})
    assert nets.of_item(_item(text)) == net


@pytest.mark.parametrize("entry", [
    None,
])
def test_an_entry_not_on_one_known_net_is_unknown(entry) -> None:
    nets = BoardNets({"GND", "VCC"})
    assert nets.of_entry(entry) is None
    assert nets.of_entry({"items": [_item("Pad 1 [GND] of R1"), _item("Zone [GND] on F.Cu")]}) == "GND"


def test_a_uuid_on_a_net_the_board_does_not_have_is_unknown() -> None:
    assert BoardNets({"GND"}, {"u": "OLD"}).of_item(_item("Pad 1 [GND] of R1", "u")) is None
