"""find_default_class_power_nets: power-like nets left in the Default net class (GitHub issue 539).

Boards: the ``simple_led`` project (Default track width 0.25) with its footprints replaced by hand-made ones, added through
the write layer (tests/test_track_jogs.py).
"""

from __future__ import annotations

import shutil
from itertools import count
from pathlib import Path

import pytest
from tests import _kicad_faults as faults

from kicad_tools.sexp import parse_string

from boardproof import board_rules, default_class_nets, output_detail, write_layer

FIXTURES = Path(__file__).parent / "fixtures"
_N = count(1)


def _uid() -> str:
    return f"00000000-0000-4000-8000-{next(_N):012d}"


def fp(ref: str, pads: list[tuple], value: str = "X", desc: str = "") -> tuple:
    """pads: (number, net, pintype or None[, pinfunction])"""
    return ("fp", ref, pads, value, desc)


def seg(net: str, width: float = 0.25, kind: str = "segment") -> tuple:
    return (kind, net, width)


def board(tmp_path: Path, *items: tuple, classes: list[dict] | None = None, patterns: list[tuple] | None = None) -> Path:
    dest = tmp_path / "board"
    dest.mkdir(parents=True)
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_prl"):
        shutil.copy(FIXTURES / f"simple_led{suffix}", dest / f"b{suffix}")
    pcb = dest / "b.kicad_pcb"
    root = write_layer.load(pcb)
    for node in [c for c in root.children if not c.is_atom and c.name in ("footprint", "net")]:
        root.remove(node)
    nets: dict[str, int] = {}
    for item in items:
        for name in [p[1] for p in item[2]] if item[0] == "fp" else [item[1]]:
            if name:
                nets.setdefault(name, len(nets) + 1)
    root.append(parse_string('(net 0 "")'))
    for name, number in nets.items():
        root.append(parse_string(f'(net {number} "{name}")'))
    for i, item in enumerate(items):
        y = 80 + i * 0.3
        if item[0] == "fp":
            _, ref, pads, value, desc = item
            text = "".join(
                f'(pad "{p[0]}" smd rect (at {j} 0) (size 0.5 0.5) (layers "F.Cu") '
                + (f'(net {nets[p[1]]} "{p[1]}") ' if p[1] else "")
                + (f'(pinfunction "{p[3]}") ' if len(p) > 3 else "")
                + (f'(pintype "{p[2]}") ' if p[2] else "")
                + f'(uuid "{_uid()}"))'
                for j, p in enumerate(pads)
            )
            root.append(parse_string(
                f'(footprint "lib:x" (layer "F.Cu") (uuid "{_uid()}") (at 140 {y}) '
                f'(property "Reference" "{ref}" (at 0 0) (layer "F.SilkS") (uuid "{_uid()}")) '
                f'(property "Value" "{value}" (at 0 1) (layer "F.Fab") (uuid "{_uid()}")) '
                f'(property "Description" "{desc}" (at 0 2) (layer "F.Fab") (uuid "{_uid()}")) {text})'
            ))
        else:
            kind, net, width = item
            mid = f"(mid 141 {y + 0.1}) " if kind == "arc" else ""
            root.append(parse_string(
                f'({kind} (start 140 {y}) {mid}(end 142 {y}) (width {width}) (layer "F.Cu") (net {nets[net]}) (uuid "{_uid()}"))'
            ))
    write_layer.save(root, pcb)
    if classes or patterns:
        project = pcb.with_suffix(".kicad_pro")
        data = board_rules._read_project(project)
        base = data["net_settings"]["classes"][0]
        data["net_settings"]["classes"] += [{**base, **c} for c in classes or []]
        data["net_settings"]["netclass_patterns"] = [{"netclass": c, "pattern": p} for p, c in patterns or []]
        board_rules._write_project(project, data)
    return pcb


def passive(ref: str, *nets: str) -> tuple:
    return fp(ref, [(str(i + 1), n, "passive") for i, n in enumerate(nets)])


def find(pcb: Path, **kw) -> dict:
    return default_class_nets.find_default_class_power_nets(pcb, **kw)


def by_net(out: dict) -> dict[str, dict]:
    return {f["net"]: f for f in out["findings"]}


@pytest.mark.parametrize(
    "net,kind",
    [
        ("+3V3", "supply"), ("VCC", "supply"), ("/pwr/VBUS", "supply"), ("+BATT", "supply"), ("/VIN_A", "supply"),
        ("GND", "ground"), ("/PGND", "ground"), ("/HO", "gate_drive"), ("/Q1_GATE", "gate_drive"),
        ("Net-(Q1-G)", "gate_drive"), ("/SW_NODE", "switch"), ("Net-(U3-SW)", "switch"), ("/PHASE_A", "switch"),
        ("/ISENSE_P", "sense"), ("/VBAT_SNS", "sense"),
    ],
)
def test_a_power_like_name_in_the_default_class_is_found_with_its_kind(tmp_path: Path, net: str, kind: str) -> None:
    out = find(board(tmp_path, passive("R1", net, "/LED_A"), seg(net), seg("/LED_A")))
    assert out["status"] == "findings", out
    assert list(by_net(out)) == [net]
    found = by_net(out)[net]
    assert found["kind"] == kind and found["track_widths_mm"] == [0.25] and found["default_width_mm"] == 0.25


@pytest.mark.parametrize("net", ["/SWDIO", "/SWCLK", "/SW_CLK", "/BOOT0", "/GATEWAY_IP", "/SENSOR_SDA", "/LED_A", "Net-(R1-Pad2)"])
def test_a_signal_name_is_not_power_like(tmp_path: Path, net: str) -> None:
    out = find(board(tmp_path, passive("R1", net, "/LED_B"), seg(net)))
    assert out["status"] == "none_found", out
    assert out["summary"]["coverage_complete"] is True and out["summary"]["nets"] == 2


def test_a_net_in_a_class_is_counted_and_not_listed(tmp_path: Path) -> None:
    pcb = board(tmp_path, passive("R1", "+24V", "/LED_A"), seg("+24V", 1.0),
                classes=[{"name": "Power", "track_width": 1.0}], patterns=[("+24V", "Power")])
    out = find(pcb)
    assert out["status"] == "none_found", out
    assert out["summary"]["power_like_nets"] == 1 and out["summary"]["power_like_nets_in_a_class"] == 1


def test_a_pattern_naming_an_undefined_class_leaves_the_net_in_default(tmp_path: Path) -> None:
    out = find(board(tmp_path, passive("R1", "+24V", "/LED_A"), patterns=[("+24V", "Missing")]))
    assert by_net(out)["+24V"]["assigned_undefined_classes"] == ["Missing"]


def test_a_legacy_assignment_counts_as_classed(tmp_path: Path) -> None:
    pcb = board(tmp_path, passive("R1", "+24V", "/LED_A"), classes=[{"name": "Power", "track_width": 1.0}])
    project = pcb.with_suffix(".kicad_pro")
    data = board_rules._read_project(project)
    data["net_settings"]["netclass_assignments"] = {"+24V": "Power"}
    board_rules._write_project(project, data)
    assert find(pcb)["status"] == "none_found"


def test_a_power_pin_makes_an_unnamed_net_power_like(tmp_path: Path) -> None:
    pcb = board(tmp_path, fp("U1", [("1", "/RAIL", "power_out"), ("2", "/LED_A", "output")]),
                passive("R1", "/RAIL", "/LED_A"))
    found = by_net(find(pcb))
    assert list(found) == ["/RAIL"] and found["/RAIL"]["kind"] == "power_pin"
    assert "U1.1 power_out" in " ".join(found["/RAIL"]["basis"])


def test_every_pad_of_a_driver_or_regulator_part_counts_and_the_part_is_named(tmp_path: Path) -> None:
    pcb = board(
        tmp_path,
        fp("U1", [("1", "/A", "output"), ("2", "/B", "passive")], desc="Half-bridge gate driver"),
        fp("U2", [("1", "/C", "passive")], value="LM317 voltage regulator"),
        fp("J1", [("1", "/D", "passive")], desc="to the gate driver"),
        fp("U3", [("1", "/E", "passive")], desc="RS485 line driver"),
        fp("U4", [("1", "/F", "passive")]),
    )
    out = find(pcb, driver_refs=["U4"])
    assert sorted(by_net(out)) == ["/A", "/B", "/C", "/F"], out
    assert {f["kind"] for f in out["findings"]} == {"driver_part"}
    assert [p["ref"] for p in out["driver_parts"]] == ["U1", "U2", "U4"]


def test_a_thin_net_with_a_wider_power_like_sibling_is_found_and_told_the_siblings_class(tmp_path: Path) -> None:
    # OUT2 has no power-like name, pin or part: only its stem sibling OUT1 (a power pin, classed wide) marks it
    pcb = board(tmp_path, fp("U1", [("1", "/OUT1", "power_out")]), passive("R1", "/OUT1", "/OUT2"),
                seg("/OUT1", 1.0), seg("/OUT2"), classes=[{"name": "HiCur", "track_width": 1.0}], patterns=[("/OUT1", "HiCur")])
    found = by_net(find(pcb))
    assert list(found) == ["/OUT2"], found
    assert found["/OUT2"]["kind"] == "sibling_width" and found["/OUT2"]["suggested_class"] == "HiCur"
    assert found["/OUT2"]["wider_sibling"] == {"net": "/OUT1", "width_mm": 1.0, "class": "HiCur"}


def test_a_classed_wider_sibling_that_is_not_power_like_marks_nothing(tmp_path: Path) -> None:
    pcb = board(tmp_path, passive("R1", "/USB_D1", "/USB_D2"), seg("/USB_D1", 1.0), seg("/USB_D2"),
                classes=[{"name": "USB", "track_width": 1.0}], patterns=[("/USB_D1", "USB")])
    assert find(pcb)["status"] == "none_found"


@pytest.mark.parametrize("thin,wide", [("+3V3", "+24V"), ("AGND", "PGND"), ("Net-(Q1-G)", "Net-(Q2-G)"), ("/HO", "/LO")])
def test_a_wider_net_of_the_same_kind_but_another_name_is_no_sibling(tmp_path: Path, thin: str, wide: str) -> None:
    pcb = board(tmp_path, passive("R1", thin, wide), seg(thin), seg(wide, 1.0),
                classes=[{"name": "HV48", "track_width": 1.0}], patterns=[(wide.replace("(", "*").replace(")", "*"), "HV48")])
    found = by_net(find(pcb))[thin]
    assert found["wider_sibling"] is None and found["suggested_class"] != "HV48", found


def test_nets_on_different_sheets_are_siblings_only_when_the_whole_name_differs_in_digits(tmp_path: Path) -> None:
    pcb = board(tmp_path, passive("R1", "/CH1/HO", "/CH2/HO"), passive("R2", "/a/LO", "/b/LO"),
                seg("/CH1/HO", 1.0), seg("/CH2/HO"), seg("/a/LO", 1.0), seg("/b/LO"))
    found = by_net(find(pcb))
    assert found["/CH2/HO"]["wider_sibling"]["net"] == "/CH1/HO" and found["/b/LO"]["wider_sibling"] is None


@pytest.mark.parametrize("a,b,sibling", [("/HO_U", "/HO_V", True), ("/HO_H", "/HO_L", False)])
def test_only_a_phase_letter_or_digits_may_differ(tmp_path: Path, a: str, b: str, sibling: bool) -> None:
    found = by_net(find(board(tmp_path, passive("R1", a, b), seg(a, 1.0), seg(b))))
    assert (found[b]["wider_sibling"] is not None) is sibling, found


def test_a_sibling_classed_wide_but_unrouted_marks_the_thin_net(tmp_path: Path) -> None:
    pcb = board(tmp_path, fp("U1", [("1", "/OUT1", "power_out")]), passive("R1", "/OUT1", "/OUT2"), seg("/OUT2"),
                classes=[{"name": "HiCur", "track_width": 1.0}], patterns=[("/OUT1", "HiCur")])
    assert by_net(find(pcb))["/OUT2"]["wider_sibling"]["width_mm"] == 1.0


def test_an_ignored_sibling_marks_nothing(tmp_path: Path) -> None:
    pcb = board(tmp_path, fp("U1", [("1", "/OUT1", "power_out")]), passive("R1", "/OUT1", "/OUT2"), seg("/OUT1", 1.0),
                seg("/OUT2"), classes=[{"name": "HiCur", "track_width": 1.0}], patterns=[("/OUT1", "HiCur")])
    assert find(pcb, ignore_nets=["/OUT1"])["status"] == "none_found"


def test_one_wide_track_means_the_net_is_not_all_at_the_default_width(tmp_path: Path) -> None:
    pcb = board(tmp_path, fp("U1", [("1", "/OUT1", "power_out")]), passive("R1", "/OUT1", "/OUT2"),
                seg("/OUT1", 1.0), seg("/OUT2"), seg("/OUT2", 0.8))
    assert "/OUT2" not in by_net(find(pcb))


def test_a_sibling_that_is_not_power_like_does_not_count(tmp_path: Path) -> None:
    pcb = board(tmp_path, passive("R1", "/D0", "/D1"), seg("/D0", 0.5), seg("/D1"))
    assert find(pcb)["status"] == "none_found"


def test_a_wider_sibling_and_the_widths_are_reported_for_a_named_net(tmp_path: Path) -> None:
    pcb = board(tmp_path, passive("R1", "/HO1", "/HO2"), seg("/HO1", 0.8), seg("/HO2", 0.2), seg("/HO2", 0.25, "arc"))
    found = by_net(find(pcb))
    assert found["/HO2"]["wider_sibling"]["net"] == "/HO1" and found["/HO2"]["track_widths_mm"] == [0.2, 0.25]
    assert found["/HO2"]["tracks"] == 2 and found["/HO1"]["track_widths_mm"] == [0.8]


def test_the_suggested_class_is_an_existing_one_that_fits_the_kind_or_none(tmp_path: Path) -> None:
    pcb = board(tmp_path, passive("R1", "/HO", "+5V"), passive("R2", "/ISENSE", "/LED_A"),
                classes=[{"name": "GateDrive", "track_width": 0.5}, {"name": "Power", "track_width": 1.0}])
    found = by_net(find(pcb))
    assert found["/HO"]["suggested_class"] == "GateDrive" and found["+5V"]["suggested_class"] == "Power"
    assert found["/ISENSE"]["suggested_class"] is None and "define" in found["/ISENSE"]["suggested_basis"]
    assert found["/HO"]["track_widths_mm"] == [] and "unrouted" in found["/HO"]["line"]


def test_names_are_configurable(tmp_path: Path) -> None:
    pcb = board(tmp_path, passive("R1", "/HEATER", "+5V"), passive("R2", "/AUX", "/LED_A"))
    out = find(pcb, patterns={"supply": ["^HEAT"]}, power_nets=["/AUX"])
    assert sorted(by_net(out)) == ["/AUX", "/HEATER"], out
    out = find(pcb, ignore_nets=["+5V", "/NOPE"])
    assert out["status"] == "none_found" and out["ignored_nets"] == ["+5V"] and out["ignore_unmatched"] == ["/NOPE"]


@pytest.mark.parametrize("kw", [{"patterns": {"supplies": ["x"]}}, {"patterns": {"supply": ["("]}}, {"patterns": {"supply": "x"}},
                                {"power_nets": "x"}, {"ignore_nets": [1]}, {"driver_refs": "U1"}])
def test_bad_parameters_are_refused(tmp_path: Path, kw: dict) -> None:
    out = find(board(tmp_path, passive("R1", "+5V", "/A")), **kw)
    assert out["status"] == "error" and out["reason"]


def test_a_missing_board_is_an_error(tmp_path: Path) -> None:
    assert find(tmp_path / "no.kicad_pcb")["status"] == "error"


def _incomplete(out: dict, text: str) -> None:
    assert out["status"] == "incomplete", out
    assert text in " ".join(out["incomplete_reasons"]), out
    assert out["summary"]["coverage_complete"] is False


def test_a_board_without_its_own_project_file_is_incomplete(tmp_path: Path) -> None:
    pcb = board(tmp_path, passive("R1", "+5V", "/A"))
    pcb.with_suffix(".kicad_pro").rename(pcb.with_name("other.kicad_pro"))
    _incomplete(find(pcb), "no project file of its own (b.kicad_pro)")


@pytest.mark.parametrize("content", ["{", "{}", '{"net_settings": {"classes": []}}', "[]"])
def test_an_unreadable_or_classless_project_is_incomplete(tmp_path: Path, content: str) -> None:
    pcb = board(tmp_path, passive("R1", "+5V", "/A"))
    faults.rewrite_bytes(pcb.with_suffix(".kicad_pro"), lambda _: content.encode())
    assert find(pcb)["status"] == "incomplete"


def test_a_default_class_without_a_track_width_is_incomplete(tmp_path: Path) -> None:
    pcb = board(tmp_path, passive("R1", "+5V", "/A"), seg("+5V"))
    project = pcb.with_suffix(".kicad_pro")
    data = board_rules._read_project(project)
    del data["net_settings"]["classes"][0]["track_width"]
    board_rules._write_project(project, data)
    out = find(pcb)
    _incomplete(out, "track_width")
    assert by_net(out)["+5V"]["kind"] == "supply"


def test_a_pattern_this_tool_cannot_resolve_is_incomplete(tmp_path: Path) -> None:
    _incomplete(find(board(tmp_path, passive("R1", "+5V", "/A"), patterns=[("V{1}", "Power")])), "pattern")


@pytest.mark.parametrize("dru", [b"(version 1)\n(rule x", b"\xff\xfe"])
def test_an_unreadable_rules_file_is_incomplete(tmp_path: Path, dru: bytes) -> None:
    pcb = board(tmp_path, passive("R1", "+5V", "/A"))
    pcb.with_suffix(".kicad_dru").write_bytes(dru)
    _incomplete(find(pcb), "b.kicad_dru")


def test_a_track_width_rule_of_the_rules_file_is_reported_on_the_finding(tmp_path: Path) -> None:
    pcb = board(tmp_path, passive("R1", "+5V", "/HO"), seg("+5V"))
    pcb.with_suffix(".kicad_dru").write_text(
        '(version 1)\n(rule "wide5" (constraint track_width (min 0.8mm)) (condition "A.NetName == \'+5V\'"))\n'
        '(rule "typed" (constraint track_width (min 0.3mm)) (condition "A.Type == \'track\'"))\n'
    )
    found = by_net(find(pcb))
    assert found["+5V"]["track_width_rules"] == [{"rule": "wide5", "applies": "yes", "min_mm": 0.8}, {"rule": "typed", "applies": "maybe", "min_mm": 0.3}]
    assert [r["rule"] for r in found["/HO"]["track_width_rules"]] == ["typed"]


def test_a_netted_pad_without_a_pin_type_is_incomplete_and_named(tmp_path: Path) -> None:
    out = find(board(tmp_path, fp("U1", [("1", "/A", None), ("2", "+5V", "passive"), ("3", "", None)])))
    _incomplete(out, "pintype")
    assert out["unmeasured_count"] == 1 and "U1.1" in out["unmeasured"][0]
    assert by_net(out)["+5V"]["kind"] == "supply"


def test_an_unreadable_track_width_is_incomplete(tmp_path: Path) -> None:
    pcb = board(tmp_path, passive("R1", "+5V", "/A"), seg("+5V"))
    root = write_layer.load(pcb)
    track = next(c for c in root.children if not c.is_atom and c.name == "segment")
    track.remove(track.find("width"))
    write_layer.save(root, pcb)
    out = find(pcb)
    _incomplete(out, "width")
    assert by_net(out)["+5V"]["track_widths_mm"] == []


def test_a_board_with_no_nets_is_incomplete(tmp_path: Path) -> None:
    _incomplete(find(board(tmp_path, fp("R1", [("1", "", None)]))), "no nets")


def test_a_named_power_net_that_is_not_on_the_board_is_incomplete(tmp_path: Path) -> None:
    _incomplete(find(board(tmp_path, passive("R1", "+5V", "/A")), power_nets=["/typo"]), "/typo")


def test_an_unrouted_single_pad_unconnected_net_is_skipped(tmp_path: Path) -> None:
    pcb = board(tmp_path, fp("U1", [("1", "unconnected-(U1-VCC-Pad1)", "power_in+no_connect")]), passive("R1", "/A", "/B"))
    out = find(pcb)
    assert out["status"] == "none_found" and out["summary"]["unconnected_pins_skipped"] == 1


def test_the_list_is_capped_with_full_counts_and_nothing_is_written(tmp_path: Path) -> None:
    pcb = board(tmp_path, passive("R1", "+5V", "/LED_A"))
    pcb2 = board(tmp_path / "big", *[passive(f"R{i}", f"+{i}V", f"/HO{i}") for i in range(1, 41)])
    before = {p.name: p.read_bytes() for p in pcb.parent.iterdir()}
    short, full = find(pcb2), find(pcb2, detail=True)
    total = full["findings_count"]
    assert total == 80 > output_detail.FINDINGS_LIMIT
    assert short["findings_truncated"] is True and len(short["findings"]) == output_detail.FINDINGS_LIMIT
    assert full["findings_truncated"] is False and short["findings"] == full["findings"][: output_detail.FINDINGS_LIMIT]
    lines = [f["line"] for f in full["findings"]]
    assert lines == sorted(lines) and len(set(lines)) == total
    assert list(short)[:3] == ["status", "summary", "counts_by_kind"]
    assert short["counts_by_kind"] == {"gate_drive": 40, "supply": 40}
    find(pcb)
    assert {p.name: p.read_bytes() for p in pcb.parent.iterdir()} == before


@pytest.mark.parametrize("pintype", ["power_in", "power_out", "power_in+no_connect"])
def test_each_power_pin_type_counts(tmp_path: Path, pintype: str) -> None:
    pcb = board(tmp_path, fp("U1", [("1", "/RAIL", pintype)]), passive("R1", "/RAIL", "/LED_A"))
    assert by_net(find(pcb))["/RAIL"]["kind"] == "power_pin"


@pytest.mark.parametrize("extra", [(), ("track",)])
def test_an_unconnected_net_with_two_pads_or_a_track_is_not_skipped(tmp_path: Path, extra: tuple) -> None:
    name = "unconnected-(U1-VCC-Pad1)"
    pads = [("1", name, "power_in")] + ([] if extra else [("2", name, "passive")])
    pcb = board(tmp_path, fp("U1", pads), *([seg(name)] if extra else []))
    out = find(pcb)
    assert name in by_net(out) and out["summary"]["unconnected_pins_skipped"] == 0, out


def test_a_zero_track_width_is_incomplete(tmp_path: Path) -> None:
    out = find(board(tmp_path, passive("R1", "+5V", "/A"), seg("+5V", 0)))
    _incomplete(out, "width")
    assert by_net(out)["+5V"]["track_widths_mm"] == []


def test_a_net_whose_class_cannot_be_resolved_is_incomplete_even_with_nothing_else_found(tmp_path: Path) -> None:
    out = find(board(tmp_path, passive("R1", "/D[0..1]", "/A"), patterns=[("/X", "Power")]))
    _incomplete(out, "could not be measured")
    assert out["findings"] == [] and "/D[0..1]" in out["unmeasured"][0]


def test_an_unknown_driver_reference_is_incomplete_and_named(tmp_path: Path) -> None:
    out = find(board(tmp_path, passive("R1", "/A", "/B")), driver_refs=["R1", "U99"])
    _incomplete(out, "U99")
    assert "R1" not in " ".join(out["incomplete_reasons"])


def test_a_rule_limited_to_a_layer_is_shown_as_maybe(tmp_path: Path) -> None:
    pcb = board(tmp_path, passive("R1", "+5V", "/A"))
    pcb.with_suffix(".kicad_dru").write_text(
        '(version 1)\n(rule "w" (layer "F.Cu") (constraint track_width (min 0.8mm)) (condition "A.NetName == \'+5V\'"))\n'
    )
    assert by_net(find(pcb))["+5V"]["track_width_rules"] == [{"rule": "w", "applies": "maybe", "min_mm": 0.8}]


@pytest.mark.parametrize("net", ["/CSN", "/SPI_CSN", "/CSP_EN", "/nCS"])
def test_a_chip_select_is_not_a_sense_net(tmp_path: Path, net: str) -> None:
    assert find(board(tmp_path, passive("R1", net, "/LED_A")))["status"] == "none_found"


@pytest.mark.parametrize("p,n", [("/CSP", "/CSN"), ("/CS_P1", "/CS_N1"), ("/ch/ICSP2", "/ch/ICSN2")])
def test_a_current_sense_pair_is_a_sense_pair(tmp_path: Path, p: str, n: str) -> None:
    found = by_net(find(board(tmp_path, passive("R1", p, n))))
    assert sorted(found) == sorted([p, n]) and {f["kind"] for f in found.values()} == {"sense"}


@pytest.mark.parametrize("net,kind", [("/VPP{slash}MCLR", "supply"), ("/EN{slash}VCC", "supply"),
                                      ("Net-(U3-SW{slash}OUT)", "switch"), ("/HO{slash}PWM", "gate_drive")])
def test_the_slash_escape_of_a_net_name_separates_words(tmp_path: Path, net: str, kind: str) -> None:
    assert by_net(find(board(tmp_path, passive("R1", net, "/LED_A"))))[net]["kind"] == kind


def test_the_switch_class_hint_does_not_pick_a_debug_class(tmp_path: Path) -> None:
    pcb = board(tmp_path, passive("R1", "/SW_NODE", "/LED_A"),
                classes=[{"name": "SWD", "track_width": 0.25}, {"name": "Power", "track_width": 1.0}])
    assert by_net(find(pcb))["/SW_NODE"]["suggested_class"] == "Power"


def test_replaced_sense_patterns_also_replace_the_pair_rule(tmp_path: Path) -> None:
    pcb = board(tmp_path, passive("R1", "/CSP", "/CSN"))
    assert find(pcb, patterns={"sense": []})["status"] == "none_found"


@pytest.mark.parametrize("suffix", ["", "1", "_U", "_F", "_R", "+", "-", "_IN", "_FILT", "_ENC"])
def test_a_current_sense_pair_with_a_suffix_is_listed_on_both_sides(tmp_path: Path, suffix: str) -> None:
    p, n = f"/CSP{suffix}", f"/CSN{suffix}"
    found = by_net(find(board(tmp_path, passive("R1", p, n))))
    assert sorted(found) == sorted([p, n]) and {f["kind"] for f in found.values()} == {"sense"}


@pytest.mark.parametrize("p,n", [("Net-(U1-CSP)", "Net-(U1-CSN)"), ("Net-(U1-CSP_U)", "Net-(U1-CSN_U)"),
                                 ("/m/CSP{slash}A", "/m/CSN{slash}A")])
def test_a_current_sense_pair_is_paired_by_the_name_that_is_judged(tmp_path: Path, p: str, n: str) -> None:
    assert sorted(by_net(find(board(tmp_path, passive("R1", p, n))))) == sorted([p, n])


@pytest.mark.parametrize("nets", [("/CSP_EN", "/CSN_EN"), ("/CSPI", "/CSNI"), ("/ICSP_DAT", "/ICSP_CLK"), ("/J1_ICSP_DATA", "/J1_ICSP_CLK"), ("/ICSP_DATA", "/ICSP_CLK")])
def test_a_chip_select_enable_is_not_a_sense_pair(tmp_path: Path, nets: tuple) -> None:
    assert find(board(tmp_path, passive("R1", *nets)))["status"] == "none_found"


@pytest.mark.parametrize("p,n", [("/CSP_U", "/CSN_F"), ("/a/CSP", "/b/CSN"), ("Net-(U1-CSP)", "Net-(U2-CSN)")])
def test_csn_needs_the_csp_of_the_same_suffix_and_the_same_place(tmp_path: Path, p: str, n: str) -> None:
    assert list(by_net(find(board(tmp_path, passive("R1", p, n))))) == [p]


@pytest.mark.parametrize("net", ["+5V_ESP", "+12V_FAN", "+3.3V_FPGA", "-12V_AFE"])
def test_a_voltage_name_with_any_suffix_is_still_listed_as_supply(net: str) -> None:
    """Issue 760: the narrower supply allowlist of issue 727 must not drop a net from this finder."""
    assert default_class_nets._name_role(net, default_class_nets._compile(None))[0] == "supply"
