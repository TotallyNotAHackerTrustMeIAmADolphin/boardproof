"""check_bom_against_lcsc (GitHub issue 123): the parts of a project checked against LCSC data in one call.

Reproduction of the need: a 0402 part was suggested for a 0603 footprint, and the check was one
lookup_jlcpcb_part_tiers call per part. Fixture: the project of tests/test_check_symbol_fields.py (built only
through the tools and the write layer, R1 root sheet, R10 Connectors sheet, R20 MCU sheet, R32 to R34, with
R30 DNP, R31 off board and #PWR01 power skipped); the LCSC and Footprint properties are then set through
set_properties. Real index entries used (read from the shipped index): C25804 Basic R_0603, C17414 Basic
R_0805, C1525 Basic C_0402, C4172 Preferred R_0603, C7955 Basic SOIC-8, C2040 Extended QFN (no recognised
package). No test makes a network call: stock comes from a stub with the SourcingProvider contract.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from boardproof import bom_lcsc, field_check
from boardproof.sourcing.models import PartResult
from tests import _kicad_faults as _faults
from tests import test_check_symbol_fields as _check
from tests import test_sheet_pins as _base
from tests._fixture_copy import copy_fixture

FIXTURES = Path(__file__).parent / "fixtures"
RES = "Resistor_SMD:R_0603_1608Metric"
CAP0402 = "Capacitor_SMD:C_0402_1005Metric"


@pytest.fixture(scope="module")
def _template(tmp_path_factory) -> Path:
    return _check.build_template(tmp_path_factory)


@pytest.fixture
def tools() -> dict:
    return _base._tools()


@pytest.fixture
def project(_template, tmp_path, tools) -> Path:
    copy_fixture(_template.parent, tmp_path / "proj")
    path = tmp_path / "proj" / _template.name
    _set(tools, path, "R32", Lcsc="")  # issue 460 item 16 reads "Lcsc" too: the shared fixture's C1 would add a stock lookup
    return path


def _set(tools: dict, project: Path, ref: str, **fields: str) -> None:
    sheet = {"R10": "connectors.kicad_sch", "R20": "mcu.kicad_sch"}.get(ref)
    path = project.parent / sheet if sheet else project
    done = tools["set_properties"](str(path), [{"reference": ref, "set": fields}], root_sch=str(project))
    assert done["status"] == "ok", done


class _Registry:
    """The SourcingProvider contract (ProviderRegistry.providers and search_all), counting its calls."""

    def __init__(self, answer, providers: int = 1) -> None:
        self.answer, self.calls, self._n = answer, [], providers

    def providers(self) -> list:
        return [object()] * self._n

    def search_all(self, query: str, *, limit: int = 20):
        self.calls.append(query)
        return self.answer(query)


def _part(number: str, stock: int | None) -> PartResult:
    return PartResult(manufacturer="Acme", mpn="M-" + number, provider="stub", lcsc_id=number, stock_qty=stock)


def _lines(result: dict) -> dict[str, dict]:
    return {ln["reference"]: ln for ln in result["lines"]}


# ---------------------------------------------------------------------------- package tokens and fit


@pytest.mark.parametrize("name,token", [
    ("Resistor_SMD:R_0603_1608Metric", "0603"), ("PCM_JLCPCB:C_0402", "0402"), ("Diode_SMD:D_0805_2012Metric", "0805"),
    ("LED_SMD:LED_0603_1608Metric", "0603"), ("Package_SO:SOIC-8_3.9x4.9mm_P1.27mm", "SOIC-8-p1.27"),
    ("PCM_JLCPCB:SOIC-8_L5.0-W4.0-P1.27-LS6.0-BL", "SOIC-8-p1.27"), ("Package_TO_SOT_SMD:SOT-23", "SOT-23-3"),
    ("Package_TO_SOT_SMD:SOT-23-5", "SOT-23-5"), ("PCM_JLCPCB:Q_SOT-23", "SOT-23-3"), ("Diode_SMD:D_SMA", "SMA"),
    ("PCM_JLCPCB:D_DO-214AC(SMA)", "SMA"), ("PCM_JLCPCB:D_SMC(DO-214AB)", "SMC"), ("Diode_SMD:D_SOD-123F", "SOD-123"),
    ("PCM_JLCPCB:D_SOD-123FL", "SOD-123"), ("Package_SO:TSSOP-14_4.4x5mm_P0.65mm", "TSSOP-14-w4.4-p0.65"),
])
def test_package_token_recognises(name, token) -> None:
    assert bom_lcsc.package_token(name) == token


@pytest.mark.parametrize("name", [
    "Crystal_SMD:Crystal_SMD_0603-2Pin_6.0x3.5mm",  # a crystal whose name holds 0603 is not a 0603 chip
    "Package_DFN_QFN:DFN0603", "PCM_JLCPCB:R_0603x4", "Resistor_SMD:R_Array_Convex_4x0603", "Package_TO_SOT_SMD:SOT-23W",
    "PCM_JLCPCB:D_SMAF", "Package_QFP:LQFP-48_7x7mm_P0.5mm", "", None, 5,
])
def test_package_token_declines_what_it_does_not_know(name) -> None:
    assert bom_lcsc.package_token(name) is None


def test_fit_is_match_mismatch_or_unknown_never_a_default_pass() -> None:
    assert bom_lcsc.footprint_fit("PCM_JLCPCB:C_0402", CAP0402)["fit"] == "match"
    bad = bom_lcsc.footprint_fit("PCM_JLCPCB:C_0402", "Capacitor_SMD:C_0603_1608Metric")
    assert bad["fit"] == "mismatch" and bad["part_package"] == "0402" and bad["placed_package"] == "0603"
    assert bom_lcsc.footprint_fit("PCM_JLCPCB:SOIC-8_L5.0-W4.0-P1.27-LS6.0-BL", "Package_SO:SOIC-14_3.9x8.7mm_P1.27mm")["fit"] == "mismatch"
    assert bom_lcsc.footprint_fit(None, CAP0402)["fit"] == "unknown"
    assert bom_lcsc.footprint_fit("PCM_JLCPCB:C_0402", "Connector:Odd")["fit"] == "unknown"
    assert bom_lcsc.footprint_fit("PCM_JLCPCB:QFN-56-1EP_7x7mm_P0.4mm", "Package_DFN_QFN:QFN-56")["fit"] == "unknown"
    assert bom_lcsc.footprint_fit(None, None)["fit"] == "unknown"


# ---------------------------------------------------------------------------- offline behaviour and stock


def test_the_stock_figure_comes_from_a_provider_only_when_asked(project, tools) -> None:
    _set(tools, project, "R10", LCSC="C25804")
    _set(tools, project, "R34", LCSC="C25804")
    reg = _Registry(lambda q: ([_part(q, 1200)], []))
    result = bom_lcsc.check_bom(str(project), include_stock=True, registry=reg)
    assert reg.calls == ["C25804"]  # one search per distinct LCSC number
    for ref in ("R10", "R34"):
        assert _lines(result)[ref]["stock"] == {"status": "known", "qty": 1200, "source": "stub", "source_kind": "api"}
    assert "network" in result["data"]["stock"] and "not queried" not in result["data"]["stock"]


# ---------------------------------------------------------------------------- the board's footprint


def test_an_unreadable_board_is_a_refusal_not_a_fall_back_to_the_schematic(project, tmp_path) -> None:
    bad = tmp_path / "bad.kicad_pcb"
    shutil.copy(FIXTURES / "simple_led.kicad_pcb", bad)
    _faults.rewrite_bytes(bad, lambda data: data[: len(data) // 2])  # a truncated board
    result = bom_lcsc.check_bom(str(project), pcb_path=str(bad))
    assert result["ok"] is False and result["code"] == "pcb_unreadable"


# ---------------------------------------------------------------------------- refusals and read-only


def test_a_missing_sheet_is_refused(tmp_path) -> None:
    result = bom_lcsc.check_bom(str(tmp_path / "nope.kicad_sch"))
    assert result["ok"] is False and result["code"] == "file_not_found"


# ---------------------------------------------------------------------------- review round 1


def test_a_wide_or_exposed_pad_or_connector_package_is_never_a_match() -> None:
    fit = bom_lcsc.footprint_fit
    assert fit("PCM_JLCPCB:SOIC-8_L5.3-W5.3-P1.27-LS8.0-BL", "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm")["fit"] == "unknown"  # wide part, narrow footprint
    assert fit("PCM_JLCPCB:SOIC-16_L9.9-W3.9-P1.27-LS6.0-BL", "Package_SO:SOIC-16W_7.5x10.3mm_P1.27mm")["fit"] == "unknown"  # narrow part, wide footprint
    assert fit("PCM_JLCPCB:SOIC-8_L4.9-W3.9-P1.27-LS6.0-BL", "Package_SO:SOIC-8-1EP_3.9x4.9mm_P1.27mm_EP2.29x3mm")["fit"] == "unknown"
    assert fit("PCM_JLCPCB:SOIC-8-1EP_L4.9-W3.9-P1.27", "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm")["fit"] == "unknown"
    assert fit("PCM_JLCPCB:D_SMA", "Connector_Coaxial:SMA_Amphenol_901-144_Vertical")["fit"] == "unknown"  # an SMA coax connector is not an SMA diode
    assert bom_lcsc.package_token("Connector_Coaxial:SMA_Amphenol_901-144_Vertical") is None
    assert fit("PCM_JLCPCB:D_SMA", "Diode_SMD:D_SMA")["fit"] == "match"
    assert fit("PCM_JLCPCB:D_SMA", "Diode_SMD:D_SMB")["fit"] == "mismatch"


def test_sop_and_soic_are_one_family_so_the_same_land_pattern_is_not_a_mismatch() -> None:
    fit = bom_lcsc.footprint_fit
    assert fit("PCM_JLCPCB:SOIC-8_L4.9-W3.9-P1.27-LS6.0-BL", "Package_SO:SOP-8_3.9x4.9mm_P1.27mm")["fit"] == "match"
    assert fit("PCM_JLCPCB:SOIC-8_L4.9-W3.9-P1.27-LS6.0-BL", "Package_SO:SOIC-14_3.9x8.7mm_P1.27mm")["fit"] == "mismatch"
    assert fit("PCM_JLCPCB:SOIC-8_L5.0-W4.0-P1.27-LS6.0-BL", "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm")["fit"] == "match"
    assert fit("PCM_JLCPCB:TSSOP-10_3x3mm_P0.5mm", "Package_SO:TSSOP-10_3x3mm_P0.5mm")["fit"] == "match"
    assert fit("PCM_JLCPCB:TSSOP-16_4.4x5mm_P0.65mm", "Package_SO:TSSOP-16_5.3x5mm_P0.65mm")["fit"] != "match"


def test_a_duplicate_reference_on_the_board_is_a_warning_and_the_fit_is_not_guessed(project, tools, tmp_path) -> None:
    board = tmp_path / "dup.kicad_pcb"
    shutil.copy(FIXTURES / "simple_led.kicad_pcb", board)
    tree = _write_layer_load(board)
    rename_board_reference(tree, "D1", "R1")  # a second footprint named R1 (the LED, another footprint)
    _write_layer_save(tree, board)
    _set(tools, project, "R1", LCSC="C25804", Footprint=RES)
    line = _lines(bom_lcsc.check_bom(str(project), pcb_path=str(board)))["R1"]
    assert "duplicate_board_reference" in {f["code"] for f in line["findings"]}
    assert line["footprint_fit"]["fit"] == "unknown" and line["severity"] != "error"


def _write_layer_load(path):
    from boardproof import write_layer

    return write_layer.load(path)


def _write_layer_save(tree, path) -> None:
    from boardproof import write_layer

    write_layer.save(tree, path)


def rename_board_reference(tree, old: str, new: str) -> None:
    from boardproof import write_layer

    for fp in tree.find_children("footprint"):
        for child in fp.children:
            if not child.is_atom and child.name == "fp_text" and child.get_string(0) == "reference" and child.get_string(1) == old:
                write_layer.set_string(child, 1, new)
                return
    raise AssertionError(old)


def test_pitch_pin_count_and_universal_footprints_are_not_blurred() -> None:
    fit = bom_lcsc.footprint_fit
    assert fit("PCM_JLCPCB:SOIC-8_L4.9-W3.9-P1.27-LS6.0-BL", "Package_SO:SOIC-8_3.81x9.347mm_P2.54mm")["fit"] == "mismatch"  # a 2.54 mm pitch SOIC-8
    assert fit("PCM_JLCPCB:TSSOP-16_L5.0-W4.4-P0.65-LS6.4-BL", "Package_SO:TSSOP-16_4.4x3.6mm_P0.4mm")["fit"] == "mismatch"
    assert fit("PCM_JLCPCB:TSSOP-16_L5.0-W4.4-P0.65-LS6.4-BL", "Package_SO:TSSOP-16_4.4x5mm_P0.65mm")["fit"] == "match"
    assert fit("PCM_JLCPCB:SOIC-8_L4.9-W3.9-LS6.0-BL", "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm")["fit"] == "unknown"  # no pitch: not decided
    assert fit("PCM_JLCPCB:D_SMC", "Diode_SMD:D_SMB-SMC_Universal_Handsoldering")["fit"] == "unknown"
    assert fit("PCM_JLCPCB:Q_SOT-89-3L", "Package_TO_SOT_SMD:SOT-89-5_Handsoldering")["fit"] == "mismatch"
    assert fit("PCM_JLCPCB:Q_SOT-89-3L", "Package_TO_SOT_SMD:SOT-89-3")["fit"] == "match"


# ---------------------------------------------------------------------------- review round 2


def test_ssop_tssop_and_msop_of_one_pin_count_are_unknown_across_families() -> None:
    fit = bom_lcsc.footprint_fit
    assert fit("PCM_JLCPCB:TSSOP-10_3x3mm_P0.5mm", "Package_SO:MSOP-10_3x3mm_P0.5mm")["fit"] == "unknown"  # ADS1115IDGS, the same land pattern
    assert fit("PCM_JLCPCB:TSSOP-8_3x3mm_P0.65mm", "Package_SO:MSOP-8_3x3mm_P0.65mm")["fit"] == "unknown"
    assert fit("PCM_JLCPCB:SSOP-16_4.4x5mm_P0.65mm", "Package_SO:TSSOP-16_4.4x5mm_P0.65mm")["fit"] == "unknown"
    assert "family" in fit("PCM_JLCPCB:TSSOP-10_3x3mm_P0.5mm", "Package_SO:MSOP-10_3x3mm_P0.5mm")["reason"]
    assert fit("PCM_JLCPCB:TSSOP-10_3x3mm_P0.5mm", "Package_SO:TSSOP-10_3x3mm_P0.5mm")["fit"] == "match"  # one family stays compared
    assert fit("PCM_JLCPCB:TSSOP-10_3x3mm_P0.5mm", "Package_SO:MSOP-12_3x4.039mm_P0.65mm")["fit"] == "mismatch"  # another pin count is a different package


def test_a_width_off_the_standard_values_is_unknown_not_rounded_onto_one() -> None:
    token = bom_lcsc.package_token
    assert token("Package_SO:SSOP-8_2.95x2.8mm_P0.65mm") is None  # 2.95 is not 3.0
    assert token("Package_SO:MSOP-8_3x3mm_P0.65mm") == "MSOP-8-w3-p0.65"
    assert token("Package_SO:TSSOP-16_4.4x5mm_P0.65mm") == "TSSOP-16-w4.4-p0.65"
    assert token("Package_SO:TSSOP-16_4.42x5mm_P0.65mm") == "TSSOP-16-w4.4-p0.65"  # within 0.03 of a standard value
    assert token("Package_SO:TSSOP-16_4.44x5mm_P0.65mm") is None  # 0.04 off is outside the 0.03 tolerance
    assert token("Package_SO:TSSOP-16_4.5x5mm_P0.65mm") is None
    assert bom_lcsc.footprint_fit("PCM_JLCPCB:SSOP-8_3x3mm_P0.65mm", "Package_SO:SSOP-8_2.95x2.8mm_P0.65mm")["fit"] == "unknown"


@pytest.mark.parametrize("width,known", [("3.8", True), ("3.75", False), ("4.1", True), ("4.15", False)])
def test_the_narrow_soic_body_bounds_are_pinned(width, known) -> None:
    token = bom_lcsc.package_token(f"Package_SO:SOIC-8_{width}x4.9mm_P1.27mm")
    assert (token == "SOIC-8-p1.27") is known and (token is None) is (not known)


def test_an_unnumbered_sot_is_three_pins() -> None:
    token = bom_lcsc.package_token
    assert token("PCM_JLCPCB:SOT-223_L6.5-W3.5-P2.30-LS7.0-BR") == "SOT-223-3"
    assert token("PCM_JLCPCB:Q_SOT-89") == "SOT-89-3"
    assert token("PCM_JLCPCB:Q_SOT-323") == "SOT-323-3"
    assert token("Package_TO_SOT_SMD:SOT-223-5") == "SOT-223-5" and token("Package_TO_SOT_SMD:SOT-89-5") == "SOT-89-5"


def test_a_diode_package_name_needs_the_d_prefix() -> None:
    assert bom_lcsc.package_token("Diode_SMD:D_SMA") == "SMA"
    assert bom_lcsc.package_token("Diode_SMD:SMA_Something") is None


# ---------------------------------------------------------------------------- LCSC field aliases (issue 460 item 16)


def test_the_bom_reads_every_name_of_the_lcsc_alias_group_and_the_group_is_one_list() -> None:
    # Review FOLLOW-UP: the BOM check and the alias finder of issue 407 read one list, so a name one of them knows the other knows too.
    assert bom_lcsc.LCSC_FIELDS[: len(field_check.LCSC_ALIASES)] == field_check.LCSC_ALIASES
    assert field_check.ALIAS_GROUPS[0] is field_check.LCSC_ALIASES
    assert set(bom_lcsc.LCSC_FIELDS) - set(field_check.LCSC_ALIASES) == {"Supplier Part"}
