"""check_net_voltage_limits (issue 625): the pins of a net against the limits the caller gives.

The arithmetic and the refusals run on small netlists written here as data; the reading of a project (hierarchy, power symbols,
not-fitted, off-board and doubled parts) runs with real kicad-cli on a project built with the tools.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_editing, write_layer
from boardproof import net_voltage_limits as nvl
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests._fixture_copy import copy_fixture
from tests.test_shared_reference_netlists import _rename

# The reported case: a FET and a gate driver on one switch node; the driver's bootstrap pin is measured against its HS pin.
NODES = [("/SW", "Q1", "5", "D"), ("/SW", "U1", "8", "HS"), ("/BOOT", "U1", "7", "HB"), ("GND", "U1", "4", "VSS")]
PARTS = {"Q1": {"value": "FET", "fields": {"MPN": "FET-120"}, "dnp": False}, "U1": {"value": "Driver", "fields": {"LCSC": "C123"}, "dnp": False}}
SW = {"net": "/SW", "max_v": 110, "min_v": -2}
BOOT = {"net": "/BOOT", "max_v": 122, "min_v": -2}
FET = {"order_number": "fet-120", "pins": ["5"], "max_v": 120, "min_v": -5, "against": "ground", "kind": "continuous", "source": "FET, p. 2"}
HS = {"reference": "U1", "pins": ["8"], "max_v": 100, "min_v": -5, "against": "ground", "kind": "continuous", "source": "driver, p. 4"}
HB = {"reference": "U1", "pins": ["7"], "max_v": 18, "min_v": -0.3, "against": "8", "kind": "continuous", "source": "driver, p. 4"}


def run(nets, limits=(), differences=(), *, nodes=NODES, parts=PARTS, power=None, left_out=(), unfitted=()) -> dict[str, Any]:
    netlist = {"parts": parts, "nodes": [{"net": n, "reference": r, "pin": p, "name": name, "type": "passive"} for n, r, p, name in nodes]}
    return nvl.analyse(netlist, list(nets), list(limits), list(differences), power or {}, list(left_out), set(unfitted))


def pin(out: dict[str, Any], ref: str) -> dict[str, Any]:
    (row,) = [r for r in out["rows"] if r["reference"] == ref]
    return row


def one(net: dict, limits: list[dict], differences=()) -> dict[str, Any]:
    """The row of U1 on the one asked net."""
    return pin(run([net], limits, differences), "U1")


def test_the_reported_case_names_the_driver_pin_its_limit_and_its_source():
    out = run([SW], [FET, HS])
    assert out["status"] == "findings"
    assert out["nets"] == [{"net": "/SW", "result": "exceeded", "pins": 2, "exceeded": 1, "unknown": 0, "ok": 1, "power_symbols": []}]
    assert [r["reference"] for r in out["rows"]] == ["U1", "Q1"]  # exceeded first
    driver = pin(out, "U1")
    assert (driver["pin"], driver["name"], driver["order_numbers"], driver["result"]) == ("8", "HS", {"LCSC": "C123"}, "exceeded")
    assert driver["limits"] == [{"against": "ground", "highest_v": 110.0, "lowest_v": -2.0,
                                 "given": [{"kind": "continuous", "max_v": 100, "min_v": -5, "source": "driver, p. 4"}]}]
    assert pin(out, "Q1")["result"] == "ok"


def test_a_pin_without_a_limit_is_unknown_and_so_is_its_net():
    out = run([{**SW, "max_v": 90}], [HS])
    assert (pin(out, "U1")["result"], pin(out, "Q1")["result"]) == ("ok", "unknown")
    assert out["nets"][0]["result"] == "unknown" and out["status"] == "incomplete"
    assert run([{**SW, "max_v": 90}], [HS, FET])["status"] == "none_found"


def test_a_part_that_is_missing_from_the_netlist_keeps_a_net_from_ok():
    out = run([{**SW, "max_v": 90}], [HS, FET], left_out=[{"reference": "V1"}])
    assert out["nets"][0]["result"] == "unknown" and "parts_not_in_netlist" in out["nets"][0]["reasons"][0] and out["status"] == "incomplete"


def test_a_net_without_a_low_side_says_so_beside_the_net():
    out = run([{"net": "/SW", "max_v": 90}], [HS, FET])
    assert out["nets"][0]["result"] == "unknown" and "no min_v is given for this net" in out["nets"][0]["reasons"][0]


def test_a_net_without_a_low_side_is_unknown_also_where_a_difference_is_known():
    boot = {"net": "/BOOT", "max_v": 122}
    out = run([boot], [HB], [{"net": "/BOOT", "against_net": "/SW", "max_v": 12, "min_v": 0}])
    assert (out["status"], out["nets"][0]["result"], out["nets"][0]["ok"], out["rows"][0]["result"]) == ("incomplete", "unknown", 0, "unknown")
    assert "min_v" in out["rows"][0]["reasons"][0]


def test_a_reference_pin_on_the_same_net_is_0_v_away():
    nodes = [("/BOOT", "U1", "7", "HB"), ("/BOOT", "U1", "8", "HS")]
    rows = run([BOOT], [HB], nodes=nodes)["rows"]
    assert {r["pin"]: r["result"] for r in rows} == {"7": "ok", "8": "unknown"}


@pytest.mark.parametrize("volts", [(0, 3), (-9, -5)])  # beyond the pulse limit of -1, and within it
def test_a_pulse_limit_on_the_far_side_of_0_is_never_ok_alone(volts):
    limits = [{**HB, "against": "ground", "kind": "pulse", "max_v": -1, "min_v": -20}, {"reference": "U1", "pins": ["7"], "min_v": -10,
              "against": "ground", "kind": "continuous", "source": "p. 1"}]
    want = "exceeded" if volts[1] > -1 else "unknown"
    assert run([{"net": "/BOOT", "min_v": volts[0], "max_v": volts[1]}], limits)["rows"][0]["result"] == want
    mirrored = [{**HB, "against": "ground", "kind": "pulse", "max_v": 20, "min_v": 1}, {"reference": "U1", "pins": ["7"], "max_v": 10,
                "against": "ground", "kind": "continuous", "source": "p. 1"}]
    assert run([{"net": "/BOOT", "min_v": -volts[1], "max_v": -volts[0]}], mirrored)["rows"][0]["result"] == want


def test_a_pulse_limit_on_the_far_side_of_0_with_open_timing_is_unknown():
    limits = [{**HB, "kind": "pulse", "max_v": -1, "min_v": -20}, {**HB, "min_v": -10, "max_v": 18}]
    del limits[1]["max_v"]
    out = run([{"net": "/BOOT", "min_v": 0, "max_v": 3}, {"net": "/SW", "min_v": 3, "max_v": 6, "voltage_only": True}], limits)
    assert out["rows"][0]["limits"][0]["highest_v"] == 0 and out["rows"][0]["result"] == "unknown"


def test_a_part_with_one_unit_not_fitted_is_marked_and_lists_are_read_for_the_folder(tmp_path):
    from boardproof import spice_compare

    assert pin(run([SW], unfitted={"U1"}), "U1")["not_fitted"] is True
    assert spice_compare._replace_folder({"nodes": [{"net": f"{tmp_path}/x"}]}, tmp_path, Path("/home")) == {"nodes": [{"net": f"{Path('/home')}/x"}]}


def test_the_parts_an_order_number_matched_are_listed_and_the_text_names_every_field_read():
    from boardproof import bom_lcsc
    from boardproof.toolsets import verification

    parts = {**PARTS, "U1": {"value": "Other", "fields": {"Part": "FET-120", "Footprint": "SO:SO-8"}, "dnp": False}}
    nodes = [*NODES, ("GND", "U1", "5", "NC")]
    assert run([SW], [FET], nodes=nodes, parts=parts)["order_number_parts"] == [{"limit": 0, "order_number": "fet-120", "parts": [
        {"reference": "Q1", "value": "FET", "footprint": "", "order_numbers": {"MPN": "FET-120"}},
        {"reference": "U1", "value": "Other", "footprint": "SO:SO-8", "order_numbers": {"Part": "FET-120"}}]}]
    server = MCPServer("test")
    verification.build(server)
    (tool,) = [t for t in server._tool_manager.list_tools() if t.name == "check_net_voltage_limits"]  # type: ignore[attr-defined]
    text = " ".join(tool.description.split())
    assert "one of the fields " + ", ".join([*bom_lcsc.LCSC_FIELDS, *bom_lcsc.MPN_FIELDS[:-1]]) + f" or {bom_lcsc.MPN_FIELDS[-1]} (any case)" in text


@pytest.mark.parametrize(("net", "limit", "result"), [
    ({"max_v": 100, "min_v": -5}, {}, "ok"),  # equal to both limits
    ({"max_v": 100, "min_v": -5.1}, {}, "exceeded"),
    ({"max_v": 90}, {}, "unknown"),  # the low side is not known
    ({"max_v": 101}, {}, "exceeded"),  # and does not hide the high side
    ({"max_v": 90, "min_v": -1}, {"min_v": None}, "unknown"),  # goes below 0 V, no limit for that
    ({"max_v": 90, "min_v": 0}, {"min_v": None}, "ok"),
    ({"max_v": 5, "min_v": -1}, {"max_v": None}, "unknown"),
    ({"max_v": 0, "min_v": -1}, {"max_v": None}, "ok"),
])
def test_both_sides_against_ground(net, limit, result):
    given = {k: v for k, v in {**HS, **limit}.items() if v is not None}
    row = one({"net": "/SW", **net}, [given])
    assert row["result"] == result and bool(row["reasons"]) == (result != "ok")


@pytest.mark.parametrize(("volts", "result"), [(95, "ok"), (105, "unknown"), (121, "exceeded")])
def test_a_peak_between_the_continuous_and_the_pulse_limit_is_unknown(volts, result):
    pulse = {**HS, "kind": "pulse", "max_v": 120}
    net = {"net": "/SW", "max_v": volts, "min_v": 0}
    assert one(net, [HS, pulse])["result"] == result
    assert one(net, [pulse])["result"] == ("exceeded" if volts > 120 else "unknown")  # a pulse limit alone never gives ok


def test_a_limit_against_another_pin():
    sw = {**SW, "voltage_only": True}
    alone = one(BOOT, [HB])
    assert alone["result"] == "unknown" and alone["limits"][0]["against_net"] == "/SW" and "no voltage is given for its net '/SW'" in alone["reasons"][0]
    timing = run([BOOT, sw], [HB])  # 12 V at the least, 124 V at the most
    assert timing["rows"][0]["result"] == "unknown" and "differences" in timing["rows"][0]["reasons"][0]
    assert [n["net"] for n in timing["nets"]] == ["/BOOT"]
    assert one({**BOOT, "max_v": 5, "min_v": 4}, [HB])["result"] == "unknown"
    assert run([{**BOOT, "max_v": 130}, sw], [HB])["rows"][0]["result"] == "exceeded"  # 20 V whatever the timing
    assert run([{**BOOT, "max_v": 14, "min_v": 12}, {**sw, "max_v": 1, "min_v": 0}], [HB])["rows"][0]["result"] == "ok"


@pytest.mark.parametrize(("high", "low", "result"), [(12, 0, "ok"), (18.1, 0, "exceeded"), (12, -0.4, "exceeded"), (12, None, "unknown")])
def test_a_given_difference_decides_in_both_directions(high, low, result):
    low_side = {} if low is None else {"min_v": low}
    sw = {**SW, "voltage_only": True}
    assert run([BOOT, sw], [HB], [{"net": "/BOOT", "against_net": "/SW", "max_v": high, **low_side}])["rows"][0]["result"] == result
    if low is not None:
        turned = {"net": "/SW", "against_net": "/BOOT", "max_v": -low, "min_v": -high}
        assert run([BOOT, sw], [HB], [turned])["rows"][0]["result"] == result


def test_decimal_numbers_are_compared_as_written():
    nets = [{"net": "/BOOT", "max_v": 3.6, "min_v": 3.6}, {"net": "/SW", "max_v": 3.3, "min_v": 3.3, "voltage_only": True}]
    assert run(nets, [{**HB, "max_v": 0.3}])["rows"][0]["result"] == "ok"  # 3.6 - 3.3 > 0.3 in floats


def test_a_reference_pin_on_two_nets_is_unknown():
    out = run([BOOT, {**SW, "voltage_only": True}], [HB], nodes=[*NODES, ("GND", "U1", "8", "HS")])
    assert out["rows"][0]["result"] == "unknown" and "several nets" in out["rows"][0]["reasons"][0]


def test_every_limit_of_a_pin_counts_and_an_unused_one_is_named():
    to_ground = {**HB, "against": "ground", "max_v": 120}
    difference = [{"net": "/BOOT", "against_net": "/SW", "max_v": 12, "min_v": 0}]
    out = run([BOOT], [HB, to_ground, FET], difference)
    assert out["rows"][0]["result"] == "exceeded" and [e["against"] for e in out["rows"][0]["limits"]] == ["8", "ground"]
    assert out["limits_not_used"] == [2]


@pytest.mark.parametrize(("nets", "limits", "differences", "code", "text"), [
    ([{**SW, "net": "SW"}], [], [], "not_found", "did you mean '/SW'"),
    ([SW], [{**HS, "reference": "U9"}], [], "not_found", "no part 'U9'"),
    ([SW], [{**FET, "order_number": "C999"}], [], "not_found", "order number 'C999'"),
    ([SW], [{**HS, "pins": ["8", "99"]}], [], "pin_not_found", "limits[0]: kicad-cli's netlist has no pin '99' of U1"),
    ([SW], [{**HS, "pins": ["HS"]}], [], "pin_not_found", "is the name of pin 8"),
    ([SW], [{**HB, "against": "77"}], [], "pin_not_found", "no pin '77' of U1"),
    ([SW], [{**HS, "against": "8"}], [], "invalid_spec", "against itself"),
    ([SW], [HS, {**HS, "reference": "U1", "max_v": 90}], [], "invalid_spec", "limits[0] and limits[1] both give max_v"),
    ([SW], [HS, {**HS, "kind": "pulse", "max_v": 90}], [], "invalid_spec", "tighter than the continuous"),
    ([SW, BOOT], [], [{"net": "/BOOT", "against_net": "/SW", "max_v": 11}], "invalid_spec", "max_v 11 does not fit"),
    ([SW, BOOT], [], [{"net": "/BOOT", "against_net": "/SW", "max_v": 12, "min_v": 1}], "invalid_spec", "min_v 1 does not fit"),
    ([SW], [], [{"net": "/BOOT", "against_net": "/X", "max_v": 11}], "not_found", "'/X'"),
])
def test_what_does_not_exist_or_contradicts_is_refused_by_name(nets, limits, differences, code, text):
    with pytest.raises(nvl.LimitsError) as caught:
        run(nets, limits, differences)
    assert caught.value.code == code and text in str(caught.value), caught.value


def test_a_part_with_two_order_numbers_is_not_taken_for_one_of_them():
    parts = {**PARTS, "U1": {**PARTS["U1"], "fields": {"LCSC": "C123", "JLCPCB Part": "C124"}}}
    with pytest.raises(nvl.LimitsError) as caught:
        run([SW], [{**{k: v for k, v in HS.items() if k != "reference"}, "order_number": "C123"}], parts=parts)
    assert caught.value.code == "order_number_conflict"


def test_a_pin_numbered_ground_is_not_taken_for_0_v():
    with pytest.raises(nvl.LimitsError, match="numbered 'ground'"):
        run([SW], [HS], nodes=[*NODES, ("GND", "U1", "ground", "PAD")])


@pytest.mark.parametrize(("change", "text"), [
    ({"nets": []}, "non-empty list"),
    ({"nets": [SW, SW]}, "more than once"),
    ({"nets": [{**SW, "voltage_only": True}]}, "voltage_only"),
    ({"nets": [{**SW, "min_v": 200}]}, "min_v 200 above max_v 110"),
    ({"limits": [{**HS, "order_number": "C123"}]}, "either reference or order_number"),
    ({"limits": [{k: v for k, v in HS.items() if k not in ("max_v", "min_v")}]}, "max_v, min_v or both"),
    ({"limits": [{k: v for k, v in HS.items() if k != "source"}]}, "'source'"),
    ({"limits": [{**HS, "source": " "}]}, "source is blank"),
    ({"limits": [{**HS, "max_v": "100"}]}, "sent as text"),
    ({"max_pins": 0}, "max_pins"),
])
def test_a_faulty_call_is_refused_before_the_project_is_read(change, text):
    out = nvl.check("missing.kicad_sch", **{"nets": [SW], "limits": [HS], **change})
    assert out["ok"] is False and out["code"] == "invalid_spec" and text in out["reason"], out


# --------------------------------------------------------------------------- a real project


@pytest.fixture(scope="module")
def tools() -> dict:
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture(scope="module")
def built(tools, tmp_path_factory) -> Path:
    """R1 on the root and R2 (not fitted) on a child sheet, both from the global net SW to GND by a power symbol; unit 2 of an
    LM324, U1, on the root with its + (pin 5) on SW."""
    root = Path(project_toolset._project_create(str(tmp_path_factory.mktemp("limits") / "p"), "p")["schematic_path"])

    def done(result: dict) -> None:
        assert result["status"] == "ok", result

    done(tools["create_sheets"](str(root), [{"file": "sub.kicad_sch"}]))
    done(tools["add_sheet_symbols"](str(root), [{"file": "sub.kicad_sch", "name": "Sub", "x": 152.4, "y": 50.8, "pins": [{"name": "SER", "direction": "input"}]}]))
    amp = {"lib_id": "Amplifier_Operational:LM324", "x": 101.6, "y": 101.6, "ref": "U1", "unit": 2}
    for path, ref, more in ((root, "R1", [amp]), (root.with_name("sub.kicad_sch"), "R2", [])):
        done(tools["add_symbols"](str(path), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": ref, "value": "1k", "dnp": ref == "R2",
                                               "properties": {"LCSC": {"value": "C5", "hidden": True}}}, *more]))
        sheet = write_layer.load(path)
        plus = [(p["x"], p["y"]) for s in sheet.find_children("symbol") if sheet_editing._ref(s) == "U1"
                for p in sheet_editing.pin_positions(sheet, s) if p["number"] == "5"]
        done(tools["add_labels"](str(path), [*({"kind": "global", "x": x, "y": y, "text": "SW", "stub": False} for x, y in [(50.8, 46.99), *plus]),
                                             {"kind": "power", "x": 50.8, "y": 54.61, "text": "power:GND"}]))
    return root


AMP = {"reference": "U1", "pins": ["5"], "max_v": 50, "min_v": -1, "against": "ground", "kind": "continuous", "source": "p. 2"}
BOTH = {"order_number": "C5", "pins": ["1", "2"], "max_v": 50, "min_v": -50, "against": "ground", "kind": "continuous", "source": "p. 1"}
NETS = [{"net": "SW", "max_v": 48, "min_v": 0}, {"net": "GND", "max_v": 0, "min_v": 0}]


def test_a_project_is_read_over_its_sheets_and_left_as_it_was(built):
    before = {p: p.read_bytes() for p in built.parent.rglob("*") if p.is_file()}
    out = nvl.check(str(built.with_name("sub.kicad_sch")), NETS, [BOTH, AMP])  # a child sheet stands for its project
    assert out["status"] == "none_found", out
    assert {(r["net"], r["reference"], r["pin"], r.get("not_fitted", False)) for r in out["pins"]["items"]} == {
        ("SW", "R1", "1", False), ("SW", "R2", "1", True), ("SW", "U1", "5", False), ("GND", "R1", "2", False), ("GND", "R2", "2", True)}
    assert [len(n["power_symbols"]) for n in out["nets"]] == [0, 2] and out["parts_not_in_netlist"] == []
    page = nvl.check(str(built), NETS, [BOTH, AMP], offset=4, max_pins=2)
    assert page["pins"]["count"] == 5 and page["pins"]["listed"] == 1 and page["nets"] == out["nets"]
    assert [r["name"] for r in out["pins"]["items"] if r["reference"] == "U1"] == ["+"]  # KiCad's netlist says +_5
    named = nvl.check(str(built), NETS, [{**AMP, "pins": ["+"]}])
    assert named["code"] == "pin_not_found" and "is the name of pin 5" in named["reason"]
    assert nvl.check(str(built), NETS[:1], [BOTH, AMP])["other_power_symbols"] == ["GND"]
    assert before == {p: p.read_bytes() for p in built.parent.rglob("*") if p.is_file()}


def test_a_part_excluded_from_the_board_is_named_and_a_doubled_reference_refused(built, tools, tmp_path):
    root = copy_fixture(built.parent, tmp_path / "p") / built.name
    flags = tools["set_symbol_flags"](str(root), [{"reference": "R1", "on_board": False}], allow_connectivity_change=True)
    assert flags["status"] == "ok", flags
    out = nvl.check(str(root), NETS, [BOTH, AMP])
    assert [p["reference"] for p in out["parts_not_in_netlist"]] == ["R1"]
    assert {n["result"] for n in out["nets"]} == {"unknown"} and out["status"] == "incomplete"

    root = copy_fixture(built.parent, tmp_path / "q") / built.name
    (symbol,) = [s for s in write_layer.load(root).find_children("symbol") if sheet_editing._ref(s) == "R1"]
    _rename(root, sheet_editing._uuid(symbol), "R2")
    out = nvl.check(str(root), NETS, [BOTH, AMP])
    assert out["ok"] is False and out["code"] == "netlist_not_trustworthy" and "R2" in out["reason"]


def test_a_hash_reference_that_is_no_power_symbol_is_named(built, tmp_path):
    root = copy_fixture(built.parent, tmp_path / "p") / built.name
    (symbol,) = [s for s in write_layer.load(root).find_children("symbol") if sheet_editing._ref(s) == "R1"]
    _rename(root, sheet_editing._uuid(symbol), "#R1")
    out = nvl.check(str(root), NETS, [BOTH, AMP])
    assert [p["reference"] for p in out["parts_not_in_netlist"]] == ["#R1"] and {n["result"] for n in out["nets"]} == {"unknown"}, out


@pytest.mark.parametrize("listed", [True, False])
def test_pins_kicad_drops_with_the_body_of_a_unit_are_named(built, tmp_path, listed):
    """Without the body of unit 2 in the sheet's library symbol kicad-cli leaves its pins out with exit 0; the placed symbol
    may still list their numbers, or (other writers) list none."""
    root = copy_fixture(built.parent, tmp_path / "p") / built.name
    sheet = write_layer.load(root)
    (amp,) = [s for s in sheet.find_children("symbol") if sheet_editing._ref(s) == "U1"]
    lib = sheet_editing._lib_symbol(sheet, amp)
    lib.children = [c for c in lib.children if c.is_atom or c.name != "symbol" or not c.get_string(0).endswith("_2_1")]
    if not listed:
        amp.children = [c for c in amp.children if c.is_atom or c.name != "pin"]
    write_layer.save(sheet, root)
    out = nvl.check(str(root), NETS, [BOTH])
    assert [p["reference"] for p in out["parts_not_in_netlist"]] == ["U1"] and {n["result"] for n in out["nets"]} == {"unknown"}, out


def test_each_sign_of_a_dropped_pin_counts_alone(built):
    def part(ref: str, *, body: bool, lists: bool, number: str | None = None) -> tuple:
        sheet = write_layer.load(built)
        (symbol,) = [s for s in sheet.find_children("symbol") if sheet_editing._ref(s) == ref]
        lib = sheet_editing._lib_symbol(sheet, symbol)
        gone = "_2_1" if ref == "U1" else "_1_1"
        if not body:
            lib.children = [c for c in lib.children if c.is_atom or c.name != "symbol" or not c.get_string(0).endswith(gone)]
        if not lists:
            symbol.children = [c for c in symbol.children if c.is_atom or c.name != "pin"]
        if number is not None:
            write_layer.set_string(next(p for b in lib.find_children("symbol") for p in b.find_children("pin")).find_children("number")[0], 0, number)
        return sheet, symbol

    assert nvl._dropped_pins(*part("R1", body=True, lists=True), "1", {"1", "2"}) == []
    assert nvl._dropped_pins(*part("R1", body=True, lists=False), "1", {"1"}) == ["2"]  # drawn, not in the netlist
    assert nvl._dropped_pins(*part("R1", body=False, lists=True), "1", set()) == ["1", "2"]  # listed by the symbol alone
    assert nvl._dropped_pins(*part("U1", body=False, lists=False), "2", set()) == ["all of unit 2"]  # the body alone
    assert nvl._dropped_pins(*part("U1", body=True, lists=True), "2", {"5", "6", "7"}) == []  # the other units are not placed
    assert nvl._dropped_pins(*part("R1", body=True, lists=False, number="[1, 3]"), "1", {"1", "_3", "2"}) == []


def _dropped(bodies: dict[str, list[str]], listed: set[str], *, unit: str = "1", token: str = "(body_style 1)", own: tuple[str, ...] = ()) -> list[str]:
    from kicad_tools.sexp import parse_string

    drawn = "".join(f'(symbol "X_{name}" ' + "".join(f'(pin passive line (at 0 0 0) (name "") (number "{n}"))' for n in numbers) + ")"
                    for name, numbers in bodies.items())
    sheet = parse_string(f'(kicad_sch (lib_symbols (symbol "L:X" {drawn})) (symbol (lib_id "L:X") (at 0 0 0) (unit {unit}) {token} '
                         + "".join(f'(pin "{n}")' for n in own) + "))")
    return nvl._dropped_pins(sheet, sheet.find_children("symbol")[0], unit, listed)


def test_a_body_style_never_hides_the_pins_of_a_unit():
    both = {"1_1": ["1", "2"], "1_2": ["1", "2"], "2_1": ["3"], "2_2": ["3"]}
    second = "(body_style 2)"
    assert _dropped(both, {"1", "2"}) == [] == _dropped(both, {"1", "2"}, token=second, own=("1", "2", "3"))
    for missing, token in (("1_1", "(body_style 1)"), ("1_2", second), ("1_2", "(convert 2)")):
        left = {k: v for k, v in both.items() if k != missing}
        assert _dropped(left, set(), token=token) == ["1", "2"]
        assert _dropped({**left, missing: []}, set(), token=token) == ["1", "2"]  # the body is there without its pins
        assert _dropped({k: [] for k in left}, set(), token=token) == ["all of unit 1"]  # nothing says which


def test_a_symbol_with_every_pin_in_unit_0_and_a_space_in_a_number_are_sound():
    assert _dropped({"0_1": ["1", "2"]}, {"1", "2"}) == []
    assert _dropped({"0_1": ["1", "2"]}, {"1"}) == ["2"]
    assert _dropped({"0_1": []}, set(), own=("1", "2")) == ["1", "2"]  # only the placed symbol still lists them
    assert _dropped({"1_0": ["1"]}, {"1"}, token="(body_style 2)") == []  # a body for every style
    assert _dropped({"0_1": []}, set(), unit="2") == ["all of unit 2"]  # only unit 1 can do without a body of its own
    assert _dropped({"1_1": ["1", "", "~"], "2_1": [""]}, {"1"}, own=("1", "", "~")) == []  # pins without a number name nothing
    assert _dropped({"0_1": ["1"], "0_2": ["1"]}, {"1"}, token="(body_style 2)") == []


def test_a_pin_another_unit_carries_too_is_not_taken_for_the_lost_one():
    assert _dropped({"1_1": ["1"], "2_1": ["3"], "2_2": ["3", "1"]}, {"1", "3"}, unit="2", own=("1", "3")) == ["1"]
    assert _dropped({"1_1": ["1"], "2_1": ["3", "1"], "2_2": ["3", "1"]}, {"1", "3"}, unit="2", own=("1", "3")) == []


@pytest.mark.parametrize(("number", "listed"), [  # as kicad-cli 10.0.9 lists them
    ("A 1", "A_1"), ("[2,  3]", "2 __3"), ("[2 ,3]", "2_ 3"), ("[2,3 ]", "2 3_"), ("[2 - 4]", "[2_-_4]"), ("[ 2,3]", "_2 3"),
    ("[1-3, 5]", "1 2 3 _5"), ("[1,2 - 4]", "[1,2_-_4]"), ("[A 1,3]", "A_1 3"), ("[2, ,3]", "2 _ 3")])
def test_a_space_in_a_pin_number_is_read_as_kicad_writes_it(number, listed):
    assert _dropped({"1_1": [number]}, set(listed.split())) == []
    assert _dropped({"1_1": [number]}, set(listed.split()[1:])) == listed.split()[:1]
