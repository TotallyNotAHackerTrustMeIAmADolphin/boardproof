"""The rules of ``schematic_parity`` that need no kicad-cli: which net counts as only renamed, and which
custom rule can tell two names apart (issue 592). The behaviour on real boards is in
``test_verify_board_parity_findings.py``."""

from __future__ import annotations

import pytest

from boardproof import dru, schematic_parity
from boardproof.schematic_parity import Pad, Renamed, _reads_net_names, _wired_differently, board_pads, rename_nets, renamed_nets, rules_tell_apart

NETS = {"VCC": {("J1", "1"), ("R1", "1")}, "GND": {("J1", "2"), ("D1", "1")}}
PARTS = {"J1", "R1", "D1"}


def _pads(nets: dict[str, list[tuple[str, str]]], left_out: tuple[str, ...] = ()) -> list[Pad]:
    return [Pad("", key, net, key[0] not in left_out) for net, keys in nets.items() for key in keys]


GND = [("J1", "2"), ("D1", "1")]


@pytest.mark.parametrize(
    "board, expected",
    [
        ({"VBUS": [("J1", "1"), ("R1", "1")], "GND": GND}, {"VBUS": "VCC"}),
        ({"VBUS": [("J1", "1")], "GND": [*GND, ("R1", "1")]}, {}),  # R1 is on another net
        ({"VBUS": [("J1", "1")], "VBUS2": [("R1", "1")], "GND": GND}, {}),  # the net fell apart
        ({"VBUS": [("J1", "1"), ("R1", "1"), *GND]}, {}),  # two nets became one
        ({"VBUS": [("J1", "1"), ("R1", "1"), ("R1", "3")], "GND": GND}, {}),  # a pad the schematic has not
        # Two pads with one number, the second on another net or on none: that pad is wired differently.
        ({"VBUS": [("J1", "1"), ("R1", "1")], "GND": [*GND, ("R1", "1")]}, {}),
        ({"VBUS": [("J1", "1"), ("R1", "1")], "": [("R1", "1")], "GND": GND}, {}),
        ({"GND": [("J1", "1"), ("R1", "1")], "VCC": GND}, {}),  # the names of other nets of the schematic
        ({"": [("J1", "1"), ("R1", "1")], "GND": GND}, {}),  # no net is no name
    ],
)
def test_only_the_same_pads_under_a_free_name_are_a_renamed_net(board, expected) -> None:
    assert renamed_nets(_pads(board), NETS) == {name: Renamed(other, other) for name, other in expected.items()}


def test_a_part_that_is_not_compared_does_not_count() -> None:
    board = {"VBUS": [("J1", "1"), ("R1", "1"), ("H1", "1")], "GND": GND}

    assert renamed_nets(_pads(board, left_out=("H1",)), NETS) == {"VBUS": Renamed("VCC", "VCC")}
    assert renamed_nets(_pads(board), NETS) == {}


def test_two_pads_of_one_open_pin_have_a_net_each() -> None:
    """KiCad names them ``unconnected-(..)`` and ``unconnected-(..)_1``. A net with a name of its own is not open."""
    pin = {("U1", "5")}
    board = _pads({"old": [("U1", "5")], "old_1": [("U1", "5")]})

    assert renamed_nets(board, {"unconnected-(U1-NC-Pad5)": pin}) == {
        "old": Renamed("unconnected-(U1-NC-Pad5)", "unconnected-(U1-NC-Pad5)"),
        "old_1": Renamed("unconnected-(U1-NC-Pad5)", "unconnected-(U1-NC-Pad5)_1"),
    }
    assert renamed_nets(board, {"TEST": pin}) == {}
    half = _pads({"old": [("U1", "5")]})  # of two stacked open pins only one has a pad
    assert renamed_nets(half, {"unconnected-(U1-NC-Pad5)": {("U1", "5"), ("U1", "6")}}) == {}


@pytest.mark.parametrize(
    "board, wrong",
    [
        ({"VCC": [("J1", "1"), ("R1", "1")], "GND": GND}, []),
        ({"VBUS": [("J1", "1"), ("R1", "1")], "GND": GND}, []),  # renamed
        ({"VCC": [("J1", "1"), ("R1", "1")], "GND": [("J1", "2")], "GND_1": [("D1", "1")]}, [("D1", "1")]),
        ({"VCC": [("J1", "1"), ("R1", "1")], "GND": [("J1", "2")], "": [("D1", "1")]}, [("D1", "1")]),
        ({"VCC": [("J1", "1"), ("R1", "1"), ("R1", "9")], "GND": GND}, [("R1", "9")]),  # no such pin
        ({"VCC": [("J1", "1"), ("R1", "1"), ("X9", "1")], "GND": GND}, []),  # a part KiCad lists as extra
    ],
)
def test_every_pad_on_another_net_is_found(board, wrong) -> None:
    pads = _pads(board)

    assert [p.key for p in _wired_differently(pads, NETS, PARTS, renamed_nets(pads, NETS))] == wrong


def test_the_second_pad_of_an_open_pin_is_as_kicad_names_it() -> None:
    nets, pin = {"NC": {("U1", "5")}, "VCC": {("U1", "6")}}, [("U1", "5")]

    assert _wired_differently(_pads({"NC": pin, "NC_1": pin, "VCC": [("U1", "6")]}), nets, {"U1"}, {}) == []
    stacked = {"unconnected-(U1-GL-Pad5)": {("U1", "5"), ("U1", "6")}}
    apart = {"unconnected-(U1-GL-Pad5)": pin, "unconnected-(U1-GL-Pad5)_2": [("U1", "6")]}
    assert _wired_differently(_pads(apart), stacked, {"U1"}, {}) == []
    joined = _pads({"NC": pin, "NC_1": [*pin, ("U1", "6")]})
    assert {p.key for p in _wired_differently(joined, nets, {"U1"}, {})} == {("U1", "5"), ("U1", "6")}


def test_the_pads_kicad_compares() -> None:
    """The first footprint of a reference, whatever its attribute; no NPTH and no aperture without copper."""
    from kicad_tools.sexp import parse_string

    def part(ref: str, attr: str, *pads: str) -> str:
        return f'(footprint "x" (attr {attr}) (property "Reference" "{ref}") {" ".join(pads)})'

    one = '(pad "1" smd rect (layers "F.Cu" "F.Mask") (net "A") (uuid "AB"))'
    hole = '(pad "2" np_thru_hole circle (layers "*.Cu") (net "B"))'
    aperture = '(pad "3" smd rect (layers "F.Paste") (net "C"))'
    root = parse_string("(kicad_pcb " + " ".join([
        part("R1", "smd board_only", one, hole, aperture), part("R1", "smd board_only", one), part("H1", "board_only", one),
    ]) + ")")

    assert board_pads(root, {"R1"}) == [
        Pad("ab", ("R1", "1"), "A", True), Pad("ab", ("R1", "1"), "A", False), Pad("ab", ("H1", "1"), "A", False),
    ]


def test_a_net_is_renamed_in_every_form_kicad_writes() -> None:
    from kicad_tools.sexp import parse_string

    text = (
        '(kicad_pcb (net 0 "") (net 1 "{0}") (net 2 "B") (footprint "x" (pad "A" smd rect (net 1 "{0}")) (pad "2" smd rect (net "{0}")))'
        ' (segment (net 1)) (segment (net "{0}")) (zone (net 1) (net_name "{0}")) (zone (net "{0}")) (gr_text "A"))'
    )
    root = parse_string(text.format("A"))

    rename_nets(root, {"A": "/x/A"})

    assert root.to_string() == parse_string(text.format("/x/A")).to_string()


def test_kicad_grades_the_second_pad_of_an_open_pin_under_kicads_name(monkeypatch, tmp_path) -> None:
    from kicad_tools.sexp import parse_string

    pads = " ".join(f'(pad "5" smd rect (layers "F.Cu") (net "{net}") (uuid "{net}"))' for net in ("old", "old_1"))
    root = parse_string(f'(kicad_pcb (footprint "x" (property "Reference" "U1") {pads}))')
    monkeypatch.setattr(schematic_parity.write_layer, "load", lambda _path: root)
    monkeypatch.setattr(schematic_parity, "schematic_nets", lambda *_: ({"unconnected-(U1-NC-Pad5)": {("U1", "5")}}, {"U1"}))
    asked: list[dict[str, str]] = []

    schematic_parity.grade(
        [{}], tmp_path, tmp_path, lambda: {"net_settings": {"classes": [{"name": "Default"}]}}, lambda: None,
        lambda names: asked.append(names) or [],
    )

    assert asked == [{"old": "unconnected-(U1-NC-Pad5)", "old_1": "unconnected-(U1-NC-Pad5)_1"}]


def _rule(body: str):
    rules, _version, problems = dru.parse(f'(version 1)\n(rule "r" {body})')
    assert all(isinstance(p, dru.Unread) for p in problems)  # a condition dru.parse does not know keeps its text (issue 571)
    return rules[0]


@pytest.mark.parametrize(
    "condition",
    [
        "A.NetName == 'VCC'", "B.netname != 'x'", "A.Net == B.Net", "A.Type == 'Via' && A.NetName == 'VCC'",
        "A.inDiffPair('USB')", "AB.isCoupledDiffPair()", "A.fromTo('U1-1','U2-1')", "A.Type == '${KIND}'",
        "A.someNewFunction('x')", "A.hasNetclass('HV') || NetName == 'x'",
    ],
)
def test_a_condition_that_may_read_a_net_name_is_seen(condition: str) -> None:
    assert _reads_net_names(_rule(f'(condition "{condition}") (constraint clearance (min 1mm))'))


@pytest.mark.parametrize(
    "condition",
    [
        "A.NetClass == 'HV' && B.NetClass != A.NetClass", "A.hasNetclass('NetName')", "A.Type == 'Via' && L == 'F.Cu'",
        "A.insideArea('x') || A.enclosedByArea('y')", "A.Width > 0.5mm", "A.memberOfFootprint('U1')",
        "A.Pad_Type == 'Through-hole' && A.isPlated()", "A.existsOnLayer('F.Cu')",
    ],
)
def test_a_condition_that_reads_no_net_name_is_not_refused(condition: str) -> None:
    assert not _reads_net_names(_rule(f'(condition "{condition}") (constraint clearance (min 1mm))'))


@pytest.mark.parametrize("constraint", ["diff_pair_gap (min 0.1mm)", "diff_pair_uncoupled (max 5mm)", "skew (max 1mm)"])
def test_a_constraint_on_pairs_reads_the_names(constraint: str) -> None:
    assert _reads_net_names(_rule(f"(constraint {constraint})"))


def test_an_assertion_that_may_read_a_net_name_is_seen() -> None:
    assert _reads_net_names(_rule("(constraint assertion \"A.NetName != 'VCC'\")"))
    assert _reads_net_names(_rule("(condition \"A.Type == 'Via'\") (constraint assertion \"A.NetName != 'VCC'\")"))
    assert not _reads_net_names(_rule("(constraint assertion \"A.Width >= 2mm\")"))


def _apart(project: dict, text: str | None = None) -> list[str]:
    settings = {"net_settings": {"classes": [{"name": "Default"}], **project}}
    return rules_tell_apart({"VBUS": Renamed("VCC", "VCC")}, settings, text)


def test_a_rules_file_that_is_not_fully_read_does_not_prove_a_rename() -> None:
    assert _apart({}, "(version 1)\n(rule ") != []
    assert _apart({}, "(version 1)\n") == []


def test_a_pattern_that_cannot_be_read_does_not_prove_a_rename() -> None:
    reasons = _apart({"netclass_patterns": [{"netclass": "Default", "pattern": "(?i)vcc"}]})

    assert len(reasons) == 1 and "could not be compared" in reasons[0]
