"""find_floating_connections: single-node nets, floating two-pin parts, unfed power inputs (issue 460 item 10)."""

from __future__ import annotations

from kicad_tools.sexp import parse_string

from boardproof import floating_connections as fc
from boardproof import kicad_cli


def _node(ref: str, pin: str, pintype: str = "passive", function: str = "") -> str:
    fn = f' (pinfunction "{function}")' if function else ""
    return f'(node (ref "{ref}") (pin "{pin}"){fn} (pintype "{pintype}"))'


def _netlist(*nets: tuple[str, list[str]]) -> object:
    body = " ".join(f'(net (code "{i}") (name "{name}") {" ".join(nodes)})' for i, (name, nodes) in enumerate(nets, 1))
    return parse_string(f"(export (version \"E\") (nets {body}))")


# a regulator U1 (VIN power_in, VOUT power_out, GND power_in) feeding R1 and C1
CLEAN = [
    ("/VIN", [_node("U1", "1", "power_in"), _node("J1", "1", "passive")]),
    ("/VOUT", [_node("U1", "3", "power_out"), _node("R1", "1"), _node("C1", "1")]),
    ("GND", [_node("U1", "2", "power_in"), _node("C1", "2"), _node("R1", "2"), _node("J1", "2", "passive")]),
]


def test_a_clean_netlist_has_no_findings():
    out = fc.analyse(_netlist(*CLEAN))
    assert out["status"] == "none_found"
    assert out["summary"] == {"nets": 3, "parts": 4, "single_node_nets": 0, "floating_two_pin_parts": 0, "unfed_power_inputs": 0}
    assert set(out["rules"]) == {"single_node_nets", "floating_two_pin_parts", "unfed_power_inputs"}


def test_a_single_pin_net_is_listed_with_its_name_ref_and_pin():
    out = fc.analyse(_netlist(*CLEAN, ("/SENSE", [_node("U1", "4", "input")])))
    assert out["status"] == "findings"
    assert out["single_node_nets"] == [{"net": "/SENSE", "ref": "U1", "pins": ["4"], "pintypes": ["input"]}]
    assert out["floating_two_pin_parts"] == [] and out["unfed_power_inputs"] == []


def test_a_no_connect_flagged_pin_is_not_a_single_node_net():
    out = fc.analyse(_netlist(*CLEAN, ("unconnected-(U1-NC-Pad5)", [_node("U1", "5", "passive+no_connect")])))
    assert out["status"] == "none_found"


def test_a_resistor_with_a_floating_pin_is_listed():
    nets = [*CLEAN, ("/A", [_node("R2", "1"), _node("R1", "1")]), ("unconnected-(R2-Pad2)", [_node("R2", "2")])]
    out = fc.analyse(_netlist(*nets))
    assert out["floating_two_pin_parts"] == [{"ref": "R2", "floating_pins": [{"pin": "2", "net": "unconnected-(R2-Pad2)"}]}]
    assert out["summary"]["single_node_nets"] == 1


def test_a_two_pin_part_without_a_passive_prefix_counts_by_pin_count():
    nets = [*CLEAN, ("/A", [_node("X1", "1"), _node("R1", "1")]), ("/B", [_node("X1", "2")])]
    assert [p["ref"] for p in fc.analyse(_netlist(*nets))["floating_two_pin_parts"]] == ["X1"]


def test_an_unfed_power_input_is_listed():
    nets = [*CLEAN, ("/VBAT", [_node("U2", "1", "power_in"), _node("U3", "1", "power_in"), _node("U2", "2", "power_out")])]
    out = fc.analyse(_netlist(*nets))
    # U2 pin 2 drives U3 but not U2 itself
    assert out["unfed_power_inputs"] == [{"net": "/VBAT", "ref": "U2", "pin": "1"}]


def test_a_power_input_alone_on_its_label_is_unfed_and_single_node():
    out = fc.analyse(_netlist(*CLEAN, ("/VIN2", [_node("U4", "1", "power_in")])))
    assert out["unfed_power_inputs"] == [{"net": "/VIN2", "ref": "U4", "pin": "1"}]
    assert out["summary"]["single_node_nets"] == 1


def test_a_node_without_pintype_or_an_unannotated_ref_is_incomplete():
    out = fc.analyse(_netlist(*CLEAN, ("/X", ['(node (ref "U1") (pin "6"))', _node("R?", "1")])))
    assert out["status"] == "incomplete"
    assert {i["reason"] for i in out["incomplete"]} == {"pintype_missing", "unannotated_reference"}


def test_a_netlist_with_no_nets_is_incomplete():
    assert fc.analyse(_netlist())["status"] == "incomplete"


def test_an_unreadable_schematic_is_incomplete_never_clean(tmp_path, monkeypatch):
    def fail(*_a, **_k):
        raise kicad_cli.KicadCliError("exited 3")

    monkeypatch.setattr(kicad_cli, "export_netlist", fail)
    sch = tmp_path / "x.kicad_sch"
    out = fc.check(str(sch))
    assert out["status"] == "incomplete" and "not found" in out["reason"]
    out = fc.check(__file__)  # an existing file; the export is stubbed to fail
    assert out["status"] == "incomplete" and "exited 3" in out["reason"]


def test_an_unwired_pin_on_stacked_pads_is_a_one_part_net():
    # KiCad writes one node per pad number: a MOSFET drain on pads 5-7 with no wire is one net, three nodes, one ref
    stacked = [_node("Q1", p, "passive", "D") for p in ("5", "6", "7")]
    out = fc.analyse(_netlist(*CLEAN, ("unconnected-(Q1-D-Pad5)", stacked)))
    assert out["single_node_nets"] == [{"net": "unconnected-(Q1-D-Pad5)", "ref": "Q1", "pins": ["5", "6", "7"], "pintypes": ["passive"]}]


def test_a_two_pin_symbol_on_stacked_pads_counts_as_two_pins():
    nets = [*CLEAN, ("/A", [_node("X2", "1", "passive", "A"), _node("X2", "2", "passive", "A"), _node("R1", "1")]),
            ("unconnected-(X2-K-Pad3)", [_node("X2", "3", "passive", "K")])]
    out = fc.analyse(_netlist(*nets))
    assert out["floating_two_pin_parts"] == [{"ref": "X2", "floating_pins": [{"pin": "3", "net": "unconnected-(X2-K-Pad3)"}]}]


def test_free_unspecified_and_open_collector_or_emitter_pins_do_not_drive():
    for kind in ("free", "unspecified", "open_collector", "open_emitter", "input", "power_in"):
        out = fc.analyse(_netlist(*CLEAN, ("/V", [_node("U5", "1", "power_in"), _node("U6", "1", kind)])))
        assert out["unfed_power_inputs"][:1] == [{"net": "/V", "ref": "U5", "pin": "1"}], kind


def test_a_one_part_net_is_left_out_only_when_every_pin_carries_no_connect():
    mixed = [_node("Q1", "5", "passive+no_connect", "D"), _node("Q1", "6", "passive", "D")]
    out = fc.analyse(_netlist(*CLEAN, ("unconnected-(Q1-D-Pad5)", mixed)))
    assert [n["net"] for n in out["single_node_nets"]] == ["unconnected-(Q1-D-Pad5)"]
