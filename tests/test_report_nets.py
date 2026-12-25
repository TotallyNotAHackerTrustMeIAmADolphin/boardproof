"""The net of a DRC report item, as the board file names it (src/boardproof/report_nets.py, issue 593)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import report_nets, verify_board, write_layer
from boardproof.kicad_cli import run_drc
from boardproof.report_nets import BoardNets, printed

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


@pytest.mark.parametrize(("name", "text"), PRINTED.items())
def test_a_name_is_printed_as_kicad_prints_it(name: str, text: str) -> None:
    assert printed(name) == text


def _board(path: Path, names: list[str]) -> Path:
    """One footprint pair per net, unrouted: kicad-cli lists one open link per net."""
    parts = []
    for i, name in enumerate(names):
        net = write_layer.serialise(write_layer.string(name))
        for j in (0, 1):
            uid = f"00000000-0000-4000-8{j}00-{i:011d}"
            parts.append(
                f'(footprint "T:P" (layer "F.Cu") (uuid "{uid}0") (at {10 + 10 * j} {10 + 3 * i}) '
                f'(fp_text reference "R{i}_{j}" (at 0 0) (layer "F.SilkS") (uuid "{uid}1")) '
                f'(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net {net}) (uuid "{uid}2")))'
            )
    root = parse_string(
        '(kicad_pcb (version 20260206) (generator "pcbnew") (generator_version "10.0") (general (thickness 1.6)) '
        '(paper "A3") (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (5 "F.SilkS" user) (25 "Edge.Cuts" user)) (setup) '
        + " ".join(parts) + ")"
    )
    write_layer.save(root, path)
    return path


def test_every_link_of_a_real_report_is_traced_to_the_name_in_the_file(tmp_path: Path) -> None:
    names = list(PRINTED)
    pcb = _board(tmp_path / "names.kicad_pcb", names)
    entries = run_drc(pcb)["unconnected_items"]
    nets = BoardNets.of_board(write_layer.load(pcb))
    assert nets.names == set(names)
    got = {}
    for entry in entries:
        row = round((entry["items"][0]["pos"]["y"] - 10) / 3)  # the position, not the text, says which net it is
        got[names[row]] = (nets.of_entry(entry), entry["items"][0]["description"])
    assert {name: net for name, (net, _text) in got.items()} == {name: name for name in names}
    assert all(f"[{PRINTED[name]}]" in text for name, (_net, text) in got.items())


def _item(text: str, uuid: str = "x") -> dict:
    return {"uuid": uuid, "description": text}


def test_two_nets_that_print_alike_are_told_apart_only_by_uuid() -> None:
    both = BoardNets({"A/B", "A{slash}B", "C"}, {"u1": "A{slash}B"})
    assert both.of_item(_item("Pad 1 [A/B] of R1")) is None
    assert both.of_item(_item("Pad 1 [A/B] of R1", "u1")) == "A{slash}B"
    assert both.of_item(_item("Pad 1 [C] of R1")) == "C"
    assert both.of_entry({"items": [_item("Pad 1 [A/B] of R1", "u1"), _item("Pad 1 [A/B] of R2")]}) is None


@pytest.mark.parametrize("text", [
    "Pad 1 [VCC] of [GND] on F.Cu",  # a footprint called [GND]: which text is the net is unknown
    "Pad 1 [NOPE] of R1",
    "Pad 1 [] of R1",
    "Pad 1 of R1",
    "",
])
def test_a_text_without_exactly_one_net_of_the_board_is_unknown(text: str) -> None:
    assert BoardNets({"GND", "VCC", ""}).of_item(_item(text)) is None


# other nets of the board, each named like a stretch of a text below that holds KiCad's own [GND]
LONGER = ("GND] en x", "N [GND], U1", "N [GND], viite U1", "N의 PTH 패드[GND]U1", "x '[GND]' y")


@pytest.mark.parametrize(("text", "net"), [
    ("Pad 1 [D[0]] of J1", "D[0]"),
    ("Pad 1 [0] of J1", "0"),
    ("Pad 1 [[AB]] of J1", "[AB]"),
    ("Pad 1 [I[J] of J1", "I[J"),
    ("Pad 1 [G]H] of J1", None),  # G or G]H: what follows the net differs by language, so it tells nothing
    ("Pad 1 [D[0]] of [0]", None),  # a footprint called [0]
    ("Pad [N [GND] of U1] on F.Cu", None),  # pad "[N" of "U1]" on GND, or a pad without a number on the long name
    ("[0] x]", None),  # Hindi via texts begin with the net
    ("Aikštelė [N [GND], U1], ant F.Cu", None),  # Lithuanian, Finnish: a comma follows the net
    ("Pad [N [GND], viite U1], taso F.Cu", None),
    ("[N의 PTH 패드[GND]U1]", None),  # Korean: a syllable right before the net, the reference right behind it
    ("Pad [x '[GND]' y] of J1", None),  # Finnish via texts: quotes around the net
    ("Rectángulo[GND] en x]", None),  # Mexican Spanish: a shape's net touches the word, the layer is called "x]"
    ("Rectángulo[D[0]] en F.Cu", "D[0]"),
    ("Pad 1 [AB] of R[GND] on F.Cu", None),  # a footprint called R[GND]: the first name does not contain the second
    ("Pad 1[GND]", "GND"),  # no space around it, but inside no longer name
])
def test_a_bracketed_part_of_a_longer_name_is_left_out_only_when_it_cannot_be_kicads_own_bracket(text: str, net: str | None) -> None:
    nets = BoardNets({"D[0]", "0", "I[J", "J", "G]H", "G", "[AB]", "AB", "GND", "N [GND] of U1", "0] x", *LONGER})
    assert nets.of_item(_item(text)) == net


@pytest.mark.parametrize("entry", [
    None, {}, {"items": None}, {"items": []}, {"items": [None]}, {"items": [{"description": None}]},
    {"items": [_item("Pad 1 [GND] of R1"), _item("Pad 1 [VCC] of R2")]},
    {"items": [_item("Pad 1 [GND] of R1"), _item("Pad 1 of R2")]},
])
def test_an_entry_not_on_one_known_net_is_unknown(entry) -> None:
    nets = BoardNets({"GND", "VCC"})
    assert nets.of_entry(entry) is None
    assert nets.of_entry({"items": [_item("Pad 1 [GND] of R1"), _item("Zone [GND] on F.Cu")]}) == "GND"


def test_a_uuid_on_a_net_the_board_does_not_have_is_unknown() -> None:
    assert BoardNets({"GND"}, {"u": "OLD"}).of_item(_item("Pad 1 [GND] of R1", "u")) is None


def test_no_module_beside_the_gate_reads_a_net_with_the_gates_own_token_reader() -> None:
    """``verify_board._net_of`` gave the printed text, which is not the name in the file: comparing the two proved
    an open pad connected (issue 593). The gate itself uses ``BoardNets`` since issue 605, and the reader is gone. Sees a call or reference by that name, not one built from strings."""
    source = Path(report_nets.__file__).parent
    users = {
        path.name
        for path in source.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if (isinstance(node, ast.Attribute) and node.attr == "_net_of" and getattr(node.value, "id", "") in ("gate", "verify_board"))
        or (isinstance(node, ast.ImportFrom) and node.module == "boardproof.verify_board" and any(a.name == "_net_of" for a in node.names))
    }
    assert users == set() and not hasattr(verify_board, "_net_of")
