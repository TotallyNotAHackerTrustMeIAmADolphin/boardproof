"""A library symbol copied into a sheet holds only what the sheet's file version knows (GitHub issue 673).

What KiCad 8.0.9 and 9.0.9 read was measured once with their own kicad-cli (docs/ARCHITECTURE.md, "Library symbols in an older
sheet"); they are not installed here, so these tests check the tokens. The real calls go through each writer once.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import SExp, parse_string

from boardproof import lib_refresh, sheet_editing, symbol_libs, symbol_version, write_layer
from boardproof.sheet_authoring import SheetAuthoringError
from boardproof.toolsets import project as project_toolset
from tests.test_refresh_lib_symbols import _tools
from tests.test_refresh_lib_symbols_drawing import _variant
from tests.test_schematic_import import _kicad_cli_available

real = pytest.mark.skipif(not _kicad_cli_available(), reason="kicad-cli not installed")
KICAD8, KICAD9 = 20231120, 20250114
NEW_WORDS = {"in_pos_files", "duplicate_pin_numbers_are_jumpers", "jumper_pin_groups", "body_styles", "embedded_fonts", "embedded_files", "margins"}
STROKE = "(stroke (width 0) (type default))"
FONT = "(font (size 1 1))"


def _symbol(top: str = "", unit: str = "", second: str = "") -> SExp:
    return parse_string(f'(symbol "p:X" {top} (symbol "X_1_1" {unit}) {second})')


def _text(node: SExp) -> str:
    return " ".join(write_layer.serialise(node, compact=True).split())


@pytest.mark.parametrize(("version", "since", "given", "want"), [
    (KICAD9, symbol_version.POS_FILES, ("(in_pos_files no) (in_bom yes)",), ("(in_bom yes)",)),
    (KICAD9, symbol_version.JUMPERS, ("(duplicate_pin_numbers_are_jumpers no) (jumper_pin_groups)",), ()),
    (KICAD9, symbol_version.BODY_STYLES, ("(body_styles demorgan)", "", '(symbol "X_1_2" (pin input line))'), ("", "", '(symbol "X_1_2" (pin input line))')),
    (KICAD9, symbol_version.POWER_KIND, ("(power global)",), ("(power)",)),
    (KICAD9, symbol_version.CORNER_RADIUS, ("", "(rectangle (start 0 0) (radius 0))"), ("", "(rectangle (start 0 0))")),
    (KICAD9, symbol_version.FIELD_HIDE, (f'(property "A" "b" (hide yes) (effects {FONT}))',), (f'(property "A" "b" (effects {FONT} (hide yes)))',)),
    (KICAD9, symbol_version.FIELD_HIDE, (f'(property "A" "b" (hide no) (effects {FONT}))',), (f'(property "A" "b" (effects {FONT}))',)),
    (KICAD8, symbol_version.HIDE_YES, ("(pin_numbers (hide yes)) (pin_names (offset 0) (hide yes))", "(pin input line (hide yes)) (pin input line (hide no))"),
     ("(pin_numbers hide) (pin_names (offset 0) hide)", "(pin input line hide) (pin input line)")),
    (KICAD8, symbol_version.HIDE_YES, ("(pin_numbers (hide no))",), ()),
    (KICAD8, symbol_version.HIDE_YES, ("(pin_names (hide yes) (offset 0))",), ("(pin_names (offset 0) hide)",)),  # KiCad 8 stops at the other order
    (KICAD8, symbol_version.HIDE_YES, ("(pin_names (offset 1) (offset 0) (hide yes))",), ("(pin_names (offset 0) hide)",)),  # and at a second offset
    (KICAD9, symbol_version.FIELD_HIDE, (f'(property "A" "b" (effects {FONT} (hide yes)) (hide no))',), (f'(property "A" "b" (effects {FONT}))',)),  # the last word counts
    (KICAD9, symbol_version.FIELD_HIDE, (f'(property "A" "b" (hide no) (effects {FONT} hide))',), (f'(property "A" "b" (effects {FONT} (hide yes)))',)),
    (KICAD8, symbol_version.EMBEDDED_FONTS, ("(embedded_fonts no)",), ()),
    (KICAD8, symbol_version.PRIVATE_FIELD, ('(property private "K" "v") (property "L" "w")',), ('(property "L" "w")',)),
])
def test_what_an_older_version_does_not_know_is_left_out_or_said_in_its_words(version, since, given, want) -> None:
    symbol = _symbol(*given)
    before = _text(symbol)
    assert _text(symbol_version.fit(symbol, version, "p:X")) == _text(_symbol(*want))
    assert _text(symbol) == before  # the library's own node is never edited
    known = _text(symbol_version.fit(symbol, since, "p:X"))
    assert known != _text(_symbol(*want))  # from its own version on the token stays


@pytest.mark.parametrize(("given", "since"), [
    (("(duplicate_pin_numbers_are_jumpers yes)",), symbol_version.JUMPERS),
    (('(jumper_pin_groups ("1" "2"))',), symbol_version.JUMPERS),
    (("(body_styles demorgan)", "", '(symbol "X_1_2")'), symbol_version.BODY_STYLES),  # nothing is drawn in the second style, so an older KiCad infers none
    (('(body_styles "a" "b")', "", '(symbol "X_1_2")'), symbol_version.BODY_STYLES),
    (("(power local)",), symbol_version.POWER_KIND),
    (("", "(rectangle (radius 0.5))"), symbol_version.CORNER_RADIUS),
    (("", f"(circle {STROKE} (fill (type hatch)))"), symbol_version.HATCH),
    (("", "(polyline (fill (type reverse_hatch)))"), symbol_version.HATCH),
    (("", "(polyline (fill (type cross_hatch)))"), symbol_version.HATCH),
    (('(pin input line (number "[5,6]"))',), symbol_version.STACKED_PINS),  # outside a unit block
    (("", '(pin input line (number "[1,3]"))'), symbol_version.STACKED_PINS),
    (("(embedded_fonts yes)",), symbol_version.EMBEDDED_FONTS),
    (("(embedded_files (file (name a)))",), symbol_version.EMBEDDED_FILES),
    (("", '(text_box "t" (margins 1 1 1 1))'), symbol_version.MARGINS),
    (('(property private "K" "v")', '(text "${k}")'), symbol_version.PRIVATE_FIELD),
])
def test_what_cannot_be_left_out_is_refused_by_name_below_its_version_only(given, since) -> None:
    symbol = _symbol(*given)
    with pytest.raises(SheetAuthoringError) as caught:
        symbol_version.fit(symbol, since - 1, "p:X")
    assert caught.value.code == "symbol_needs_newer_sheet" and caught.value.details["needs_version"] == since
    assert "p:X" in str(caught.value) and str(since) in str(caught.value) and "sch upgrade" in str(caught.value)
    symbol_version.fit(symbol, since, "p:X")


def test_an_unknown_token_or_flag_or_version_is_never_waved_through() -> None:
    for symbol, version in ((_symbol("(brand_new 1)"), KICAD9), (_symbol("(embedded_fonts maybe)"), KICAD8), (_symbol(), None),
                            (_symbol("", "(circle (start 0 0))"), KICAD9), (_symbol("", "(polyline (fill (type dotted)))"), KICAD9), (_symbol("(pin_names (offset 0) shown)"), KICAD8),
                            (_symbol("(exclude_from_sim no)"), 20230121), (_symbol('(property private "K" "v")'), 20230121), (_symbol("(pin_names hide (offset 0))"), 20230121),
                            (_symbol("", "(rectangle private (start 0 0))"), 20211123), (_symbol("", "(rectangle (fill (type color)))"), 20211123)):
        with pytest.raises(SheetAuthoringError) as caught:
            symbol_version.fit(symbol, version, "p:X")
        assert caught.value.code == "symbol_needs_newer_sheet"
    with pytest.raises(SheetAuthoringError):
        symbol_version.fit(_symbol("(pin_names (offset 0) (offset 0))"), 20230121, "p:X")
    for form in ("(property Reference U (effects (justify)))", "(property private U (effects))"):  # KiCad 8 reads both
        plain = _symbol(form)
        assert symbol_version.fit(plain, KICAD8, "p:X") is plain
    assert symbol_version.holds(_symbol("(brand_new 1)"), KICAD8) and not symbol_version.holds(_symbol("(in_pos_files yes)"), KICAD8)
    assert not symbol_version.holds(_symbol("(in_pos_files yes) (brand_new 1)"), KICAD8)  # the known token counts, whatever stands beside it
    old = _symbol("(power) (pin_numbers hide) (in_bom yes)")
    assert symbol_version.fit(old, 20230121, "p:X") is old
    newest = _symbol("(in_pos_files yes) (brand_new 1)")
    assert symbol_version.fit(newest, symbol_version.POS_FILES, "p:X") is newest


def test_refresh_excuses_only_the_mismatch_of_parts_without_private_fields_and_only_the_same_copy() -> None:
    grew = {"lib_symbol_mismatch/warning": 1, "pin_not_connected/error": 1}
    assert lib_refresh._unexpected(grew, {"a"}, {"a", "b"}) == {"pin_not_connected/error": 1}
    assert lib_refresh._unexpected(grew, {"a", "c"}, {"a", "b"}) == grew
    assert lib_refresh._unexpected(grew, set(), set()) == grew
    assert lib_refresh._same_text(_symbol("(power)"), _symbol("(power)"))
    assert not lib_refresh._same_text(_symbol("(power)"), _symbol()) and not lib_refresh._same_text(None, _symbol())


@pytest.fixture
def sheet(tmp_path: Path) -> Path:
    sch = Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])
    root = write_layer.load(sch)
    write_layer.set_number(root.find_children("version")[0], 0, KICAD8)  # project_create writes the newest one (issue 679)
    write_layer.save(root, sch)
    return sch


def _spec(lib_id: str, ref: str, x: float = 50.8) -> dict:
    return {"lib_id": lib_id, "x": x, "y": 50.8, "ref": ref}


def _copies(sch: Path) -> dict[str, SExp]:
    return {e.get_string(0): e for table in write_layer.load(sch).find_children("lib_symbols") for e in table.find_children("symbol")}


def _newer_words(node: SExp, parent: str = "") -> set[str]:
    """The words of ``node`` that KiCad 8 does not read where they stand."""
    out = set()
    for child in (c for c in node.children if not c.is_atom):
        values = [c.value for c in child.children if c.is_atom]
        if child.name in NEW_WORDS or (child.name == "hide" and node.name != "effects") or (child.name == "power" and values) or values[:1] == ["private"]:
            out.add(child.name)
        out |= _newer_words(child)
    return out


@real
def test_add_symbols_and_add_labels_write_copies_the_sheets_version_reads(sheet: Path) -> None:
    out = _tools()["add_symbols"](str(sheet), [_spec("Jumper:Jumper_2_Open", "R1"), _spec("Jumper:Jumper_3_Open", "U1", 101.6), _spec("Relay_SolidState:AQY280EH", "U2", 203.2)])
    assert out["status"] == "ok", out
    assert set(out["private_fields_left_out"]) == {"Jumper:Jumper_3_Open", "Relay_SolidState:AQY280EH"}
    labels = _tools()["add_labels"](str(sheet), [{"kind": "power", "text": "power:GND", "x": 152.4, "y": 50.8}])
    assert labels["status"] == "ok" and "private_fields_left_out" not in labels, labels
    copies = _copies(sheet)
    assert set(copies) == {"Jumper:Jumper_2_Open", "Jumper:Jumper_3_Open", "Relay_SolidState:AQY280EH", "power:GND"}
    assert {name: _newer_words(node) for name, node in copies.items()} == dict.fromkeys(copies, set())
    pins = {pin for nodes in sheet_editing.nets_from(sheet).values() for pin in nodes}
    assert {("R1", "1"), ("R1", "2"), ("U1", "1"), ("U2", "1")} <= pins  # KiCad 10 still reads them


@real
def test_replace_symbols_writes_a_copy_the_sheets_version_reads(sheet: Path) -> None:
    assert _tools()["add_symbols"](str(sheet), [_spec("Jumper:Jumper_2_Open", "R1")])["status"] == "ok"
    out = _tools()["replace_symbols"](str(sheet), [{"reference": "R1", "lib_id": "Jumper:Jumper_3_Open"}], allow_connectivity_change=True)
    assert out["ok"] is True and list(out["private_fields_left_out"]) == ["Jumper:Jumper_3_Open"], out
    assert _newer_words(_copies(sheet)["Jumper:Jumper_3_Open"]) == set()


@real
def test_refresh_lib_symbols_repairs_a_sheet_that_got_newer_copies_before(sheet: Path) -> None:
    ids = ["power:GND", "Jumper:Jumper_3_Open", "RF_Amplifier:CC1190"]
    root = write_layer.load(sheet)
    write_layer.set_number(root.find_children("version")[0], 0, 20260306)  # a sheet of KiCad 10 takes the symbols as they are
    write_layer.save(root, sheet)
    assert _tools()["add_symbols"](str(sheet), [_spec(i, ref, x) for i, ref, x in zip(ids, ("#PWR01", "U1", "J1"), (50.8, 101.6, 203.2), strict=True)])["status"] == "ok"
    _variant(sheet, _text(_copies(sheet)[ids[2]]), "J1", "CC1190_1")
    root = write_layer.load(sheet)
    write_layer.set_number(root.find_children("version")[0], 0, KICAD8)
    write_layer.save(root, sheet)
    out = _tools()["refresh_lib_symbols"](str(sheet))
    assert out["ok"] is True, out
    assert {r["library_symbol"]: r["found_by"] for r in out["refreshed"]} == {i: ["file_version"] for i in ids[:2]}
    assert [u["library_symbol"] for u in out["undecided"]] == ids[2:] and "stacked pin number" in out["undecided"][0]["reason"]
    assert [(v["lib_name"], v["found_by"]) for v in out["lib_name_symbols_left"]] == [("CC1190_1", ["file_version"])]
    copies = _copies(sheet)
    assert _newer_words(copies[ids[0]]) == _newer_words(copies[ids[1]]) == set()
    before = sheet.read_bytes()
    same = _tools()["refresh_lib_symbols"](str(sheet), ids[:2])
    # kicad-cli's ERC lists U1 as lib_symbol_mismatch for the private fields it lacks: no refresh can change that
    assert same["ok"] is True and same["refreshed"] == [] and same["unchanged"] == ids[:2], same
    assert same["not_drawn_differences"] == [{"library_symbol": ids[1], "differs": ["private fields the sheet's file version cannot hold"]}]
    assert sheet.read_bytes() == before


@real
def test_a_symbol_the_sheet_cannot_hold_is_refused_and_nothing_is_written(sheet: Path) -> None:
    assert _tools()["add_symbols"](str(sheet), [_spec("Jumper:Jumper_2_Open", "R1")])["status"] == "ok"
    before = sheet.read_bytes()
    for out in (_tools()["add_symbols"](str(sheet), [_spec("power:GND", "#PWR01"), _spec("RF_Amplifier:CC1190", "J1", 101.6)]),
                _tools()["replace_symbols"](str(sheet), [{"reference": "R1", "lib_id": "RF_Amplifier:CC1190"}])):
        assert out["ok"] is False and out["code"] == "symbol_needs_newer_sheet" and "stacked pin number" in out["reason"], out
        assert out["lib_id"] == "RF_Amplifier:CC1190" and out["needs_version"] == symbol_version.STACKED_PINS
    assert sheet.read_bytes() == before


@real
def test_a_copy_that_is_not_the_adapted_one_does_not_reach_the_sheet(sheet: Path, monkeypatch) -> None:
    before = sheet.read_bytes()
    monkeypatch.setattr(symbol_libs, "_proven_definition", lambda _lib_id, _node: __import__("kicad_tools.schematic.models.symbol", fromlist=["SymbolDef"]).SymbolDef.from_library(
        "Jumper:Jumper_2_Open", lib_paths=symbol_libs.kicad_symbol_dirs()))
    out = _tools()["add_symbols"](str(sheet), [_spec("Jumper:Jumper_2_Open", "R1")])
    assert out["ok"] is False and out["code"] == "write_not_verified" and "embedded_is_the_proven_copy" in out["reason"], out
    assert sheet.read_bytes() == before
