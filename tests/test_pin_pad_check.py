"""check_symbol_pins_vs_pads: symbol pins against footprint pads (issue 460 item 13, part 1)."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

from kicad_tools.sexp import parse_string

from boardproof import pin_pad_check

FIXTURES = Path(__file__).parent / "fixtures"

# a MOSFET-like symbol: pins 1-5 (1-3 S, 4 G, 5 D), in two sub-symbols as KiCad stores them
MOSFET = parse_string(
    '(symbol "L:Q" (symbol "Q_0_1" (pin passive line (at 0 0 0) (length 2) (name "S") (number "1")))'
    ' (symbol "Q_1_1" (pin passive line (at 0 0 0) (length 2) (name "S") (number "2"))'
    ' (pin passive line (at 0 0 0) (length 2) (name "S") (number "3"))'
    ' (pin input line (at 0 0 0) (length 2) (name "G") (number "4"))'
    ' (pin passive line (at 0 0 0) (length 2) (name "D") (number "5"))))'
)


def _pad(number: str, kind: str = "smd", layers: str = '"F.Cu" "F.Paste" "F.Mask"') -> str:
    return f'(pad "{number}" {kind} rect (at 0 0) (size 1 1) (layers {layers}))'


def _board(*pads: str, ref: str = "Q1") -> object:
    return parse_string(
        f'(kicad_pcb (version 20240108) (footprint "Pkg:TDSON-8" (layer "F.Cu") (at 10 10)'
        f' (property "Reference" "{ref}") {" ".join(pads)}))'
    )


def test_an_under_pinned_mosfet_leaves_pads_6_7_8_and_the_exposed_pad_unmapped():
    board = _board(*(_pad(str(n)) for n in range(1, 9)), _pad("9"))
    out = pin_pad_check.compare([("Q1", MOSFET)], board)
    assert out["status"] == "findings"
    assert out["parts"] == [{"ref": "Q1", "footprint": "Pkg:TDSON-8", "unmapped_pads": ["6", "7", "8", "9"], "pins_without_pad": []}]
    assert out["summary"]["parts_with_findings"] == 1
    assert out["summary"]["unmapped_pads"] == 4


def test_a_pin_with_no_pad_is_listed():
    out = pin_pad_check.compare([("Q1", MOSFET)], _board(*(_pad(str(n)) for n in range(1, 5))))
    assert out["parts"][0]["pins_without_pad"] == ["5"]
    assert out["parts"][0]["unmapped_pads"] == []


def test_a_matching_part_and_same_number_exposed_pads_are_clean():
    pads = [_pad(str(n)) for n in range(1, 6)] + [_pad("5"), _pad("5", "thru_hole", '"*.Cu"')]
    out = pin_pad_check.compare([("Q1", MOSFET)], _board(*pads))
    assert out["status"] == "none_found"
    assert out["parts"] == []
    assert out["summary"]["parts_checked"] == 1


def test_mechanical_and_non_copper_pads_are_skipped():
    pads = [_pad(str(n)) for n in range(1, 6)] + [_pad("", "np_thru_hole", '"*.Cu" "*.Mask"'), _pad("7", "np_thru_hole", '"*.Cu"'),
                                                  _pad("8", "smd", '"F.Paste"')]
    out = pin_pad_check.compare([("Q1", MOSFET)], _board(*pads))
    assert out["status"] == "none_found", out


def test_unknown_data_is_incomplete_never_clean():
    pads = [_pad(str(n)) for n in range(1, 6)]
    missing_symbol = pin_pad_check.compare([("Q1", None)], _board(*pads))
    assert missing_symbol["status"] == "incomplete"
    assert missing_symbol["incomplete"] == [{"ref": "Q1", "reason": "lib_symbol_not_found"}]
    not_on_board = pin_pad_check.compare([("Q2", MOSFET)], _board(*pads))
    assert not_on_board["status"] == "incomplete"
    assert not_on_board["incomplete"] == [{"ref": "Q2", "reason": "footprint_not_on_board"}]
    twice = parse_string('(kicad_pcb (footprint "A" (property "Reference" "Q1")) (footprint "B" (property "Reference" "Q1")))')
    assert pin_pad_check.compare([("Q1", MOSFET)], twice)["incomplete"] == [{"ref": "Q1", "reason": "duplicate_reference_on_board"}]


def test_a_finding_beside_unknown_data_stays_incomplete():
    out = pin_pad_check.compare([("Q1", MOSFET), ("Q2", None)], _board(*(_pad(str(n)) for n in range(1, 9))))
    assert out["status"] == "incomplete"
    assert out["parts"][0]["unmapped_pads"] == ["6", "7", "8"]


def test_the_simple_led_project_is_clean_and_not_written(tmp_path):
    for name in ("simple_led.kicad_sch", "simple_led.kicad_pcb", "simple_led.kicad_pro"):
        shutil.copy(FIXTURES / name, tmp_path / name)
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()}
    out = pin_pad_check.check(str(tmp_path / "simple_led.kicad_sch"), str(tmp_path / "simple_led.kicad_pcb"))
    assert out["status"] == "none_found", out
    assert out["summary"]["parts_checked"] == 3
    assert {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()} == before


def test_unreadable_input_is_an_error(tmp_path):
    shutil.copy(FIXTURES / "simple_led.kicad_sch", tmp_path / "a.kicad_sch")
    assert pin_pad_check.check(str(tmp_path / "a.kicad_sch"), str(FIXTURES / "simple_led.kicad_pro"))["status"] == "error"  # not an s-expression
    assert pin_pad_check.check(str(tmp_path / "a.kicad_sch"), str(FIXTURES / "simple_led.kicad_sch"))["status"] == "error"  # not a board
    assert pin_pad_check.check(str(tmp_path / "a.kicad_sch"), str(tmp_path / "none.kicad_pcb"))["status"] == "error"
    assert pin_pad_check.check(str(tmp_path / "none.kicad_sch"), str(FIXTURES / "simple_led.kicad_pcb"))["status"] == "error"


def test_a_missing_sub_sheet_makes_the_result_incomplete(tmp_path):
    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets import schematic as schematic_toolset

    for name in ("simple_led.kicad_sch", "simple_led.kicad_pcb", "simple_led.kicad_pro"):
        shutil.copy(FIXTURES / name, tmp_path / name)
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]
    sch = tmp_path / "simple_led.kicad_sch"
    assert tools["create_sheets"](str(sch), [{"file": "child.kicad_sch"}])["status"] == "ok"
    assert tools["add_sheet_symbols"](str(sch), [{"file": "child.kicad_sch", "name": "Child", "x": 152.4, "y": 38.1,
                                                  "width": 25.4, "height": 25.4,
                                                  "pins": [{"name": "SIG", "direction": "input", "side": "left"}]}])["status"] == "ok"
    (tmp_path / "child.kicad_sch").unlink()
    out = pin_pad_check.check(str(sch), str(tmp_path / "simple_led.kicad_pcb"))
    assert out["status"] == "incomplete", {k: out[k] for k in ("sheets", "sheet_problems")}
    assert out["sheet_problems"]


def _copy_simple_led(tmp_path):
    for name in ("simple_led.kicad_sch", "simple_led.kicad_pcb", "simple_led.kicad_pro"):
        shutil.copy(FIXTURES / name, tmp_path / name)
    return tmp_path / "simple_led.kicad_sch", tmp_path / "simple_led.kicad_pcb"


def test_power_symbols_are_skipped(tmp_path):
    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets import schematic as schematic_toolset

    sch, pcb = _copy_simple_led(tmp_path)
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]
    ref = next(r for r in ("#PWR01", "#PWR02", "#FLG01") if f'"{r}"' in sch.read_text(encoding="utf-8"))
    done = tools["set_properties"](str(sch), [{"reference": ref, "set": {"Footprint": "Pkg:Any"}}])
    assert done["ok"] is True, done  # a power symbol with a footprint is still not a part
    out = pin_pad_check.check(str(sch), str(pcb))
    assert out["incomplete"] == [] and out["summary"]["parts_checked"] == 3  # #PWR and #FLG are not parts


def test_an_on_board_no_symbol_is_not_checked(tmp_path):
    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets import schematic as schematic_toolset

    sch, pcb = _copy_simple_led(tmp_path)
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]
    ref = next(r for r in ("R1", "D1", "J1") if r in sch.read_text(encoding="utf-8"))
    done = tools["set_symbol_flags"](str(sch), [{"reference": ref, "on_board": False}], allow_connectivity_change=True)
    assert done["ok"] is True, done
    out = pin_pad_check.check(str(sch), str(pcb))
    assert out["status"] == "none_found", out
    assert out["summary"]["parts_checked"] == 2


def test_an_empty_number_copper_pad_is_unmapped_even_beside_an_empty_numbered_pin():
    symbol = parse_string('(symbol "L:X" (pin passive line (at 0 0 0) (length 2) (name "A") (number "1"))'
                          ' (pin passive line (at 0 0 0) (length 2) (name "B") (number "")))')
    out = pin_pad_check.compare([("Q1", symbol)], _board(_pad("1"), _pad("")))
    assert out["parts"][0]["unmapped_pads"] == [""]


def test_one_reference_on_two_different_lib_symbols_is_incomplete():
    other = parse_string('(symbol "L:R" (pin passive line (at 0 0 0) (length 2) (name "A") (number "1")))')
    out = pin_pad_check.compare([("Q1", MOSFET), ("Q1", other)], _board(*(_pad(str(n)) for n in range(1, 6))))
    assert out["status"] == "incomplete"
    assert out["incomplete"] == [{"ref": "Q1", "reason": "duplicate_reference_in_schematic"}]


def test_units_of_one_part_are_one_part():
    out = pin_pad_check.compare([("Q1", MOSFET), ("Q1", MOSFET)], _board(*(_pad(str(n)) for n in range(1, 6))))
    assert out["status"] == "none_found"


def test_nothing_checked_is_incomplete():
    out = pin_pad_check.compare([], _board(_pad("1")))
    assert out["status"] == "incomplete"
    assert out["incomplete"] == [{"ref": "", "reason": "no_parts_checked"}]
