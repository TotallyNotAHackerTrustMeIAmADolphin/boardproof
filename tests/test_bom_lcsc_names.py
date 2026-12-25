"""check_bom_against_lcsc, issue 548: the manufacturer part number, the Datasheet link and the board's alias fields.

A symbol was copied and only Value and LCSC were changed, so its MPN or Part field and its Datasheet still named the
old part, and the line was "ok". Same fixture project as tests/test_bom_lcsc.py. Real index entries: C96446
CL10A106MA8NRNC, C23137 0603WAF3303T5E, C25804 0603WAF1002T5E, C7955 LM393DR2G; C437430 is not in the index.
No network: the live lookup uses a stub with the SourcingProvider contract.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp

from boardproof import bom_lcsc, write_layer
from boardproof.sourcing.models import PartResult
from tests import test_bom_lcsc as _bom
from tests.test_bom_lcsc import FIXTURES, _lines, _no_network, _Registry, _set

# the fixtures of tests/test_bom_lcsc.py, reused
_template = _bom._template
tools = _bom.tools
project = _bom.project


def _codes(line: dict) -> dict[str, str]:
    return {f["code"]: f["severity"] for f in line["findings"]}


def _line(project, **kwargs) -> dict:
    return _lines(bom_lcsc.check_bom(str(project), references=["R10"], **kwargs))["R10"]


def test_a_part_field_equal_to_the_value_is_not_judged_and_is_not_ok(project, tools) -> None:
    _set(tools, project, "R10", LCSC="C96446", Value="LM1117-3.3", Part="LM1117-3.3")
    line = _line(project)
    assert line["name_check"]["status"] == "unknown" and line["severity"] == "info" and line["name_check"]["reason"]


def test_a_part_field_that_names_another_catalogue_part_is_an_error_even_if_short(project, tools) -> None:
    _set(tools, project, "R10", LCSC="C96446", Value="SS14", Part="SS14")  # an index part number of 4 characters
    assert _codes(_line(project))["part_name_mismatch"] == "error"


def test_one_wrong_field_beside_a_right_one_is_still_an_error(project, tools) -> None:
    _set(tools, project, "R10", LCSC="C96446", MPN="CL10A106MA8NRNC", Part="CL10A475KO8NNNC")
    line = _line(project)
    assert line["severity"] == "error" and line["name_check"]["status"] == "mismatch"


def test_no_name_field_makes_no_claim(project, tools) -> None:
    _set(tools, project, "R10", LCSC="C96446")
    line = _line(project)
    assert line["name_check"]["status"] == "no_name_field" and line["severity"] == "ok"


def test_a_name_with_no_usable_lcsc_number_is_unknown(project, tools) -> None:
    _set(tools, project, "R10", LCSC="", MPN="CL10A475KO8NNNC")
    line = _line(project)
    assert line["name_check"]["status"] == "unknown" and "LCSC" in line["name_check"]["reason"]


def test_a_part_outside_the_index_is_unknown_with_a_reason_never_ok(project, tools, monkeypatch) -> None:
    _no_network(monkeypatch)
    _set(tools, project, "R10", LCSC="C437430", MPN="TCC1210X7R225K101MT")
    line = _line(project)
    check = line["name_check"]
    assert check["status"] == "unknown" and "local index" in check["reason"] and "include_stock" in check["reason"]
    assert _codes(line)["part_name_unknown"] == "info" and line["severity"] != "ok"


def _stub(mpn_by_number: dict[str, list[str]]):
    def answer(q):
        return [PartResult(manufacturer="Acme", mpn=m, provider="stub", lcsc_id=q, stock_qty=100) for m in mpn_by_number.get(q, [])], []

    return _Registry(answer)


def test_a_live_lookup_names_the_part_the_index_does_not_hold(project, tools) -> None:
    _set(tools, project, "R10", LCSC="C437430", MPN="TCC1210X7R225K101MT")
    line = _line(project, include_stock=True, registry=_stub({"C437430": ["GCJ32DC72A475KE01L"]}))
    check = line["name_check"]
    assert check["status"] == "mismatch" and check["catalogue_source"] == "stub" and line["severity"] == "error"
    assert check["catalogue_mpn"] == "GCJ32DC72A475KE01L"


@pytest.mark.parametrize("answers", [[], ["C437430"], ["AAAA1111", "BBBB2222"]])
def test_a_live_lookup_without_one_part_number_stays_unknown(project, tools, answers) -> None:
    _set(tools, project, "R10", LCSC="C437430", MPN="TCC1210X7R225K101MT")
    line = _line(project, include_stock=True, registry=_stub({"C437430": answers}))
    assert line["name_check"]["status"] == "unknown" and line["severity"] != "ok" and line["name_check"]["reason"]


def test_a_descriptive_catalogue_name_is_not_a_reason_for_an_error(project, tools) -> None:
    _set(tools, project, "R10", LCSC="C437430", MPN="TYPE-C-31-M-12")
    line = _line(project, include_stock=True, registry=_stub({"C437430": ["Connector, USB-TYPE-C-16P"]}))
    assert line["name_check"]["status"] == "unknown" and line["severity"] != "error"


@pytest.mark.parametrize("url", [
    "www.lcsc.com/product-detail/C5449052.html",
])
def test_a_datasheet_link_of_another_number_is_a_warning(project, tools, url) -> None:
    _set(tools, project, "R10", LCSC="C437430", Datasheet=url)
    line = _line(project)
    assert _codes(line)["datasheet_lcsc_mismatch"] == "warning" and line["severity"] == "warning", line
    message = next(f["message"] for f in line["findings"] if f["code"] == "datasheet_lcsc_mismatch")
    assert "C5449052" in message and "C437430" in message


def _add_board_fields(board: Path, reference: str, fields: dict[str, str]) -> None:
    from boardproof import raw_geometry

    root = write_layer.load(board)
    [footprint] = [f for f in root.find_children("footprint") if raw_geometry.reference_of(f) == reference]
    for name, value in fields.items():
        footprint.children.append(SExp.list("property", write_layer.string(name), write_layer.string(value)))
    write_layer.save(root, board)


def _board(tmp_path, fields: dict[str, str]) -> Path:
    board = tmp_path / "simple_led.kicad_pcb"
    shutil.copy(FIXTURES / "simple_led.kicad_pcb", board)
    _add_board_fields(board, "R1", fields)
    return board


def test_the_data_note_states_the_name_rules(project) -> None:
    data = bom_lcsc.check_bom(str(project))["data"]
    assert "part_name_mismatch" in data["name_rules"] and "include_stock" in data["name_rules"]


# ---------------------------------------------------------------------------- review round 1


def test_a_part_equal_to_the_value_is_not_dropped_when_another_field_matches(project, tools) -> None:
    _set(tools, project, "R10", LCSC="C7955", Value="LM358", Part="LM358", MPN="LM393DR2G")
    line = _line(project)
    assert line["name_check"]["status"] == "unknown" and _codes(line)["part_name_unknown"] == "info" and line["severity"] != "ok", line
    assert "Part=LM358" in line["name_check"]["reason"]


def _unit_fields(monkeypatch, per_unit: list[dict[str, str]]) -> None:
    """Each unit of U9 gets its own extra properties (set_properties copies a field to every unit)."""
    real = bom_lcsc.field_check._props
    seen: list[int] = []

    def fake(node):
        got = dict(real(node))
        if got.get("Reference") == "U9":
            got.update(per_unit[len(seen) % len(per_unit)])
            seen.append(1)
        return got

    monkeypatch.setattr(bom_lcsc.field_check, "_props", fake)


def _u9(project, tools) -> None:
    spec = {"lib_id": "Amplifier_Operational:LM324", "ref": "U9", "value": "LM324", "y": 40.0}
    placed = tools["add_symbols"](str(project), [{**spec, "x": 150.0, "unit": 1}, {**spec, "x": 190.0, "unit": 2}])
    assert placed["status"] == "ok", placed


def test_the_board_alias_check_runs_on_a_units_disagree_line(project, tools, tmp_path, monkeypatch) -> None:
    _u9(project, tools)
    _unit_fields(monkeypatch, [{"LCSC": "C7955"}, {"LCSC": "C1525"}])
    board = tmp_path / "simple_led.kicad_pcb"
    shutil.copy(FIXTURES / "simple_led.kicad_pcb", board)
    from boardproof import raw_geometry

    root = write_layer.load(board)
    [footprint] = [f for f in root.find_children("footprint") if raw_geometry.reference_of(f) == "R1"]
    [ref] = [n for n in footprint.find_children("property") if n.values[0] == "Reference"] or [None]
    if ref is not None:
        write_layer.set_string(ref, 1, "U9")
    else:
        [text] = [n for n in footprint.find_children("fp_text") if str(n.values[0]) == "reference"]
        write_layer.set_string(text, 1, "U9")
    write_layer.save(root, board)
    _add_board_fields(board, "U9", {"LCSC": "C534334", "LCSC Part": "C501507"})
    line = _lines(bom_lcsc.check_bom(str(project), references=["U9"], pcb_path=str(board)))["U9"]
    assert {"units_disagree", "board_alias_fields_disagree"} <= set(_codes(line)), line


@pytest.mark.parametrize("value", [
    "CL10A475KO8NNNC", "0603WAF4303T5E", "TCC1210X7R225K101MT", "MCP6002T-I/SN", "GCJ32DC72A475KE01L",
])
def test_the_strict_part_number_form(value) -> None:
    assert bom_lcsc._is_strict_part_number(value)


@pytest.mark.parametrize("value", [
    "AB1C234",  # short
    "ESP32-WROOM-32E_N4", "CL10A475 KO8NNNC",  # underscore, two tokens
    "AB123456",  # two groups only
    "AB12-CD-EFG",  # two digits only
    "1234-5678-9012", "1234-A-5678-90",  # fewer than two letters
    "Abcde12X34", "schottky40v1a",  # words
    "AB12C-4x0603",  # a dimension
    "CAP0603X7R1", "SOT23-6L-AB12",  # starts like a kind or package
    "AB-12CD-100nF", "NPN-40V-200mA",  # holds a value
])
def test_what_is_not_a_strict_part_number(value) -> None:
    assert not bom_lcsc._is_strict_part_number(value)


@pytest.mark.parametrize("value", ["R", "LED", "10uF", "100nF/50V", "4k7", "4k75", "1%", "0603", "SOT-23-5", "Conn_01x02", "R_Small_US", "2.54mm"])
def test_the_clear_generic_kinds(value) -> None:
    assert bom_lcsc._is_generic(value)


@pytest.mark.parametrize("value", ["78M05", "1729128", "22-23-2021", "BSS138_R1_00001", "1N4148", "2N7002", "LM358", "CAP0603"])
def test_what_is_not_clearly_generic(value) -> None:
    assert not bom_lcsc._is_generic(value)
