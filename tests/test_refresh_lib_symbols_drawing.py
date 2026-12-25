"""refresh_lib_symbols sees every change the sheet draws or connects, addresses ``lib_name`` copies, and never calls an
unread difference unchanged (GitHub issue 581), with real kicad-cli.

Project, helpers and the write layer route are those of ``tests/test_refresh_lib_symbols.py``: U1 and U2 of parts:Part (pin 1
of both on net NETA), W1 of parts:Other, D1 of parts:Dual, R1 of Device:R. ``_embed`` puts a given copy into the sheet, so
that the sheet and the library differ in exactly the edit under test.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

import pytest
from kicad_tools.schematic.models.symbol import SymbolDef
from kicad_tools.sexp import SExp, parse_string

from boardproof import kicad_cli, lib_refresh, sheet_editing, write_layer
from tests import test_refresh_lib_symbols as base
from tests.test_refresh_lib_symbols import (
    DUAL,
    OTHER,
    P1,
    P2,
    _bytes,
    _embedded,
    _kids,
    _library_node,
    _mismatches,
    _part,
    _pin,
    _project,
    _refresh,
    _root,
    _set_library,
    _symbol_node,
    _text,
    _tools,
)

# the fixtures of the base module, used here by name
template, sheet = base.template, base.sheet
_kicad_cli_calls_fail_fast, _need_kicad_cli = base._kicad_cli_calls_fail_fast, base._need_kicad_cli

FONT = "(effects (font (size 1.27 1.27)))"
BODY = "(rectangle (start -1.016 -2.54) (end 1.016 2.54) (stroke (width 0.254) (type default)) (fill (type none)))"
HEAD = "(pin_numbers hide) (pin_names (offset 0))"
SHOWN = _part(P1, P2).replace(HEAD, "(pin_names (offset 0))")  # pin numbers and pin names are drawn


def _embed(sch: Path, symbol: str, name: str = "parts:Part") -> None:
    """The sheet's copy ``name`` becomes ``symbol``, through the write layer."""
    root = _root(sch)
    table = _kids(root, "lib_symbols")[0]
    old = next(e for e in _kids(table, "symbol") if e.get_string(0) == name)
    table.children[table.children.index(old)] = lib_refresh._renamed(parse_string(symbol), name)
    write_layer.save(root, sch)


def _version(sch: Path, version: int) -> None:
    """The sheet's file version, for a token that a sheet of 20231120 cannot hold (issue 673)."""
    root = _root(sch)
    write_layer.set_number(root.find_children("version")[0], 0, version)
    write_layer.save(root, sch)


def _older(sch: Path, version: int) -> None:
    """The sheet as one of an older ``version`` (project_create writes the newest, issue 679), its Device:R as that version reads it."""
    _version(sch, version)
    assert _refresh(sch, lib_ids=["Device:R"])["ok"] is True


def _variant(sch: Path, symbol: str, ref: str = "U1", name: str = "Part_1") -> None:
    """``ref`` uses the copy ``name`` of its lib_id through ``lib_name``, as KiCad writes it."""
    root = _root(sch)
    _kids(root, "lib_symbols")[0].children.append(lib_refresh._renamed(parse_string(symbol), name))
    node = next(s for s in _kids(root, "symbol") if sheet_editing._ref(s) == ref)
    node.children.insert(node.children.index(node.find_children("lib_id")[0]), SExp.list("lib_name", write_layer.string(name)))
    write_layer.save(root, sch)




def _svg(sch: Path, out: Path) -> str:
    kicad_cli.export_svg(sch, out)
    return re.sub(r"<title>.*?</title>", "", next(out.rglob("*.svg")).read_text(encoding="utf-8"))


def _nets(sch: Path) -> dict:
    return sheet_editing.nets_from(sch)


def _same_but_name(embedded: SExp, name: str, library: SExp) -> bool:
    return _text(embedded) == _text(lib_refresh._renamed(library, name))


def _ignore_mismatch(sch: Path) -> None:
    pro = next(sch.parent.glob("*.kicad_pro"))
    data = json.loads(pro.read_text(encoding="utf-8"))
    data.setdefault("erc", {}).setdefault("rule_severities", {})["lib_symbol_mismatch"] = "ignore"
    write_layer.save_project(data, pro)


# --------------------------------------------------------------------------- point 1: what ERC does not report


@pytest.mark.parametrize("hidden", [
    "(pin_numbers hide) (pin_names (offset 0) hide)",
    "(pin_numbers (hide yes)) (pin_names (offset 0) (hide yes))",
], ids=["old form", "new form"])
def test_hidden_pin_numbers_and_names_are_a_change_and_the_sheet_follows(sheet, tmp_path, hidden):
    _embed(sheet, SHOWN)
    _set_library(_project(sheet), SHOWN.replace("(pin_names (offset 0))", hidden), OTHER, DUAL)
    assert _mismatches(sheet) == 0  # KiCad's ERC says nothing: the gap of the issue
    svg, nets = _svg(sheet, tmp_path / "before"), _nets(sheet)
    out = _refresh(sheet)
    assert out["ok"] is True and out["written"] is True, out
    assert [(r["library_symbol"], r["found_by"], r["differs"]) for r in out["refreshed"]] == [("parts:Part", ["drawing"], ["pin_names", "pin_numbers"])]
    assert out["connectivity"]["changed"] is False and _nets(sheet) == nets
    after = _svg(sheet, tmp_path / "after")
    assert after.count("<text") < svg.count("<text")  # the numbers and names of U1 and U2 are gone from the drawing
    again = _refresh(sheet)
    assert again["written"] is False and "parts:Part" in again["unchanged"], again


def test_the_two_spellings_of_the_same_visibility_are_no_change(sheet):
    _older(sheet, 20250114)
    _embed(sheet, SHOWN.replace("(pin_names (offset 0))", "(pin_numbers (hide yes)) (pin_names (offset 0) (hide yes))"))
    _set_library(_project(sheet), SHOWN.replace("(pin_names (offset 0))", "(pin_numbers hide) (pin_names (offset 0) hide)"), OTHER, DUAL)
    before = _bytes(sheet)
    out = _refresh(sheet)
    assert out["ok"] is True and out["written"] is False and "parts:Part" in out["unchanged"] and out["undecided"] == [], out
    assert _bytes(sheet) == before


EDITS = {
    "pin length": ("(length 1.27)", "(length 0.9)", "pin 1 (unit 1 style 1)"),
    "pin shape": ("passive line", "passive inverted", "pin 1 (unit 1 style 1)"),
    "pin hidden": ("(length 1.27)", "(length 1.27) hide", "pin 1 (unit 1 style 1)"),
    "pin name size": (f'(name "A" {FONT})', '(name "A" (effects (font (size 2 2))))', "pin 1 (unit 1 style 1)"),
    "pin number size": (f'(number "1" {FONT})', '(number "1" (effects (font (size 2 2))))', "pin 1 (unit 1 style 1)"),
    "graphic text": (BODY, f'{BODY}(text "HI" (at 0 0 0) {FONT})', "text (unit 0 style 1)"),
    "alternate pin function": (f'(number "1" {FONT})', f'(number "1" {FONT}) (alternate "ALT" input line)', "pin 1 (unit 1 style 1)"),
    "equal pin numbers are jumpers": ("(in_bom yes)", "(duplicate_pin_numbers_are_jumpers yes) (in_bom yes)", "duplicate_pin_numbers_are_jumpers"),
}


@pytest.mark.parametrize("edit", EDITS)
def test_a_change_erc_does_not_report_is_refreshed_and_named(sheet, edit):
    old, new, what = EDITS[edit]
    assert old in SHOWN
    if "jumpers" in edit:
        _version(sheet, 20260101)
    _embed(sheet, SHOWN)
    _set_library(_project(sheet), SHOWN.replace(old, new, 1), OTHER, DUAL)
    assert _mismatches(sheet) == 0
    out = _refresh(sheet, lib_ids=["parts:Part"])
    assert out["ok"] is True and out["written"] is True, out
    assert (out["refreshed"][0]["found_by"], out["refreshed"][0]["differs"]) == (["drawing"], [what])
    assert out["connectivity"]["changed"] is False
    assert _same_but_name(_embedded(sheet, "parts:Part"), "parts:Part", _library_node(sheet, "Part"))


@pytest.mark.parametrize(("old", "new", "what"), [
    ("(in_bom yes)", "(in_bom no)", "in_bom"),
    ("(on_board yes)", "(on_board no)", "on_board"),
    ("(in_bom yes)", "(exclude_from_sim yes) (in_bom yes)", "exclude_from_sim"),
    ("(in_bom yes)", "(in_pos_files no) (in_bom yes)", "in_pos_files"),
    ('(property "Reference" "U" (at 0 0 0)', '(property "Reference" "U" (at 5 5 0)', "field Reference (place or look)"),
])
def test_what_the_placed_symbol_carries_itself_is_listed_and_changes_neither_drawing_nor_nets(sheet, tmp_path, old, new, what):
    _embed(sheet, SHOWN)
    changed = SHOWN.replace(old, new, 1)
    assert changed != SHOWN
    _set_library(_project(sheet), changed, OTHER, DUAL)
    out = _refresh(sheet, lib_ids=["parts:Part"])
    assert out["ok"] is True and out["written"] is False and out["unchanged"] == ["parts:Part"], out
    assert out["not_drawn_differences"] == [{"library_symbol": "parts:Part", "differs": [what]}] and "not_drawn_differences" in out["note"]
    svg, nets = _svg(sheet, tmp_path / "before"), _nets(sheet)
    _embed(sheet, changed)  # the claim itself: with the library's copy the sheet draws and connects the same
    assert _svg(sheet, tmp_path / "after") == svg and _nets(sheet) == nets


def test_a_token_nobody_listed_counts_as_a_difference():
    old, new = parse_string('(symbol "S0" (in_bom yes))'), parse_string('(symbol "S0" (in_bom no) (token_of_a_later_kicad 1))')
    assert lib_refresh._differences(old, new) == (["token_of_a_later_kicad"], ["in_bom"])
    unit = parse_string('(symbol "S0" (symbol "S0_2_1"))'), parse_string('(symbol "S0")')
    assert lib_refresh._differences(*unit) == (["unit 2 style 1"], [])


def test_a_copy_kicad_cannot_compare_is_undecided_and_never_unchanged(sheet, monkeypatch):
    """kicad-cli refuses the scratch library of one symbol: that one is undecided with the reason, the others are still judged."""
    real = lib_refresh._upgraded

    def refuses_part(symbols, version):
        return "KiCad does not take it" if any('"A"' in _text(s) for s in symbols) else real(symbols, version)  # pin name A: Part, Dual

    monkeypatch.setattr(lib_refresh, "_upgraded", refuses_part)
    before = _bytes(sheet)
    out = _refresh(sheet)
    assert out["ok"] is True and out["written"] is False, out
    assert set(out["unchanged"]) == {"parts:Other", "Device:R", "parts:Dual"} - {u["library_symbol"] for u in out["undecided"]}
    assert "parts:Part" in {u["library_symbol"] for u in out["undecided"]} and "parts:Other" in out["unchanged"]
    assert all(u["reason"] == "KiCad does not take it" for u in out["undecided"]) and "undecided" in out["note"]
    assert _bytes(sheet) == before


def test_without_a_working_comparison_nothing_is_called_unchanged(sheet, monkeypatch):
    def fails(symbols, version):
        raise kicad_cli.KicadCliError("timed out")

    monkeypatch.setattr(lib_refresh, "_upgraded", fails)
    out = _refresh(sheet)
    assert out["ok"] is True and out["unchanged"] == [] and len(out["undecided"]) == 4, out


def test_a_copy_that_would_not_draw_as_the_library_file_is_refused(sheet, monkeypatch):
    """The self-check of the drawing: what lands in the tree has other pin number visibility than the library file."""
    _embed(sheet, SHOWN)
    _set_library(_project(sheet), SHOWN.replace("(length 1.27)", "(length 0.9)"), OTHER, DUAL)
    real = lib_refresh._judge

    def corrupt(*args):
        judged = real(*args)
        judged["parts:Part"].entry.children.insert(1, SExp.list("pin_numbers", write_layer.symbol("hide")))
        return judged

    monkeypatch.setattr(lib_refresh, "_judge", corrupt)
    before = _bytes(sheet)
    out = _tools()["refresh_lib_symbols"](str(sheet))
    assert out["ok"] is False and out["code"] == "write_not_verified" and out["check"] == "embedded_draws_as_library", out
    assert "pin_numbers" in out["reason"] and _bytes(sheet) == before


def test_a_loader_that_loses_a_visibility_does_not_reach_the_sheet(sheet, monkeypatch):
    """The library file read by KiCad is the reference, not the loader's node: KiCad's own form is embedded instead."""
    _embed(sheet, SHOWN)
    _set_library(_project(sheet), _part(P1, P2), OTHER, DUAL)
    real = lib_refresh._load

    def loses(path, lib_id, explicit):
        entry, why = real(path, lib_id, explicit)
        for node in _kids(entry, "pin_numbers"):
            entry.children.remove(node)
        return entry, why

    monkeypatch.setattr(lib_refresh, "_load", loses)
    out = _refresh(sheet, lib_ids=["parts:Part"])
    assert out["ok"] is True and out["refreshed"][0]["form"] == "kicad" and out["refreshed"][0]["differs"] == ["pin_numbers"], out
    monkeypatch.undo()
    assert _refresh(sheet, lib_ids=["parts:Part"])["unchanged"] == ["parts:Part"]


# --------------------------------------------------------------------------- the file version decides what a text means


def _set_versioned_library(sch: Path, version: int, *symbols: str) -> None:
    text = base._lib_text(*symbols).replace("(version 20231120)", f"(version {version})")
    write_layer.save(parse_string(text), _project(sch) / "lib" / "parts.kicad_sym")


@pytest.mark.parametrize(("project", "name"), [
    ("pic_programmer", "pic_sockets.kicad_sch"),
    ("kit-dev-coldfire-xilinx_5213", "kit-dev-coldfire-xilinx_5213.kicad_sch"),
])
def test_a_demo_whose_library_leaves_the_second_body_style_to_kicad_is_left_alone(kicad_demo, project, name):
    """Libraries of version 20241209 hold two body styles without a body_styles token; the newer sheets KiCad wrote have it."""
    sch = kicad_demo(project) / name
    before = sch.read_bytes()
    out = _refresh(sch, dry_run=True)
    assert out["ok"] is True and out["count"] == 0 and out["undecided"] == [] and len(out["unchanged"]) >= 8, out
    assert sch.read_bytes() == before


def test_a_symbol_with_two_body_styles_is_refreshed_with_the_token_the_newer_sheet_needs(sheet):
    """The library (20241209) has no body_styles token, the sheet is of the newest version: the copy gets it."""
    def two_styles(length: str) -> str:
        one = SHOWN.replace("(length 1.27)", f"(length {length})")
        body = one[one.index('(symbol "Part_1_1"'):-1]
        return one[:-1] + body.replace('"Part_1_1"', '"Part_1_2"') + ")"

    _refresh_to_newest(sheet)
    _set_versioned_library(sheet, 20241209, two_styles("1.27"), OTHER, DUAL)
    assert _refresh(sheet, lib_ids=["parts:Part"])["written"] is True
    _set_versioned_library(sheet, 20241209, two_styles("0.9"), OTHER, DUAL)
    out = _refresh(sheet, lib_ids=["parts:Part"])
    assert out["ok"] is True and out["written"] is True and out["refreshed"][0]["form"] == "library", out
    assert out["refreshed"][0]["differs"] == [f"pin {n} (unit 1 style {k})" for n in "12" for k in "12"]
    assert _text(_kids(_embedded(sheet, "parts:Part"), "body_styles")[0]) == "(body_styles demorgan)"
    assert _refresh(sheet, lib_ids=["parts:Part"])["unchanged"] == ["parts:Part"]


def test_an_old_librarys_overbar_is_not_equal_to_the_same_text_in_a_newer_sheet(sheet, tmp_path):
    """~RST~ is an overbar in a library of version 20200827 and literal text in the sheet: ERC is silent, the drawing differs."""
    barred = _part(_pin("1", "~RST~", 0, 3.81, 270), P2).replace(HEAD, "(pin_names (offset 0))")
    _embed(sheet, barred)
    _set_versioned_library(sheet, 20200827, barred, OTHER, DUAL)
    assert "~RST~" in _svg(sheet, tmp_path / "before")
    out = _refresh(sheet, lib_ids=["parts:Part"])
    assert out["ok"] is True and out["written"] is True and out["refreshed"][0]["form"] == "kicad", out
    assert out["connectivity"]["changed"] is False and "~RST~" not in _svg(sheet, tmp_path / "after")
    assert _refresh(sheet, lib_ids=["parts:Part"])["unchanged"] == ["parts:Part"]


def test_a_symbol_the_sheets_version_cannot_hold_is_undecided_and_the_others_are_refreshed(sheet):
    """A pin named "~" in a new library: the older sheet reads any spelling of it as no name."""
    _older(sheet, 20231120)
    named = _part(_pin("1", "~", 0, 3.81, 270), P2).replace(HEAD, "(pin_names (offset 0))")
    _set_versioned_library(sheet, 20251024, named, OTHER.replace("(length 1.27)", "(length 0.9)"), DUAL)
    part = _text(_embedded(sheet, "parts:Part"))
    out = _refresh(sheet)
    assert out["ok"] is True and [r["library_symbol"] for r in out["refreshed"]] == ["parts:Other"], out
    assert [u["library_symbol"] for u in out["undecided"]] == ["parts:Part"] and "cannot hold" in out["undecided"][0]["reason"]
    assert "parts:Part" not in out["unchanged"] and _text(_embedded(sheet, "parts:Part")) == part


# --------------------------------------------------------------------------- symbols that extend another

INHERITED = ["Footprint", "Datasheet", "Description", "ki_keywords", "ki_fp_filters"]  # left empty, KiCad takes the parent's text
FIELDS = [*INHERITED, "MPN"]


def _derived(name: str, parent: str, empty: str) -> str:
    fields = "".join(f'(property "{f}" "{"" if f == empty else "own " + f}" (at 0 0 0) {FONT})' for f in FIELDS)
    return f'(symbol "{name}" (extends "{parent}") (property "Reference" "U" (at 0 0 0) {FONT}) (property "Value" "{name}" (at 0 0 0) {FONT}) {fields})'


def _family(length: str = "1.27") -> list[str]:
    """Base with every field filled, one child per field that leaves it empty, and a child of a child."""
    start = SHOWN.index('(property "Footprint"')
    filled = "".join(f'(property "{f}" "base {f}" (at 0 0 0) {FONT})' for f in FIELDS)
    parent = (SHOWN[:start] + filled + SHOWN[SHOWN.index('(symbol "Part_0_1"'):]).replace("Part", "Base").replace("(length 1.27)", f"(length {length})")
    return [parent, *(_derived(f"No{f}", "Base", f) for f in FIELDS), _derived("Grandchild", "NoMPN", "Datasheet")]


def _embed_as_before_607(sch: Path, *names: str) -> None:
    """The copy add_symbols embedded before issue 607: kicad_tools' own flattening, one level and empty fields kept."""
    for name in names:
        node = SymbolDef.from_library(f"parts:{name}", lib_paths=[_project(sch) / "lib"]).to_sexp_nodes()[0]
        _embed(sch, _text(node), f"parts:{name}")


def _field(entry: SExp, name: str) -> str:
    return next(p.get_string(1) for p in _kids(entry, "property") if p.get_string(0) == name)


@pytest.mark.parametrize("version", [20231120, 20251024])
def test_a_field_a_derived_symbol_leaves_empty_is_the_parents_as_kicad_reads_it(sheet, version):
    """The oracle is ERC: 0 lib_symbol_mismatch after the refresh. add_symbols embedded the empty text until issue 607, which KiCad does not accept."""
    names = [f"No{f}" for f in FIELDS] + ["Grandchild"]
    _set_versioned_library(sheet, version, _part(P1, P2), OTHER, DUAL, *_family())
    added = _tools()["add_symbols"](str(sheet), [{"lib_id": f"parts:{n}", "x": 25.4 + 25.4 * i, "y": 127, "ref": f"X{i + 1}"} for i, n in enumerate(names)])
    assert added["status"] == "ok", added
    _embed_as_before_607(sheet, *names[:-1])
    _embed(sheet, _family()[0].replace("Base", "Grandchild"), "parts:Grandchild")  # that flattening is one level only; this copy has the parent's fields
    assert _mismatches(sheet) == len(INHERITED) + 1
    out = _refresh(sheet)
    assert out["ok"] is True and out["written"] is True and out["undecided"] == [], out
    assert {r["library_symbol"]: r["differs"] for r in out["refreshed"]} == {
        **{f"parts:No{f}": [f"field {f}"] for f in INHERITED}, "parts:Grandchild": sorted(f"field {f}" for f in FIELDS)}
    assert _mismatches(sheet) == 0
    for f in INHERITED:
        assert _field(_embedded(sheet, f"parts:No{f}"), f) == f"base {f}"
    assert _field(_embedded(sheet, "parts:NoMPN"), "MPN") == "" and _field(_embedded(sheet, "parts:Grandchild"), "Datasheet") == "own Datasheet"
    # KiCad's copy is left alone: by default, by name, and when the project ignores the mismatch
    before = _bytes(sheet)
    assert _refresh(sheet)["written"] is False and _bytes(sheet) == before
    _ignore_mismatch(sheet)
    before = _bytes(sheet)
    named = _refresh(sheet, lib_ids=[f"parts:{n}" for n in names])
    assert named["ok"] is True and named["written"] is False and len(named["unchanged"]) == len(names) and _bytes(sheet) == before, named
    # a change of the parent reaches every child
    _set_versioned_library(sheet, version, _part(P1, P2), OTHER, DUAL, *_family("0.9"))
    out = _refresh(sheet, lib_ids=[f"parts:{n}" for n in names])
    assert out["ok"] is True and out["count"] == len(names) and all(r["found_by"] == ["drawing"] for r in out["refreshed"]), out
    assert _refresh(sheet)["count"] == 0


def test_a_copy_that_still_extends_another_symbol_is_never_unchanged_and_needs_the_callers_word(sheet):
    """add_symbols embedded a symbol over two levels like this before issue 607."""
    _set_library(_project(sheet), _part(P1, P2), OTHER, DUAL, *_family())
    assert _tools()["add_symbols"](str(sheet), [{"lib_id": "parts:Grandchild", "x": 25.4, "y": 127, "ref": "X1"}])["status"] == "ok"
    _embed_as_before_607(sheet, "Grandchild")
    assert _kids(_embedded(sheet, "parts:Grandchild"), "extends")
    before = _bytes(sheet)
    out = _refresh(sheet, lib_ids=["parts:Grandchild"])
    assert out["ok"] is False and out["code"] == "erc_changed" and _bytes(sheet) == before, out
    out = _refresh(sheet, lib_ids=["parts:Grandchild"], allow_connectivity_change=True)
    assert out["ok"] is True and [r["library_symbol"] for r in out["refreshed"]] == ["parts:Grandchild"] and _mismatches(sheet) == 0, out


def test_a_derived_symbol_whose_flattening_is_not_proven_is_undecided(sheet):
    """symbol_derive refuses to flatten over two levels when the root has a flag such as in_bom changed."""
    family = [_family()[0].replace("(in_bom yes)", "(in_bom no)"), *_family()[1:]]
    _set_library(_project(sheet), _part(P1, P2), OTHER, DUAL, *_family())
    assert _tools()["add_symbols"](str(sheet), [{"lib_id": "parts:Grandchild", "x": 25.4, "y": 127, "ref": "X1"}])["status"] == "ok"
    _set_library(_project(sheet), _part(P1, P2), OTHER, DUAL, *family)
    _embed(sheet, family[0].replace("Base", "Grandchild"), "parts:Grandchild")
    out = _refresh(sheet, lib_ids=["parts:Grandchild"])
    assert out["ok"] is True and out["written"] is False and out["unchanged"] == [], out
    assert [u["library_symbol"] for u in out["undecided"]] == ["parts:Grandchild"] and "more than one level" in out["undecided"][0]["reason"]


# --------------------------------------------------------------------------- library fields that are drawn


def _keywords(text: str, graphic: str = "${SYMBOL_KEYWORDS}") -> str:
    return SHOWN.replace(BODY, f'{BODY}(text "{graphic}" (at 0 0 0) {FONT})').replace(
        '(property "Datasheet"', f'(property "ki_keywords" "{text}" (at 0 0 0) (effects (font (size 1.27 1.27)) hide)) (property "Datasheet"')


def test_a_library_field_text_counts_also_when_the_project_ignores_ercs_mismatch(sheet, tmp_path):
    _embed(sheet, _keywords("OLDKW"))
    _set_library(_project(sheet), _keywords("NEWKW"), OTHER, DUAL)
    _ignore_mismatch(sheet)
    assert _mismatches(sheet) == 0 and "OLDKW" in _svg(sheet, tmp_path / "before")
    out = _refresh(sheet, lib_ids=["parts:Part"])
    assert out["ok"] is True and out["written"] is True and out["refreshed"][0]["differs"] == ["field ki_keywords"], out
    assert out["refreshed"][0]["found_by"] == ["drawing"] and "NEWKW" in _svg(sheet, tmp_path / "after")


def test_a_lib_name_copy_that_differs_in_a_field_says_so(sheet):
    _variant(sheet, _part(P1, P2).replace('"Footprint" ""', '"Footprint" "a:b"'))
    out = _refresh(sheet)
    assert [(u["reference"], u["differs"], u["not_drawn_differs"]) for u in out["lib_name_symbols_left"]] == [("U1", ["field Footprint"], [])], out


def test_a_lib_name_copy_that_differs_only_in_a_flag_says_so(sheet):
    _variant(sheet, _part(P1, P2).replace("(in_bom yes)", "(in_bom no)"))
    out = _refresh(sheet)
    assert [(u["reference"], u["differs"], u["not_drawn_differs"]) for u in out["lib_name_symbols_left"]] == [("U1", [], ["in_bom"])], out


def test_in_a_symbol_that_draws_a_variable_every_node_counts():
    def symbol(flag: str, text: str) -> SExp:
        return parse_string(f'(symbol "S0" (in_bom {flag}) (symbol "S0_0_1" (text "{text}" (at 0 0 0))))')

    assert lib_refresh._differences(symbol("yes", "${X}"), symbol("no", "${X}")) == (["in_bom"], [])
    assert lib_refresh._differences(symbol("yes", "X"), symbol("no", "X")) == ([], ["in_bom"])


def test_a_long_list_says_that_it_is_cut():
    many = [str(i) for i in range(lib_refresh.MAX_LISTED + 3)]
    assert lib_refresh._listed(many)[-1] == "... and 3 more" and lib_refresh._listed(many[:3]) == many[:3]


# --------------------------------------------------------------------------- the rest of the drawing


def test_an_older_librarys_placeholder_name_stays_undrawn_in_a_sheet_of_the_newest_version(sheet, tmp_path):
    """A library below file version 20250318 means "no name" by ~; a sheet from that version on would draw the ~."""
    sheet_new = _refresh_to_newest(sheet)
    unnamed = _part(_pin("1", "~", 0, 3.81, 270), P2).replace(HEAD, "(pin_names (offset 0))")
    _set_library(_project(sheet), unnamed, OTHER, DUAL)
    out = _refresh(sheet_new, lib_ids=["parts:Part"], allow_connectivity_change=True)
    assert out["ok"] is True and out["written"] is True, out
    pin = next(p for sub in _kids(_embedded(sheet_new, "parts:Part"), "symbol") for p in _kids(sub, "pin") if _kids(p, "number")[0].get_string(0) == "1")
    assert _kids(pin, "name")[0].get_string(0) == ""
    assert "~" not in re.sub(r"<[^>]*>", "", _svg(sheet_new, tmp_path / "svg"))
    assert _refresh(sheet_new, lib_ids=["parts:Part"])["unchanged"] == ["parts:Part"]


def _refresh_to_newest(sch: Path) -> Path:
    done = kicad_cli.upgrade_schematic(sch)
    assert done.returncode == 0 and lib_refresh._file_version(_root(sch)) >= 20250318
    return sch


def test_a_chosen_alternate_function_the_library_dropped_is_listed(sheet):
    with_alternate = SHOWN.replace(f'(number "1" {FONT})', f'(number "1" {FONT}) (alternate "ALT" passive line)', 1)
    _embed(sheet, with_alternate)
    root = _root(sheet)
    u1 = next(s for s in _kids(root, "symbol") if sheet_editing._ref(s) == "U1")
    next(p for p in _kids(u1, "pin") if p.get_string(0) == "1").children.append(SExp.list("alternate", write_layer.string("ALT")))
    write_layer.save(root, sheet)
    _set_library(_project(sheet), SHOWN, OTHER, DUAL)
    out = _refresh(sheet, dry_run=True, allow_connectivity_change=True)
    lost = {s["reference"]: s["alternates_lost"] for s in out["would_refresh"][0]["symbols"]}
    assert lost == {"U1": [{"pin": "1", "alternate": "ALT"}], "U2": []}, out


def test_a_power_pin_that_becomes_hidden_joins_a_net_by_its_name_and_is_refused(sheet, monkeypatch):
    """ERC's lib_symbol_mismatch is silent for a hidden pin, yet hiding a power input connects it to the net of its name: the
    netlist comparison (alone, the ERC census held equal) refuses the refresh."""
    monkeypatch.setattr(lib_refresh, "_erc", lambda *a: (Counter(), [], set()))
    shown = SHOWN.replace("(pin passive line (at 0 -3.81 90) (length 1.27)", "(pin power_in line (at 0 -3.81 90) (length 1.27)")
    assert shown != SHOWN
    _embed(sheet, shown)
    _set_library(_project(sheet), shown.replace("(pin power_in line (at 0 -3.81 90) (length 1.27)", "(pin power_in line (at 0 -3.81 90) (length 1.27) hide"), OTHER, DUAL)
    before = _bytes(sheet)
    out = _refresh(sheet, lib_ids=["parts:Part"])
    assert out["ok"] is False and out["code"] == "connectivity_changed" and _bytes(sheet) == before, out


# --------------------------------------------------------------------------- point 2: lib_name copies


BIG = BODY.replace("2.54", "2.6")


def test_a_lib_id_only_used_through_lib_name_is_refreshed_in_place(sheet):
    """The case of the issue: the sheet embeds Part_1 for parts:Part, beside other symbols named in the same call."""
    _variant(sheet, SHOWN)
    _tools()["replace_symbols"](str(sheet), [{"reference": "U2", "lib_id": "parts:Other"}], allow_connectivity_change=True)
    assert "parts:Part" not in {e.get_string(0) for e in _kids(_kids(_root(sheet), "lib_symbols")[0], "symbol")}
    placed, nets = _text(_symbol_node(sheet, "U1")), _nets(sheet)
    out = _refresh(sheet, lib_ids=["parts:Part", "parts:Other"])
    assert out["ok"] is True and out["written"] is True, out
    assert [(r["library_symbol"], r["embedded_as"], r["differs"], [s["reference"] for s in r["symbols"]]) for r in out["refreshed"]] == [
        ("parts:Part", "Part_1", ["pin_numbers"], ["U1"])]
    assert out["unchanged"] == ["parts:Other"] and out["lib_name_symbols_left"] == []
    assert _text(_symbol_node(sheet, "U1")) == placed and _nets(sheet) == nets
    assert _same_but_name(_embedded(sheet, "Part_1"), "Part_1", _library_node(sheet, "Part"))
    assert _mismatches(sheet) == 0
    assert _refresh(sheet, lib_ids=["parts:Part"])["unchanged"] == ["Part_1"]


def test_a_named_lib_id_refreshes_its_plain_copy_and_its_lib_name_copies(sheet):
    _variant(sheet, _part(P1, P2).replace(BODY, BIG))
    _set_library(_project(sheet), _part(P1, _pin("2", "B", 0, -5.08, 90)), OTHER, DUAL)
    out = _refresh(sheet, lib_ids=["parts:Part"])
    assert out["ok"] is True, out
    assert {(r["embedded_as"], tuple(s["reference"] for s in r["symbols"])) for r in out["refreshed"]} == {("parts:Part", ("U2",)), ("Part_1", ("U1",))}
    for name in ("parts:Part", "Part_1"):
        assert _same_but_name(_embedded(sheet, name), name, _library_node(sheet, "Part"))
    assert _mismatches(sheet) == 0


def test_without_lib_ids_a_lib_name_copy_is_left_alone_and_listed_with_what_differs(sheet):
    _variant(sheet, _part(P1, P2).replace(BODY, BIG))
    before = _bytes(sheet)
    out = _refresh(sheet)
    assert out["ok"] is True and out["written"] is False and "Part_1" not in out["unchanged"], out
    assert [(u["reference"], u["lib_name"], u["differs"]) for u in out["lib_name_symbols_left"]] == [("U1", "Part_1", ["rectangle (unit 0 style 1)"])]
    assert "lib_name_symbols_left" in out["note"] and _bytes(sheet) == before


def test_a_lib_name_copy_whose_wired_pin_moves_is_refused_and_allowed_only_on_request(sheet):
    _variant(sheet, _part(P1, P2))
    _drop_entry_of_u2(sheet)
    _set_library(_project(sheet), _part(_pin("1", "A", 0, 5.08, 270), P2), OTHER, DUAL)
    before = _bytes(sheet)
    out = _refresh(sheet, lib_ids=["parts:Part"])
    assert out["ok"] is False and out["code"] == "erc_changed", out
    assert _bytes(sheet) == before
    out = _refresh(sheet, lib_ids=["parts:Part"], allow_connectivity_change=True, dry_run=True)
    assert out["ok"] is True and out["connectivity"]["changed"] is True, out


def test_the_netlist_comparison_alone_refuses_a_lib_name_copy_whose_wired_pin_moves(sheet, monkeypatch):
    monkeypatch.setattr(lib_refresh, "_erc", lambda *a: (Counter(), [], set()))
    _variant(sheet, _part(P1, P2))
    _set_library(_project(sheet), _part(_pin("1", "A", 0, 5.08, 270), P2), OTHER, DUAL)
    before = _bytes(sheet)
    out = _refresh(sheet, lib_ids=["parts:Part"])
    assert out["ok"] is False and out["code"] == "connectivity_changed" and _bytes(sheet) == before, out


def _drop_entry_of_u2(sch: Path) -> None:
    assert _tools()["replace_symbols"](str(sch), [{"reference": "U2", "lib_id": "parts:Other"}])["ok"] is True


def test_a_pin_the_library_lost_refuses_a_lib_name_copy_too(sheet):
    _variant(sheet, _part(P1, P2))
    _drop_entry_of_u2(sheet)
    _set_library(_project(sheet), _part(P1), OTHER, DUAL)
    before = _bytes(sheet)
    out = _refresh(sheet, lib_ids=["parts:Part"])
    assert out["ok"] is False and out["code"] == "pins_removed", out
    assert [(p["reference"], p["pin"], p["library_symbol"]) for p in out["removed_pins"]] == [("U1", "2", "parts:Part")] and _bytes(sheet) == before


def test_a_copy_shared_by_two_lib_ids_is_undecided_and_refused_when_named(sheet):
    """W1 (parts:Other) uses U1's copy through lib_name: no single library symbol can say what it should be."""
    _variant(sheet, _part(P1, P2))
    root = _root(sheet)
    w1 = next(s for s in _kids(root, "symbol") if sheet_editing._ref(s) == "W1")
    w1.children.insert(0, SExp.list("lib_name", write_layer.string("Part_1")))
    write_layer.save(root, sheet)
    before = _bytes(sheet)
    out = _refresh(sheet)
    assert out["ok"] is True and "Part_1" not in out["unchanged"], out
    assert [u["library_symbol"] for u in out["undecided"]] == ["Part_1"] and "parts:Other" in out["undecided"][0]["reason"]
    for name in ("parts:Part", "parts:Other"):
        named = _refresh(sheet, lib_ids=[name])
        assert named["ok"] is False and named["code"] == "shared_library_symbol" and named["library_symbol"] == "Part_1", named
    assert _refresh(sheet, lib_ids=["parts:Dual"])["unchanged"] == ["parts:Dual"]
    assert _bytes(sheet) == before


@pytest.mark.parametrize("lib_ids", [None, ["parts:Part"]])
def test_a_placed_symbol_whose_copy_the_sheet_does_not_embed_is_undecided(sheet, lib_ids):
    _variant(sheet, _part(P1, P2))
    root = _root(sheet)
    table = _kids(root, "lib_symbols")[0]
    table.children.remove(next(e for e in _kids(table, "symbol") if e.get_string(0) == "Part_1"))
    write_layer.save(root, sheet)
    out = _refresh(sheet, lib_ids=lib_ids)
    assert out["ok"] is True and "parts:Part" in out["unchanged"], out
    assert [(u["reference"], u["library_symbol"]) for u in out["undecided"]] == [("U1", "parts:Part")] and "Part_1" in out["undecided"][0]["reason"]


@pytest.mark.parametrize("with_root", [False, True])
def test_a_sheet_in_a_subfolder_finds_the_projects_library_and_root(sheet, with_root):
    """Only the named sheet file is written. (With a reference both sheets share the netlist comparison refuses: issue 567.)"""
    tools = _tools()
    (sheet.parent / "sub").mkdir()
    assert tools["create_sheets"](str(sheet), [{"file": "sub/child.kicad_sch"}])["status"] == "ok"
    placed = tools["add_sheet_symbols"](str(sheet), [{"file": "sub/child.kicad_sch", "name": "Child", "x": 101.6, "y": 101.6, "width": 25.4, "height": 25.4,
                                                       "pins": [{"name": "IN", "direction": "input"}]}])
    assert placed["status"] == "ok", placed
    child = sheet.parent / "sub" / "child.kicad_sch"
    added = tools["add_symbols"](str(child), [{"lib_id": "parts:Part", "x": 50.8, "y": 50.8, "ref": "U9"}])
    assert added["status"] == "ok", added
    _set_library(_project(sheet), SHOWN, OTHER, DUAL)
    before = sheet.read_bytes()
    out = _refresh(child, **({"root_sch": str(sheet)} if with_root else {}))
    assert out["ok"] is True and out["written"] is True and out["refreshed"][0]["differs"] == ["pin_numbers"], out
    assert out["erc"]["scope"] == "project" and out["connectivity"]["changed"] is False and sheet.read_bytes() == before


# --------------------------------------------------------------------------- point 3: replace_symbols with the same lib_id


def test_replace_symbols_moves_a_lib_name_symbol_to_the_plain_library_symbol(sheet):
    _variant(sheet, _part(P1, P2).replace(BODY, BIG))
    nets = _nets(sheet)
    out = _tools()["replace_symbols"](str(sheet), [{"reference": "U1", "lib_id": "parts:Part"}])
    assert out["ok"] is True and out["written"] is True, out
    assert out["dropped_library_symbols"] == ["Part_1"] and out["replaced"][0]["library_symbol"] == "reused"
    u1 = _symbol_node(sheet, "U1")
    assert u1.find_children("lib_name") == [] and u1.find_children("lib_id")[0].get_string(0) == "parts:Part"
    assert _nets(sheet) == nets and _mismatches(sheet) == 0


def test_replace_symbols_adds_the_library_symbol_when_only_the_lib_name_copy_is_embedded(sheet):
    _variant(sheet, _part(P1, P2).replace(BODY, BIG))
    _drop_entry_of_u2(sheet)
    out = _tools()["replace_symbols"](str(sheet), [{"reference": "U1", "lib_id": "parts:Part"}])
    assert out["ok"] is True and out["replaced"][0]["library_symbol"] == "added" and out["dropped_library_symbols"] == ["Part_1"], out
    assert _mismatches(sheet) == 0


@pytest.mark.parametrize("own_name", [False, True])
def test_replace_symbols_still_refuses_a_symbol_that_uses_the_plain_copy_and_names_the_way(sheet, own_name):
    if own_name:  # a lib_name that only repeats the lib_id
        root = _root(sheet)
        u1 = next(s for s in _kids(root, "symbol") if sheet_editing._ref(s) == "U1")
        u1.children.insert(0, SExp.list("lib_name", write_layer.string("parts:Part")))
        write_layer.save(root, sheet)
    before = _bytes(sheet)
    out = _tools()["replace_symbols"](str(sheet), [{"reference": "U1", "lib_id": "parts:Part"}])
    assert out["ok"] is False and out["code"] == "same_lib_id" and "refresh_lib_symbols" in out["reason"], out
    assert _bytes(sheet) == before


# --------------------------------------------------------------------------- tool text


def test_the_tool_texts_name_what_is_compared_and_the_new_results():
    tools = _tools()
    doc = " ".join(tools["refresh_lib_symbols"].__doc__.split())
    for phrase in ("visibility of pin numbers and names", "undecided", "not_drawn_differences", "embedded_as", "differs", "lib_name", "shared_library_symbol", "alternates_lost",
                   "form: library, with body styles and empty texts written out"):
        assert phrase in doc, phrase
    assert "same_lib_id" in tools["replace_symbols"].__doc__
