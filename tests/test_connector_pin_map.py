"""Issue 769: ``pin_map`` of propose_connector_pin_labels, the caller's labels with the net each pin must have.

The boards are those of ``tests/test_connector_pin_labels.py``: a 1x4 header J9 and, for ``through``, a resistor R5
(two pads) from pin 2's net to ``/usb/TX``. The netlist's form of a resistor is read from KiCad's own demo.
"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import connector_pin_labels as cpl
from boardproof import write_layer
from tests import test_connector_pin_labels as base
from tests.test_connector_pin_labels import NETS, SHEET, _board, _header, _out, _sch, _texts

FAR = "/usb/TX"
given = base.given  # the fixture


def _map(*pins: str, **change: dict) -> list[dict]:
    """The right map of J9, or of ``pins`` only; ``change`` as ``p2={"net": ...}``."""
    rows = [{"reference": "J9", "pin": str(i + 1), "label": f"L{i + 1}", "net": net} for i, net in enumerate(NETS)]
    for row in rows:
        row.update(change.get(f"p{row['pin']}", {}))
    return [r for r in rows if not pins or r["pin"] in pins]


def _resistor_sch(value: str = "33", part: str = "R", **extra) -> dict:
    sch = _sch()
    r = _sch([NETS[1], FAR], ref="R5")
    r["components"]["R5"].update({"part": part, "value": value, "dnp": False, "variants": False, **extra})
    sch["components"].update(r["components"])
    sch["pins"].update(r["pins"])
    return sch


def _resistor_board(tmp_path: Path, *more: str, extra: str = "") -> Path:
    return _board(tmp_path, "r", [_header(), _header("R5", at=(154, 84, 0), nets=[NETS[1], FAR], extra=extra), *more])


def _propose(pcb: Path, pin_map: list, name: str = "out", **kw) -> dict:
    return cpl.propose_connector_pin_labels(pcb, schematic_path=pcb.parent / "root.kicad_sch", output_dir=_out(pcb, name), pin_map=pin_map, **kw)


def _refusals(result: dict) -> dict[str, str]:
    return {r["pad"]: "; ".join(r["reasons"]) for r in result["refused"]}


THROUGH = {"net": FAR, "through": "R5"}


def test_every_mapped_pin_gets_the_callers_text_and_the_confirm_writes_it(tmp_path, given):
    pcb = _board(tmp_path, "a", [_header()])
    given(_sch())
    found = _propose(pcb, _map())
    assert found["status"] == "proposed" and not found["refused"] and not found["not_labelled"], found
    assert {r["pad"]: (r["text"], r["source"], r["expected_net"]) for r in found["labels"]} == {
        str(i + 1): (f"L{i + 1}", "pin_map", net) for i, net in enumerate(NETS)
    }
    done = cpl.confirm_connector_pin_labels(pcb, found["revision_token"])
    assert done["status"] == "applied", done
    out = Path(done["output_pcb"])
    assert sorted(str(t.values[0]) for t in _texts(out)) == ["L1", "L2", "L3", "L4"]


def test_a_differing_net_and_an_unnamed_pin_and_a_pin_that_is_not_there_are_reported_by_name(tmp_path, given):
    pcb = _board(tmp_path, "a", [_header()])
    given(_sch())
    pin_map = [*_map("1", "2", "3", p2={"net": "GND"}), {"reference": "J9", "pin": "9", "label": "X", "net": "GND"}]
    found = _propose(pcb, pin_map)
    assert [r["pad"] for r in found["labels"]] == ["1", "3"], found
    why = _refusals(found)
    assert set(why) == {"2", "4", "9"}
    assert "'GND'" in why["2"] and NETS[1] in why["2"]
    assert "does not name" in why["4"]
    assert "no copper pad" in why["9"]


def test_a_pin_whose_board_net_differs_from_the_schematic_is_refused_by_name(tmp_path, given):
    nets = [NETS[0], "GND", *NETS[2:]]
    pcb = _board(tmp_path, "a", [_header(nets=nets)])
    given(_sch())
    found = _propose(pcb, _map("1", "2", "3"))
    assert not found["labels"] and found["status"] == "refused", found
    (entry,) = found["refused"]
    why = "; ".join(entry["reasons"])
    assert "pad 2 is on net 'GND'" in why and "pin 2: the map expects" in why and "pin 4: the map does not name" in why


def test_an_open_pin_needs_the_empty_net(tmp_path, given):
    nets = ["", *NETS[1:]]
    pcb = _board(tmp_path, "a", [_header(nets=nets)])
    given(_sch(["unconnected-(J9-Pin_1-Pad1)", *NETS[1:]]))
    assert _propose(pcb, _map(p1={"net": ""}))["labels"][0]["text"] == "L1"
    assert "expects net 'VBUS'" in _refusals(_propose(pcb, _map()))["1"]
    assert "expects an open pin" in _refusals(_propose(pcb, _map(p1={"net": ""}, p2={"net": ""})))["2"]


def test_a_reference_that_is_not_on_the_board_is_reported_with_its_pins(tmp_path, given):
    pcb = _board(tmp_path, "a", [_header()])
    given(_sch())
    found = _propose(pcb, [{"reference": "J*", "pin": "1", "label": "A", "net": "GND"}])
    assert found["refused"] == [{"reference": "J*", "reasons": ["no footprint on the board matches"], "pads": ["1"]}]


def test_the_earlier_label_of_a_refused_pin_stays_and_is_kept_clear_of(tmp_path, given):
    pcb = _board(tmp_path, "a", [_header()])
    given(_sch())
    first = _propose(pcb, _map())
    out = Path(cpl.confirm_connector_pin_labels(pcb, first["revision_token"])["output_pcb"])
    given(_sch(), out.parent)
    found = _propose(out, _map("1", "3", "4", p1={"label": "NEW"}, p3={"net": "GND"}), "two")
    assert not found["removed"], found
    why = _refusals(found)
    assert "'L2' stays, unchecked" in why["2"] and "'L3' stays, unchecked" in why["3"]
    done = cpl.confirm_connector_pin_labels(out, found["revision_token"])
    assert done["status"] == "applied", done
    assert sorted(str(t.values[0]) for t in _texts(Path(done["output_pcb"]))) == ["L2", "L3", "L4", "NEW"]


@pytest.mark.parametrize("value", ["33", "0R", "4k7", "10 kΩ", "2.2M", "100 Ohm"])
def test_a_named_series_resistor_is_traced(tmp_path, given, value):
    pcb = _resistor_board(tmp_path)
    given(_resistor_sch(value))
    found = _propose(pcb, _map(p2=THROUGH))
    assert not found["refused"], found
    row = next(r for r in found["labels"] if r["pad"] == "2")
    assert row["net"] == NETS[1] and row["expected_net"] == FAR
    assert row["through"] == {"reference": "R5", "value": value, "pin_net": NETS[1]}


def test_a_traced_label_is_written_and_verified(tmp_path, given):
    pcb = _resistor_board(tmp_path)
    given(_resistor_sch())
    found = _propose(pcb, _map(p2=THROUGH))
    assert cpl.confirm_connector_pin_labels(pcb, found["revision_token"])["status"] == "applied"


def test_without_through_nothing_is_traced(tmp_path, given):
    pcb = _resistor_board(tmp_path)
    given(_resistor_sch())
    assert f"expects net '{FAR}'" in _refusals(_propose(pcb, _map(p2={"net": FAR})))["2"]


def _with_third_pin(sch: dict) -> dict:
    sch = copy.deepcopy(sch)
    sch["pins"]["D1"] = {"1": [(NETS[1], "")]}
    return sch


@pytest.mark.parametrize(("sch", "change", "reason"), [
    (_resistor_sch(part="C"), {}, "not a resistor symbol"),
    (_resistor_sch(value="R"), {}, "not a plain resistance"),
    (_resistor_sch(value="33 DNP"), {}, "not a plain resistance"),
    (_resistor_sch(dnp=True), {}, "do-not-populate"),
    (_resistor_sch(variants=True), {}, "design variants"),
    (_resistor_sch(), {"through": "R6"}, "no part R6"),
    (_resistor_sch(), {"net": "GND"}, "leads to '/usb/TX'"),
    (_with_third_pin(_resistor_sch()), {}, "not proven in series"),
])  # fmt: skip
def test_an_unproven_trace_is_refused_with_its_reason(tmp_path, given, sch, change, reason):
    pcb = _resistor_board(tmp_path)
    given(sch)
    found = _propose(pcb, _map(p2={**THROUGH, **change}))
    assert reason in _refusals(found)["2"], found
    assert "2" not in {r["pad"] for r in found["labels"]}


@pytest.mark.parametrize(("more", "extra", "reason"), [
    ([_header("D1", at=(143, 88, 0), nets=[NETS[1]])], "", "not proven in series"),
    ([], "(attr through_hole dnp)", "footprint of R5 is marked do-not-populate"),
])
def test_the_board_has_to_prove_the_resistor_too(tmp_path, given, more, extra, reason):
    pcb = _resistor_board(tmp_path, *more, extra=extra)
    given(_resistor_sch())
    assert reason in _refusals(_propose(pcb, _map(p2=THROUGH)))["2"]


def test_a_resistor_that_differs_on_the_board_is_not_traced(tmp_path, given):
    pcb = _board(tmp_path, "r", [_header(), _header("R5", at=(154, 84, 0), nets=[NETS[1], "GND"])])
    given(_resistor_sch())
    assert "differs between board and schematic" in _refusals(_propose(pcb, _map(p2=THROUGH)))["2"]


@pytest.mark.parametrize("pin_map", [
    [],
    {"J9": {}},
    [{"reference": "J9", "pin": "1", "label": "A"}],
    [{"reference": "J9", "pin": 1, "label": "A", "net": "GND"}],
    [{"reference": "J9", "pin": "1", "label": "A", "net": "GND", "trough": "R5"}],
    [{"reference": "J9", "pin": "1", "label": "A", "net": "GND", "through": ""}],
    [{"reference": "J9", "pin": "1", "label": "", "net": "GND"}],
    [{"reference": "J9", "pin": "1", "label": " A", "net": "GND"}],
    [{"reference": "J9", "pin": "1", "label": "A\nB", "net": "GND"}],
    [{"reference": "J9", "pin": "1", "label": "Ω", "net": "GND"}],
    [{"reference": "J9", "pin": "1", "label": "${VALUE}", "net": "GND"}],
    [{"reference": "J9", "pin": "1", "label": "A", "net": "GND"}] * 2,
])  # fmt: skip
def test_a_malformed_map_is_an_error(tmp_path, pin_map):
    pcb = _board(tmp_path, "a", [_header()])
    write_layer.save(write_layer.load(SHEET), pcb.parent / "root.kicad_sch")
    assert _propose(pcb, pin_map)["status"] == "error"


def test_refs_and_pin_map_exclude_each_other(tmp_path):
    pcb = _board(tmp_path, "a", [_header()])
    for kw in ({}, {"refs": ["J9"], "pin_map": _map()}):
        assert "either refs or pin_map" in cpl.propose_connector_pin_labels(pcb, **kw)["reason"]


def test_a_demo_resistor_is_traced_from_kicads_own_netlist(kicad_demo, tmp_path):
    project = kicad_demo("complex_hierarchy")
    pcb = project / "complex_hierarchy.kicad_pcb"
    sch = cpl._read_schematic(pcb.with_suffix(".kicad_sch"), None)
    net = sch["pins"]["P301"]["1"][0][0]
    resistor = next(r for r, pins in sch["pins"].items() if r.startswith("R") and any(e[0][0] == net for e in pins.values()))
    far = next(e[0][0] for e in sch["pins"][resistor].values() if e[0][0] != net)
    item = {"reference": "P301", "pin": "1", "label": "PIEZO", "net": far, "through": resistor}
    found = cpl.propose_connector_pin_labels(pcb, output_dir=tmp_path / "o", pin_map=[item])
    assert [r["through"]["reference"] for r in found["labels"]] == [resistor], found


def test_after_a_new_symbol_link_a_refused_pins_label_is_not_removed(tmp_path, given):
    pcb = _board(tmp_path, "a", [_header()])
    given(_sch())
    out = Path(cpl.confirm_connector_pin_labels(pcb, _propose(pcb, _map())["revision_token"])["output_pcb"])
    root = write_layer.load(out)
    link = next(c for c in cpl._footprints(root)[0].children if not c.is_atom and c.name == "path")
    link.children[:] = parse_string('(path "/11111111-2222-3333-4444-555555555555")').children
    write_layer.save(root, out)
    sch = _sch()
    sch["components"]["J9"]["paths"] = {"/11111111-2222-3333-4444-555555555555"}
    given(sch, out.parent)
    found = _propose(out, _map(p2={"net": "GND"}), "two")
    assert "2" in _refusals(found)
    assert "L2" not in [r["text"] for r in found["removed"]], found


def test_a_reason_about_the_callers_text_does_not_name_the_schematic(tmp_path, given):
    pcb = _board(tmp_path, "a", [_header()])
    given(_sch())
    out = Path(cpl.confirm_connector_pin_labels(pcb, _propose(pcb, _map())["revision_token"])["output_pcb"])
    root = write_layer.load(out)
    for node in root.children:
        if not node.is_atom and node.name == "gr_text" and str(node.values[0]) == "L1":
            node.append(parse_string("(locked yes)"))
    write_layer.save(root, out)
    given(_sch(), out.parent)
    found = _propose(out, _map(p1={"label": "NEW"}), "two")
    reason = next(r["reason"] for r in found["not_labelled"] if r["pad"] == "1")
    assert "the map 'NEW'" in reason and "schematic" not in reason


@pytest.mark.parametrize("value", ["0603", "0402"])
def test_a_package_code_is_no_resistance(tmp_path, given, value):
    pcb = _resistor_board(tmp_path)
    given(_resistor_sch(value))
    assert "not a plain resistance" in _refusals(_propose(pcb, _map(p2=THROUGH)))["2"]


def test_after_a_new_symbol_link_only_the_refused_pins_old_label_stays(tmp_path, given):
    pcb = _board(tmp_path, "a", [_header()])
    given(_sch())
    out = Path(cpl.confirm_connector_pin_labels(pcb, _propose(pcb, _map())["revision_token"])["output_pcb"])
    root = write_layer.load(out)
    link = next(c for c in cpl._footprints(root)[0].children if not c.is_atom and c.name == "path")
    link.children[:] = parse_string('(path "/11111111-2222-3333-4444-555555555555")').children
    write_layer.save(root, out)
    sch = _sch()
    sch["components"]["J9"]["paths"] = {"/11111111-2222-3333-4444-555555555555"}
    given(sch, out.parent)
    found = _propose(out, _map("1", "3", "4", p1={"label": "NEW"}), "two")
    assert sorted(r["text"] for r in found["removed"]) == ["L1", "L3", "L4"], found
    done = cpl.confirm_connector_pin_labels(out, found["revision_token"])
    assert sorted(str(t.values[0]) for t in _texts(Path(done["output_pcb"]))) == ["L2", "L3", "L4", "NEW"], done
    stays = next(r for r in found["not_labelled"] if r.get("text") == "L2")
    assert "refused pin" in stays["reason"]


def test_a_part_with_a_third_pin_is_not_a_resistor(tmp_path, given):
    pcb = _board(tmp_path, "r", [_header(), _header("R5", at=(154, 84, 0), nets=[NETS[1], FAR, "GND"])])
    sch = _resistor_sch()
    sch["components"]["R5"]["footprint"] = "T:H3"
    sch["pins"]["R5"]["3"] = [("GND", "Pin_3")]
    given(sch)
    assert "not a resistor symbol" in _refusals(_propose(pcb, _map(p2=THROUGH)))["2"]


def test_a_pin_the_netlist_lists_twice_is_refused_for_that(tmp_path, given):
    pcb = _board(tmp_path, "a", [_header()])
    sch = _sch()
    sch["pins"]["J9"]["2"] *= 2
    given(sch)
    (entry,) = _propose(pcb, _map())["refused"]
    assert "pin 2: the netlist lists this pin 2 times" in entry["reasons"]


def test_nothing_is_traced_from_an_open_net(tmp_path, given):
    open_net = "unconnected-(J9-Pin_2-Pad2)"
    pcb = _board(tmp_path, "r", [_header(nets=[NETS[0], open_net, *NETS[2:]]), _header("R5", at=(154, 84, 0), nets=[open_net, FAR])])
    sch = _resistor_sch()
    for ref, pin in (("J9", "2"), ("R5", "1")):
        sch["pins"][ref][pin] = [(open_net, sch["pins"][ref][pin][0][1])]
    given(sch)
    assert "not traced" in _refusals(_propose(pcb, _map(p2=THROUGH)))["2"]


def test_an_orphan_reason_in_a_map_run_does_not_ask_for_refs(tmp_path, given):
    pcb = _board(tmp_path, "a", [_header(), _header("J8", at=(154, 84, 0))])
    sch = _sch()
    other = _sch(ref="J8")
    sch["components"].update(other["components"])
    sch["pins"].update(other["pins"])
    given(sch)
    out = Path(cpl.confirm_connector_pin_labels(pcb, cpl.propose_connector_pin_labels(
        pcb, ["J9"], pcb.parent / "root.kicad_sch", _out(pcb))["revision_token"])["output_pcb"])
    root = write_layer.load(out)
    link = next(c for c in cpl._footprints(root)[0].children if not c.is_atom and c.name == "path")
    link.children[:] = parse_string('(path "/11111111-2222-3333-4444-555555555555")').children
    write_layer.save(root, out)
    sch["components"]["J9"]["paths"] = {"/11111111-2222-3333-4444-555555555555"}
    given(sch, out.parent)
    found = _propose(out, [{**r, "reference": "J8"} for r in _map()], "two")
    reasons = [r["reason"] for r in found["not_labelled"] if "may belong to J9" in r["reason"]]
    assert reasons and all("pin_map" in r and "refs" not in r for r in reasons), found
