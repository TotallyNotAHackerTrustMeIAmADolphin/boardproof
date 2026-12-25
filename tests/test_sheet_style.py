"""check_schematic_style (issue 505): each rule on fixture sheets, with the finding's uuid and raw position, and every way a sheet
can be unreadable. An unread sheet is incomplete, never free of findings."""

from __future__ import annotations

import inspect
import json
import re
import subprocess
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.client.client import Client

from boardproof import kicad_cli, sheet_overlaps, sheet_style, sheet_tree, write_layer
from boardproof.server import build_server
from boardproof.toolsets import schematic as schematic_toolset
from tests._style_fixture import Sheet, project


def check(sch: Path, *rules: str, **kw) -> dict:
    return sheet_style.check_schematic_style(str(sch), rules=list(rules) or None, **kw)


def of(out: dict, rule: str) -> list[dict]:
    return [f for f in out["findings"] if f["rule"] == rule]


# --------------------------------------------------------------------------- paper_size


@pytest.mark.parametrize("paper", ['(paper "A4")', '(paper "a4" portrait)', '(paper "User" 297 210)'])
def test_an_a4_page_in_any_spelling_is_no_finding(tmp_path, paper):
    out = check(Sheet(paper=paper).save(project(tmp_path)), "paper_size")
    assert out["status"] == "ok" and out["no_findings"] is True and out["findings"] == []


def test_another_page_size_is_a_finding_and_the_size_is_a_threshold(tmp_path):
    sch = Sheet(paper='(paper "A3")').save(project(tmp_path))
    out = check(sch, "paper_size")
    assert out["status"] == "ok" and out["no_findings"] is False and out["counts"] == {"paper_size": 1}
    assert out["findings"][0]["page_mm"] == [420.0, 297.0] and out["sheets"][0]["by_rule"] == {"paper_size": 1}
    assert check(sch, "paper_size", thresholds={"paper": "A3"})["no_findings"] is True


@pytest.mark.parametrize("paper", ["", '(paper "Letterish")'])
def test_an_unreadable_paper_token_is_incomplete(tmp_path, paper):
    out = check(Sheet(paper=paper).save(project(tmp_path), broken=True), "paper_size")
    assert out["status"] == "incomplete" and out["ok"] is False and out["no_findings"] is False
    assert out["not_measured"][0]["rule"] == "paper_size" and out["sheets"][0]["measured"] is False


# --------------------------------------------------------------------------- what cannot be read


def test_a_missing_sheet_is_incomplete_and_the_others_are_still_checked(tmp_path):
    sch = project(tmp_path)
    root = Sheet(paper='(paper "A3")')
    root.child("Sub", "sub.kicad_sch", 50, 50)
    root.save(sch, broken=True)
    out = check(sch, "paper_size")
    assert out["status"] == "incomplete" and out["counts"] == {"paper_size": 1}
    assert "sub.kicad_sch" in out["not_measured"][0]["reason"] and out["sheets"][0]["measured"] is False


def test_a_sheet_that_does_not_parse_is_incomplete(tmp_path):
    sch = project(tmp_path)
    root = Sheet()
    root.child("Sub", "sub.kicad_sch", 50, 50)
    root.save(sch, broken=True)
    write_layer.save_bytes(b"(kicad_sch (version 20260306", sch.parent / "sub.kicad_sch", verify=lambda tmp: None)
    out = check(sch, "paper_size")
    assert out["status"] == "incomplete" and out["no_findings"] is False and out["findings"] == []


def test_every_sheet_of_the_tree_is_checked_once_from_a_child_too(tmp_path):
    sch = project(tmp_path)
    root = Sheet()
    root.child("A", "sub.kicad_sch", 50, 50)
    root.child("B", "sub.kicad_sch", 100, 50)
    child = Sheet(2, paper='(paper "A3")').save(sch.parent / "sub.kicad_sch")
    root.save(sch)
    out = check(child, "paper_size")
    assert [(s["sheet"], s["uses"], s["findings"]) for s in out["sheets"]] == [("demo.kicad_sch", 1, 0), ("sub.kicad_sch", 2, 1)]


@pytest.mark.parametrize("item", [
    "(wire (pts (xy 10 10)) @UUID@)",
    "(wire (pts (xy 10 10) (xy 10 oops)) @UUID@)",
    '(label "A" @UUID@)',
    '(label "A" (at 10) @UUID@)',
    '(text "A" (at nan 10 0) @UUID@)',
    '(text_box "A" (at 10 10 0) @UUID@)',
    "(circle (center 10 10) @UUID@)",
    "(hologram (at 10 10) @UUID@)",
    '(symbol (at 10 10 0) @UUID@)',
    '(label "A" (at 10 10 oops) @UUID@)',
    '(symbol (lib_id "Device:Gone") (at 10 10 0) @UUID@)',
])
def test_an_item_that_cannot_be_read_makes_the_result_incomplete(tmp_path, item):
    sheet = Sheet()
    uuid = sheet.raw(item)
    out = check(sheet.save(project(tmp_path), broken=True), "paper_size")
    assert out["status"] == "incomplete" and out["not_measured"][0]["uuids"] == [uuid] and out["no_findings"] is False


def test_a_symbol_without_a_lib_id_is_named_as_such(tmp_path):
    sheet = Sheet()
    sheet.raw("(symbol (at 10 10 0) @UUID@)")
    out = check(sheet.save(project(tmp_path), broken=True), "paper_size")
    assert [g["reason"] for g in out["not_measured"]] == ["a symbol without a lib_id"]


def test_a_library_pin_without_a_position_is_incomplete(tmp_path):
    sheet = Sheet()
    uuid = sheet.symbol("Device:R", "R1", 50, 50)
    sheet.libs["Device:R"] = sheet.libs["Device:R"].replace("(at 0 3.81 270)", "", 1)
    out = check(sheet.save(project(tmp_path), broken=True), "sense_net_join")
    assert out["status"] == "incomplete" and out["not_measured"][0]["uuids"] == [uuid]


@pytest.mark.parametrize("sheets, reason", [
    ([{"filename": "demo.kicad_sch"}, {"filename": "second.kicad_sch"}], "second.kicad_sch"), ([{"name": "x"}], "cannot be read"),
])
def test_a_further_top_level_sheet_is_incomplete(tmp_path, monkeypatch, sheets, reason):
    sch = Sheet().save(project(tmp_path))
    assert check(sch, "paper_size")["no_findings"] is True
    monkeypatch.setattr(sheet_style.json, "loads", lambda text: {"schematic": {"top_level_sheets": sheets}})
    out = check(sch, "paper_size")
    assert out["status"] == "incomplete" and reason in out["not_measured"][0]["reason"]


def test_a_rule_that_raises_is_incomplete(tmp_path, monkeypatch):
    def broken(run, sheet):
        raise TypeError("boom")

    monkeypatch.setitem(sheet_style._PER_SHEET, "paper_size", broken)
    out = check(Sheet().save(project(tmp_path)), "paper_size")
    assert out["status"] == "incomplete" and "boom" in out["not_measured"][0]["reason"]


def test_a_sheet_outside_the_tree_and_a_root_that_does_not_load_are_refused(tmp_path):
    sch = Sheet().save(project(tmp_path))
    other = Sheet(2).save(sch.parent / "other.kicad_sch")
    (sch.parent / ".history").mkdir()
    Sheet(3).save(sch.parent / ".history" / "old.kicad_sch")
    assert check(sch, "paper_size")["unreferenced_sheets"] == ["other.kicad_sch"]  # an editor backup is not listed
    assert check(other, root_sch=str(sch))["code"] == "parent_not_in_tree"
    assert check(sch.parent / "none.kicad_sch")["code"] == "file_not_found"
    write_layer.save_bytes(parse_string("(kicad_pcb)").to_string().encode(), other, verify=lambda tmp: None)
    assert check(other, root_sch=str(other))["code"] == "sheet_tree_incomplete"


@pytest.mark.parametrize("kw", [
    {"rules": []}, {"rules": ["nope"]}, {"rules": ["paper_size", "paper_size"]}, {"rules": "paper_size"},
    {"thresholds": []}, {"thresholds": {"nope": 1}}, {"thresholds": {"paper": "A44"}}, {"thresholds": {"paper": 4}},
])
def test_bad_arguments_are_refused(tmp_path, kw):
    out = sheet_style.check_schematic_style(str(Sheet().save(project(tmp_path))), **kw)
    assert out["status"] == "incomplete" and out["code"] == "invalid_spec" and "findings" not in out


# --------------------------------------------------------------------------- text_size


def test_a_sheet_at_the_default_size_is_no_finding_and_a_small_text_of_each_kind_is_one(tmp_path):
    sch = project(tmp_path)
    good = Sheet()
    good.symbol("Device:R", "R1", 50, 50)
    good.label("A", 80, 50)
    good.text("fine", 80, 60)
    assert check(good.save(sch), "text_size")["no_findings"] is True
    bad = Sheet()
    want = [bad.label("A", 80, 50, size=1.0), bad.label("B", 80, 60, "global_label", size=1.0), bad.text("small", 80, 70, size=1.0),
            bad.text_box("boxed", 80, 80, 20, 10, size=1.0)]
    out = check(bad.save(sch), "text_size")
    assert sorted(f["uuid"] for f in of(out, "text_size")) == sorted(want)
    assert {f["size_mm"] for f in out["findings"]} == {1.0} and [80.0, 70.0] in [f["at"] for f in out["findings"]]
    assert check(sch, "text_size", thresholds={"min_text_mm": 1.0})["no_findings"] is True


def _symbol_with(tmp_path, old: str, new: str) -> tuple[Path, str]:
    """A sheet with one R whose composed text has ``old`` replaced by ``new`` (in the symbol or its library symbol)."""
    sheet = Sheet()
    uuid = sheet.symbol("Device:R", "R1", 50, 50)
    assert old in sheet.items[0] + sheet.libs["Device:R"]
    sheet.items[0] = sheet.items[0].replace(old, new, 1)
    sheet.libs["Device:R"] = sheet.libs["Device:R"].replace(old, new, 1)
    return sheet.save(project(tmp_path)), uuid


def test_a_small_visible_property_is_found_and_a_hidden_one_is_not(tmp_path):
    sch, uuid = _symbol_with(tmp_path, '"R1" (at 55 48.5 0) (effects (font (size 1.27 1.27)))', '"R1" (at 55 48.5 0) (effects (font (size 0.8 1.27)))')
    found = of(check(sch, "text_size"), "text_size")
    assert [(f["uuid"], f["at"], f["what"], f["size_mm"]) for f in found] == [(uuid, [55.0, 48.5], "property Reference", 0.8)]
    sch, _ = _symbol_with(tmp_path / "2", '(size 1.27 1.27)) (hide yes))', '(size 0.5 0.5)) (hide yes))')
    assert check(sch, "text_size")["no_findings"] is True


def test_small_pin_numbers_count_only_when_they_are_drawn(tmp_path):
    small = '(number "1" (effects (font (size 0.5 0.5))))'
    sch, _ = _symbol_with(tmp_path, '(number "1" (effects (font (size 1.27 1.27))))', small)
    assert check(sch, "text_size")["no_findings"] is True  # the library hides pin numbers
    sheet = Sheet()
    uuid = sheet.symbol("Device:R", "R1", 50, 50)
    sheet.libs["Device:R"] = sheet.libs["Device:R"].replace('(number "1" (effects (font (size 1.27 1.27))))', small).replace("(pin_numbers (hide yes))", "")
    found = of(check(sheet.save(sch), "text_size"), "text_size")
    assert [(f["uuid"], f["what"], f["size_mm"]) for f in found] == [(uuid, "library text", 0.5)]


def test_a_small_text_drawn_by_the_library_symbol_and_in_a_table_is_found(tmp_path):
    sheet = Sheet()
    uuid = sheet.symbol("Device:R", "R1", 50, 50)
    sheet.libs["Device:R"] = sheet.libs["Device:R"].replace('(symbol "R_0_1"', '(symbol "R_0_1" (text "x" (at 0 0 0) (effects (font (size 0.6 0.6))))')
    table = sheet.raw('(table (column_count 1) (border (external yes) (header yes) (stroke (width 0) (type default))) (separators (rows yes) (cols yes) '
                      '(stroke (width 0) (type default))) (column_widths 20) (row_heights 5) (cells (table_cell "c" (exclude_from_sim no) (at 100 50 0) '
                      '(size 20 5) (margins 1 1 1 1) (span 1 1) (fill (type none)) (effects (font (size 0.7 0.7)) (justify left top)) '
                      '(uuid "00000000-0000-4000-8000-00000000aaaa"))) @UUID@)')
    out = check(sheet.save(project(tmp_path)), "text_size")
    assert out["status"] == "ok" and sorted((f["uuid"], f["size_mm"]) for f in out["findings"]) == sorted([(uuid, 0.6), (table, 0.7)])


def test_a_font_size_that_is_no_number_is_incomplete(tmp_path):
    sheet = Sheet()
    sheet.raw('(text "a" (at 50 50 0) (effects (font (size big 1.27))) @UUID@)')
    out = check(sheet.save(project(tmp_path), broken=True), "text_size")
    assert out["status"] == "incomplete" and out["no_findings"] is False and out["not_measured"]


# --------------------------------------------------------------------------- mandatory_fields


def test_filled_fields_are_no_finding_and_each_gap_is_named(tmp_path):
    sch = project(tmp_path)
    good = Sheet()
    good.symbol("Device:R", "R1", 50, 50)
    good.symbol("power:GND", "#PWR01", 50, 60)
    assert check(good.save(sch), "mandatory_fields")["no_findings"] is True
    bad = Sheet()
    uuid = bad.symbol("Device:R", "R1", 50, 50, fields={"Footprint": "", "Datasheet": "~", "License": None, "LCSC": " ", "Source": "KiCad"})
    bad.symbol("Device:R", "R2", 80, 50, fields={"Footprint": None, "footprint": "Resistor_SMD:R_0603_1608Metric"})
    out = check(bad.save(sch), "mandatory_fields")
    assert [(f["uuid"], f["at"], f["reference"]) for f in out["findings"]] == [(uuid, [50.0, 50.0], "R1")]
    assert out["findings"][0]["fields"] == {"Footprint": "empty", "Datasheet": "placeholder", "Source": "no_version", "License": "missing", "LCSC": "blank"}
    assert check(sch, "mandatory_fields", thresholds={"mandatory_fields": ["Value"]})["no_findings"] is True


def test_dnp_is_checked_off_board_is_not_and_lcsc_needs_in_bom(tmp_path):
    sheet = Sheet()
    gap: dict = {"LCSC": ""}
    dnp = sheet.symbol("Device:R", "R1", 50, 50, fields=gap, flags="(in_bom yes) (on_board yes) (dnp yes)")
    sheet.symbol("Device:R", "R2", 70, 50, fields=gap, flags="(in_bom yes) (on_board no) (dnp no)")
    sheet.symbol("Device:R", "R3", 90, 50, fields=gap, flags="(in_bom no) (on_board yes) (dnp no)")
    other = sheet.symbol("Device:R", "R4", 110, 50, fields={"LCSC": "", "License": ""}, flags="(in_bom no) (on_board yes) (dnp no)")
    out = check(sheet.save(project(tmp_path)), "mandatory_fields")
    assert {f["uuid"]: f["fields"] for f in out["findings"]} == {dnp: {"LCSC": "empty"}, other: {"License": "empty"}}


# --------------------------------------------------------------------------- reference_block


def _two_sheets(tmp_path, root_refs: list[str], child_refs: list[str]) -> tuple[Path, dict[str, str]]:
    sch = project(tmp_path)
    root = Sheet()
    link = root.child("Sub", "sub.kicad_sch", 150, 50)
    ids = {r: root.symbol("Device:R", r, 50 + 20 * i, 50) for i, r in enumerate(root_refs)}
    child = Sheet(2, paths=[f"/{root.uuid}/{link}"])
    ids |= {r: child.symbol("Device:R", r, 50 + 20 * i, 50) for i, r in enumerate(child_refs)}
    child.save(sch.parent / "sub.kicad_sch")
    return root.save(sch), ids


def test_one_block_per_sheet_is_no_finding_and_a_stray_number_is_one(tmp_path):
    sch, _ = _two_sheets(tmp_path, ["R1", "R2"], ["R101", "R199"])
    assert check(sch, "reference_block")["no_findings"] is True
    sch, ids = _two_sheets(tmp_path / "2", ["R1", "R2"], ["R101", "R102", "R203"])
    out = check(sch, "reference_block")
    assert [(f["sheet"], f["uuid"], f["at"], f["problem"], f["block"]) for f in out["findings"]] == [("sub.kicad_sch", ids["R203"], [90.0, 50.0], "outside_block", 100)]
    assert check(sch, "reference_block", thresholds={"block_size": 1000})["findings"][0]["problem"] == "block_shared"


def test_power_symbols_have_no_part_in_the_blocks(tmp_path):
    sheet = Sheet()
    sheet.symbol("Device:R", "R101", 50, 50)
    sheet.symbol("power:GND", "#PWR01", 50, 60)
    sheet.symbol("power:GND", "#PWR?", 80, 60)
    assert check(sheet.save(project(tmp_path)), "reference_block")["no_findings"] is True


def test_two_sheets_on_one_block_and_numbers_that_are_missing(tmp_path):
    sch, ids = _two_sheets(tmp_path, ["R101", "R102"], ["R103", "R?", "RX"])
    out = check(sch, "reference_block")
    assert {(f["uuid"], f["problem"]) for f in out["findings"]} == {(ids["R103"], "block_shared"), (ids["R?"], "no_number"), (ids["RX"], "no_number")}


def test_a_sheet_used_twice_is_judged_per_use(tmp_path):
    sch = project(tmp_path)
    root = Sheet()
    links = [root.child(n, "sub.kicad_sch", x, 50) for n, x in (("A", 50), ("B", 100))]
    child = Sheet(2, paths=[f"/{root.uuid}/{u}" for u in links])
    uuid = child.symbol("Device:R", ["R101", "R201"], 50, 50)
    child.symbol("Device:R", ["R102", "R202"], 80, 50)
    child.save(sch.parent / "sub.kicad_sch")
    assert check(root.save(sch), "reference_block")["no_findings"] is True
    child.items.clear()
    uuid = child.symbol("Device:R", ["R101", "R103"], 50, 50)
    child.save(sch.parent / "sub.kicad_sch")
    out = check(sch, "reference_block")
    assert [(f["uuid"], f["problem"], f["reference"]) for f in out["findings"]] == [(uuid, "block_shared", "R103")]


def test_a_reference_kicad_may_read_differently_is_incomplete(tmp_path):
    sch = project(tmp_path)
    sheet = Sheet()
    uuid = sheet.symbol("Device:R", "R1", 50, 50, instances='(path "/11111111-1111-4111-8111-111111111111" (reference "R9") (unit 1))')
    out = check(sheet.save(sch), "reference_block")
    assert out["status"] == "incomplete" and out["not_measured"][0]["uuids"] == [uuid]


# --------------------------------------------------------------------------- overlap and outside_page


def test_overlapping_items_are_found_with_both_items(tmp_path):
    sch = project(tmp_path)
    sheet = Sheet()
    first = sheet.symbol("Device:R", "R1", 50, 50)
    second = sheet.symbol("Device:R", "R2", 51, 50)
    out = check(sheet.save(sch), "overlap")
    pair = next(f for f in out["findings"] if f["kind"] == "symbol_symbol")
    assert [i["uuid"] for i in pair["items"]] == [first, second] and pair["uuid"] == first
    apart = Sheet()
    apart.symbol("Device:R", "R1", 50, 50)
    apart.symbol("Device:R", "R2", 80, 50)
    assert check(apart.save(sch), "overlap", "outside_page")["no_findings"] is True


def test_a_text_and_a_wire_past_the_frame_are_found(tmp_path):
    sheet = Sheet()
    text = sheet.text("this text runs over the frame", 280, 50)
    wire = sheet.wire((250, 100), (290, 100))[0]
    shape = sheet.raw("(rectangle (start 5 5) (end 20 20) (stroke (width 0) (type default)) (fill (type none)) @UUID@)")
    boxed = sheet.text_box("x", 280, 150, 20, 10)
    sch = sheet.save(project(tmp_path))
    out = check(sch, "outside_page")
    assert {f["uuid"]: f["kind"] for f in out["findings"]} == {text: "text", wire: "wire", shape: "rectangle", boxed: "text_box"}
    by = {f["uuid"]: f for f in out["findings"]}
    assert by[wire]["over_frame_mm"] == {"right": 3.0} and by[wire]["over_paper_mm"] == {} and by[shape]["over_frame_mm"] == {"left": 5.0, "top": 5.0}
    assert by[boxed]["over_paper_mm"] == {"right": 3.0}
    assert {f["uuid"] for f in check(sch, "outside_page", thresholds={"frame_margin_mm": 0})["findings"]} == {text, boxed}


def test_an_unknown_frame_or_paper_and_an_image_are_incomplete(tmp_path, monkeypatch):
    sch = Sheet().save(project(tmp_path))
    with monkeypatch.context() as patch:
        patch.setattr(sheet_overlaps.json, "loads", lambda text: {"schematic": {"page_layout_descr_file": "own.kicad_wks"}})
        out = check(sch, "outside_page")
        assert out["status"] == "incomplete" and "frame" in out["not_measured"][0]["reason"]
        assert check(sch, "outside_page", thresholds={"frame_margin_mm": 10})["status"] == "ok"
    assert check(Sheet(paper="").save(sch, broken=True), "outside_page")["status"] == "incomplete"
    sheet = Sheet()
    image = sheet.raw('(image (at 50 50) (scale 1) @UUID@ (data "iVBORw0KGgo="))')
    out = check(sheet.save(sch, broken=True), "outside_page")
    assert out["status"] == "incomplete" and out["not_measured"][0]["uuids"] == [image]


def test_a_symbol_without_drawn_geometry_is_incomplete_for_overlap(tmp_path):
    sheet = Sheet()
    uuid = sheet.symbol("Device:R", "R1", 50, 50)
    sheet.libs["Device:R"] = '(symbol "Device:R" (in_bom yes) (on_board yes) (symbol "R_0_1"))'
    out = check(sheet.save(project(tmp_path)), "overlap")
    assert out["status"] == "incomplete" and out["not_measured"][0]["uuids"] == [uuid]


# --------------------------------------------------------------------------- sheet_note


def _note(tmp_path, *texts: str, box: bool = False, **limits) -> list[dict]:
    sheet = Sheet()
    for i, text in enumerate(texts):
        (sheet.text_box(text, 50, 50 + 40 * i, 120, 20) if box else sheet.text(text, 50, 50 + 40 * i))
    out = check(sheet.save(project(tmp_path)), "sheet_note", **({"thresholds": limits} if limits else {}))
    assert out["status"] == "ok"
    return out["findings"]


def test_three_short_lines_are_no_finding_and_a_fourth_or_a_long_one_is(tmp_path):
    assert _note(tmp_path, "one\ntwo\nthree", "x" * 60) == []
    found = _note(tmp_path / "2", "one\ntwo\nthree\nfour", "x" * 61)
    assert [(f["problems"], f["at"]) for f in found] == [(["too_many_lines"], [50.0, 50.0]), (["long_line"], [50.0, 90.0])]
    assert found[0]["lines"] == 4 and found[1]["longest_line"] == 61
    assert _note(tmp_path / "3", "one\ntwo\nthree\nfour", "x" * 61, max_note_lines=4, max_note_line_chars=61) == []


def test_a_text_box_counts_the_lines_kicad_wraps_it_into(tmp_path):
    long = "a long note that wraps several times in here"
    sheet = Sheet()
    uuid = sheet.text_box(long, 50, 50, 14, 30)
    sheet.text_box(long, 100, 50, 60, 30)
    sch = sheet.save(project(tmp_path))
    out = check(sch, "sheet_note")
    assert [(f["uuid"], f["problems"]) for f in out["findings"]] == [(uuid, ["too_many_lines"])] and out["findings"][0]["estimated"] is True
    run = subprocess.run([str(kicad_cli.find_kicad_cli()), "sch", "export", "svg", str(sch), "-o", str(tmp_path / "svg")], capture_output=True, timeout=120)
    assert run.returncode == 0
    drawn = re.findall(r"<desc>([^<]*)</desc>", next((tmp_path / "svg").glob("*.svg")).read_text(encoding="utf-8"))
    end, count = drawn.index(long), out["findings"][0]["lines"]  # the narrow box is drawn first, one text per line
    assert " ".join(drawn[end - count:end]) == long


def test_texts_stacked_line_by_line_are_one_note(tmp_path):
    sheet = Sheet()
    ids = [sheet.text(f"line {i} of the note", 50, 50 + 2.54 * i) for i in range(4)]
    for i in range(4):
        sheet.text(f"apart {i}", 120, 50 + 10 * i)
    out = check(sheet.save(project(tmp_path)), "sheet_note")
    assert [(f["uuid"], f["lines"], [i["uuid"] for i in f["items"]]) for f in out["findings"]] == [(ids[0], 4, ids)]


@pytest.mark.parametrize("text, hit", [
    ("see #505", True), ("ticket 12 decided this", True), ("Issue-7", True), ("fixed in ABC (ticket-12)", True),
    ("LM358 at 5 V", False), ("AEC-Q100 part", False), ("tissue 5", False), ("C#", False),
])
def test_ticket_numbers_are_flagged(tmp_path, text, hit):
    assert [f["problems"] for f in _note(tmp_path, text)] == ([["ticket_number"]] if hit else [])


@pytest.mark.parametrize("text, hit", [
    ("Vout = 0.8*(1+R1/R2) = 3.3 V", True), ("Vout = 0.8*(1+R1/R2)\n= 0.8*4.1\n= 3.3 V", True), ("I = V/R \u2248 2 A", True),
    ("Vout = 3.3 V", False), ("fc = 1/(2*pi*R*C)", False), ("V = 5 V, I = 2 A, P = 10 W", False), ("R1 = 10k\nR2 = 20k", False),
    (".param a=1 b=2", False), (".param a=1 b=x/y", False), ("Vref = Vout = Vin", False),
])
def test_a_chained_calculation_is_a_derivation(tmp_path, text, hit):
    assert [f["problems"] for f in _note(tmp_path, text)] == ([["derivation"]] if hit else [])


def test_ticket_patterns_are_a_threshold_and_a_bad_one_is_refused(tmp_path):
    assert [f["problems"] for f in _note(tmp_path, "ABC-12", ticket_patterns=[r"ABC-\d+"])] == [["ticket_number"]]
    assert check(tmp_path / "proj" / "demo.kicad_sch", thresholds={"ticket_patterns": ["("]})["code"] == "invalid_spec"


# --------------------------------------------------------------------------- ground_alignment


def _divider(sheet: Sheet, x: float, *, grounds: tuple[float, float], names: tuple[str, str] = ("power:GND", "power:GND"), first: int = 1) -> list[str]:
    """R and R side by side, joined at the top by a wire, each with its own ground symbol at the given Y."""
    ids = []
    for i in (0, 1):
        sheet.symbol("Device:R", f"R{first + i}", x + 20 * i, 50)
        sheet.wire((x + 20 * i, 53.81), (x + 20 * i, grounds[i]))
        ids.append(sheet.symbol(names[i], f"#PWR0{first + i}", x + 20 * i, grounds[i]))
    sheet.wire((x, 46.19), (x + 20, 46.19))
    return ids


def test_grounds_of_one_group_on_one_line_are_no_finding_and_another_y_is_one(tmp_path):
    sch = project(tmp_path)
    good = Sheet()
    _divider(good, 50, grounds=(60, 60))
    _divider(good, 120, grounds=(70, 70), first=3)  # another group may lie lower
    assert check(good.save(sch), "ground_alignment")["no_findings"] is True
    bad = Sheet()
    ids = _divider(bad, 50, grounds=(60, 62.54), names=("power:GND", "power:GNDA"))
    out = check(bad.save(sch), "ground_alignment")
    assert [(f["y_values"], [i["uuid"] for i in f["items"]]) for f in out["findings"]] == [([60.0, 62.54], ids)]
    assert out["findings"][0]["uuid"] in ids and out["findings"][0]["at"] in ([50.0, 60.0], [70.0, 62.54])
    assert check(sch, "ground_alignment", thresholds={"ground_y_tolerance_mm": 2.54})["no_findings"] is True


def test_the_deviating_ground_symbol_is_named_against_the_common_y(tmp_path):
    sheet = Sheet()
    for i, y in enumerate((60, 60, 65)):
        sheet.symbol("Device:R", f"R{i + 1}", 50 + 20 * i, 50)
        sheet.wire((50 + 20 * i, 53.81), (50 + 20 * i, y))
        last = sheet.symbol("power:GND", f"#PWR0{i + 1}", 50 + 20 * i, y)
    sheet.wire((50, 46.19), (70, 46.19), (90, 46.19))
    out = check(sheet.save(project(tmp_path)), "ground_alignment")
    assert [(f["uuid"], f["at"], f["common_y"]) for f in out["findings"]] == [(last, [90.0, 65.0], 60.0)]


def test_a_supply_symbol_and_a_wire_crossing_without_a_junction_do_not_join_groups(tmp_path):
    sheet = Sheet()
    for i, y in enumerate((60, 65)):
        x = 50 + 20 * i
        sheet.symbol("Device:R", f"R{i + 1}", x, 50)
        sheet.symbol("power:+5V", f"#PWR1{i}", x, 46.19)  # both on +5V, by name only
        sheet.wire((x, 53.81), (x, y))
        sheet.symbol("power:GND", f"#PWR0{i}", x, y)
    sheet.wire((40, 56), (80, 56))  # crosses both ground wires, joins nothing
    sch = sheet.save(project(tmp_path))
    assert check(sch, "ground_alignment")["no_findings"] is True
    sheet.junction(50, 56)
    sheet.junction(70, 56)
    assert check(sheet.save(sch), "ground_alignment")["counts"] == {"ground_alignment": 1}


# --------------------------------------------------------------------------- local_label_in_block


def test_a_label_pair_inside_one_group_is_found(tmp_path):
    sheet = Sheet()
    for i in (0, 1):
        sheet.symbol("Device:R", f"R{i + 1}", 50 + 60 * i, 50)
    sheet.wire((50, 46.19), (110, 46.19))
    ids = [sheet.label("FB", 50, 53.81), sheet.label("FB", 110, 53.81)]
    out = check(sheet.save(project(tmp_path)), "local_label_in_block")
    assert [(f["uuid"], f["label"], f["basis"], [i["uuid"] for i in f["items"]]) for f in out["findings"]] == [(ids[0], "FB", "same_group", ids)]


def _parts_joined_by_label(sheet: Sheet, distance: float, kind: str = "label") -> list[str]:
    """R1 alone and a wired pair R2, R3, joined to it by a label only."""
    sheet.symbol("Device:R", "R1", 50, 50)
    for i in (0, 1):
        sheet.symbol("Device:R", f"R{i + 2}", 50 + distance + 20 * i, 50)
    sheet.wire((50 + distance, 46.19), (70 + distance, 46.19))
    return [sheet.label("NET", 50, 53.81, kind), sheet.label("NET", 50 + distance, 53.81, kind)]


def test_a_lone_part_joined_by_a_label_to_a_near_neighbour_is_found(tmp_path):
    sch = project(tmp_path)
    near = Sheet()
    ids = _parts_joined_by_label(near, 20)
    out = check(near.save(sch), "local_label_in_block")
    assert [(f["basis"], [i["uuid"] for i in f["items"]]) for f in out["findings"]] == [("lone_part_nearby", ids)]
    assert check(sch, "local_label_in_block", thresholds={"label_near_mm": 10})["no_findings"] is True
    far = Sheet()
    _parts_joined_by_label(far, 60)
    assert check(far.save(sch), "local_label_in_block")["no_findings"] is True
    glob = Sheet()
    _parts_joined_by_label(glob, 20, "global_label")
    assert check(glob.save(sch), "local_label_in_block")["no_findings"] is True


def test_labels_between_two_groups_and_one_label_on_a_net_are_no_finding(tmp_path):
    sheet = Sheet()
    for g in (0, 1):
        for i in (0, 1):
            sheet.symbol("Device:R", f"R{1 + i + 2 * g}", 50 + 20 * i + 40 * g, 50)
        sheet.wire((50 + 40 * g, 46.19), (70 + 40 * g, 46.19))
    sheet.label("LINK", 70, 53.81)
    sheet.label("LINK", 90, 53.81)
    sheet.label("ALONE", 60, 46.19)
    assert check(sheet.save(project(tmp_path)), "local_label_in_block")["no_findings"] is True


def test_labels_on_bus_members_are_exempt(tmp_path):
    sheet = Sheet()
    for i in (0, 1):
        sheet.symbol("Device:R", f"R{i + 1}", 50 + 20 * i, 50)
        sheet.wire((50 + 20 * i, 53.81), (50 + 20 * i, 60))
        sheet.label("D0", 50 + 20 * i, 58)
        sheet.raw(f"(bus_entry (at {50 + 20 * i} 60) (size 2.54 2.54) (stroke (width 0) (type default)) @UUID@)")
    sheet.wire((50, 46.19), (70, 46.19))
    sheet.raw("(bus (pts (xy 52.54 62.54) (xy 72.54 62.54)) (stroke (width 0) (type default)) @UUID@)")
    sheet.label("D[0..1]", 60, 62.54)
    out = check(sheet.save(project(tmp_path)), "local_label_in_block")
    assert out["no_findings"] is True and out["measured"]["bus_labels_exempt"] == 3


# --------------------------------------------------------------------------- sense_net_join


def _shunt(sheet: Sheet, *, tie: bool, sense: str = "ISENSE_P", power: str = "power:+5V") -> list[str]:
    """R1 (the shunt) on the supply; the sense line leaves its pin 1 directly or through a net tie."""
    sheet.symbol("Device:R", "R1", 50, 50)
    sheet.symbol(power, "#PWR01", 50, 40)
    sheet.wire((50, 40), (50, 46.19))
    sheet.junction(50, 43)
    if tie:
        sheet.wire((50, 43), (57.46, 43))
        sheet.symbol("Device:NetTie_2", "NT1", 60, 43)
        sheet.wire((62.54, 43), (80, 43))
    else:
        sheet.wire((50, 43), (80, 43))
    sheet.symbol("Device:R", "R2", 80, 46.81)
    return [sheet.label(sense, 70, 43)]


def test_a_sense_line_on_the_supply_is_found_and_through_one_net_tie_is_not(tmp_path):
    sch = project(tmp_path)
    good = Sheet()
    _shunt(good, tie=True)
    out = check(good.save(sch), "sense_net_join")
    assert out["no_findings"] is True and out["measured"]["sense_nets"] == ["ISENSE_P"]
    bad = Sheet()
    ids = _shunt(bad, tie=False)
    out = check(bad.save(sch), "sense_net_join")
    assert [(f["uuid"], f["at"], f["problem"], f["sense_net"], f["power_net"]) for f in out["findings"]] == [(ids[0], [70.0, 43.0], "no_net_tie", "ISENSE_P", "+5V")]
    assert check(sch, "sense_net_join", thresholds={"sense_patterns": ["^KELVIN"]})["measured"]["sense_nets"] == []


def test_a_power_label_counts_and_a_power_flag_does_not(tmp_path):
    sch = project(tmp_path)
    sheet = Sheet()
    _shunt(sheet, tie=False, power="power:PWR_FLAG")
    assert check(sheet.save(sch), "sense_net_join")["no_findings"] is True
    sheet.label("VBAT", 50, 41)
    out = check(sheet.save(sch), "sense_net_join")
    assert [f["power_net"] for f in out["findings"]] == ["VBAT"]


def test_a_second_net_tie_between_the_same_nets_is_found(tmp_path):
    sheet = Sheet()
    _shunt(sheet, tie=True)
    first = "NT1"
    second = sheet.symbol("Device:NetTie_2", "NT2", 60, 35)
    sheet.wire((57.46, 35), (50, 35), (50, 40))
    sheet.wire((62.54, 35), (66, 35), (66, 43))
    sheet.junction(66, 43)
    out = check(sheet.save(project(tmp_path)), "sense_net_join")
    assert [(f["problem"], f["uuid"], f["net_ties"]) for f in out["findings"]] == [("several_net_ties", second, [first, "NT2"])]


def _sense_over_a_sheet(tmp_path, *, child_label: str = "ISENSE_P") -> Path:
    """The sense label sits on the child sheet, the supply on the root; a sheet pin joins them."""
    sch = project(tmp_path)
    root = Sheet()
    root.symbol("Device:R", "R1", 50, 50)
    root.symbol("power:+5V", "#PWR01", 50, 40)
    root.wire((50, 40), (50, 46.19))
    link = root.child("Sub", "sub.kicad_sch", 100, 30, pins={"IN": (100, 40)})
    root.wire((50, 40), (100, 40))
    child = Sheet(2, paths=[f"/{root.uuid}/{link}"])
    child.symbol("Device:R", "R101", 80, 50)
    child.label("IN", 50, 46.19, "hierarchical_label")
    child.wire((50, 46.19), (80, 46.19))
    child.label(child_label, 60, 46.19)
    child.save(sch.parent / "sub.kicad_sch")
    return root.save(sch)


def test_a_join_through_a_sheet_pin_is_found_on_the_sheet_of_the_sense_label(tmp_path):
    out = check(_sense_over_a_sheet(tmp_path), "sense_net_join")
    assert [(f["sheet"], f["at"], f["sense_net"], f["power_net"]) for f in out["findings"]] == [("sub.kicad_sch", [60.0, 46.19], "ISENSE_P", "+5V")]
    assert check(_sense_over_a_sheet(tmp_path / "2", child_label="OTHER"), "sense_net_join")["no_findings"] is True


def test_a_bus_that_crosses_sheets_is_incomplete(tmp_path):
    sheet = Sheet()
    uuid = sheet.label("D[0..3]", 50, 50, "hierarchical_label")
    sch = sheet.save(project(tmp_path))
    assert check(sch, "sense_net_join")["no_findings"] is True  # no sense name in the project: nothing to judge
    _line(sheet, 80, False, "ISENSE_P")
    out = check(sheet.save(sch), "sense_net_join")
    assert out["status"] == "incomplete" and out["not_measured"][0]["uuids"] == [uuid]


def _oracle(sch: Path, tmp_path: Path) -> set[frozenset]:
    """The pins of each net of kicad-cli's netlist (two or more pins)."""
    root = write_layer.load(kicad_cli.export_netlist(sch, tmp_path / "netlist.net"))
    nets = root.find_children("nets")[0].find_children("net")
    pins = [frozenset((n.find_children("ref")[0].get_string(0), n.find_children("pin")[0].get_string(0)) for n in net.find_children("node")) for net in nets]
    return {p for p in pins if len(p) > 1}


def _ours(sch: Path) -> set[frozenset]:
    tree = sheet_tree.walk(sch)
    nets = sheet_style._Hierarchy(sheet_style._Run(tree, sch, dict(sheet_style.DEFAULTS)))
    refs = {(r["path"], r["uuid"]): r["ref"] for r in sheet_tree.placed_instances(tree)}
    by_net: dict = {}
    for (path, uuid, number), net in nets.pin_nets():
        if not refs[path, uuid].startswith("#"):
            by_net.setdefault(net, set()).add((refs[path, uuid], number))
    return {frozenset(p) for p in by_net.values() if len(p) > 1}


def test_the_nets_are_kicad_clis(tmp_path):
    sch = _sense_over_a_sheet(tmp_path)
    assert _ours(sch) == _oracle(sch, tmp_path) and _ours(sch)


def test_a_wire_end_on_the_middle_of_a_wire_joins_nothing_and_a_label_on_a_crossing_joins_both(tmp_path):
    sheet = Sheet()
    for i, x in enumerate((50, 70, 90)):
        sheet.symbol("Device:R", f"R{i + 1}", x, 50)
    sheet.wire((50, 53.81), (50, 60), (100, 60))
    sheet.wire((70, 53.81), (70, 60))  # ends on the wire at Y 60
    sheet.wire((90, 53.81), (90, 65))  # crosses it, with a label on the crossing
    sheet.label("X", 90, 60)
    sch = sheet.save(project(tmp_path))
    assert _ours(sch) == _oracle(sch, tmp_path) == {frozenset({("R1", "2"), ("R3", "2")})}


def test_a_local_supply_symbol_names_its_own_sheet_only(tmp_path):
    sch = project(tmp_path)
    root = Sheet()
    link = root.child("Sub", "sub.kicad_sch", 150, 50)
    child = Sheet(2, paths=[f"/{root.uuid}/{link}"])
    for sheet, first in ((root, 1), (child, 101)):
        for i in (0, 1):
            sheet.symbol("Device:R", f"R{first + i}", 50 + 20 * i, 50)
            sheet.symbol("power:LOCAL", f"#PWR{first + i}", 50 + 20 * i, 46.19, value="VLOC")
    child.save(sch.parent / "sub.kicad_sch")
    root.save(sch)
    assert _ours(sch) == _oracle(sch, tmp_path) == {frozenset({("R1", "1"), ("R2", "1")}), frozenset({("R101", "1"), ("R102", "1")})}


@pytest.mark.parametrize("alternate", ["", '(pin "3" (uuid "00000000-0000-4000-8000-00000000bbbb") (alternate "ALT"))'])
def test_an_invisible_supply_pin_is_on_the_net_of_its_name(tmp_path, alternate):
    sheet = Sheet()
    sheet.symbol("Device:U", "U1", 50, 50, extra=alternate)
    sheet.symbol("Device:R", "R1", 90, 50)
    sheet.symbol("power:+5V", "#PWR01", 90, 46.19)
    sch = sheet.save(project(tmp_path))
    assert _ours(sch) == _oracle(sch, tmp_path) == (set() if alternate else {frozenset({("U1", "3"), ("R1", "1")})})


def test_csn_is_a_sense_name_only_beside_its_csp(tmp_path):
    sch = project(tmp_path)
    sheet = Sheet()
    _shunt(sheet, tie=False, sense="CSN")
    assert check(sheet.save(sch), "sense_net_join")["measured"]["sense_nets"] == []
    sheet.label("CSP", 120, 100, "global_label")
    out = check(sheet.save(sch), "sense_net_join")
    assert out["measured"]["sense_nets"] == ["CSN", "CSP"] and [f["sense_net"] for f in out["findings"]] == ["CSN"]


def test_a_net_tie_is_known_by_its_footprint_too(tmp_path):
    sheet = Sheet()
    _shunt(sheet, tie=True)
    sheet.symbol("Device:R", "NT2", 60, 30, fields={"Footprint": "NetTie:NetTie-2_SMD_Pad0.5mm"})
    sheet.wire((60, 26.19), (50, 26.19), (50, 40))
    sheet.wire((60, 33.81), (66, 33.81), (66, 43))
    sheet.junction(66, 43)
    out = check(sheet.save(project(tmp_path)), "sense_net_join")
    assert [(f["problem"], f["net_ties"]) for f in out["findings"]] == [("several_net_ties", ["NT1", "NT2"])]


@pytest.mark.parametrize("name", ["complex_hierarchy", "pic_programmer", "stickhub/StickHub", "openair-max/One-Air-Max"])
def test_the_nets_of_a_kicad_demo_are_kicad_clis(kicad_demo, tmp_path, name):
    folder, _, file = name.partition("/")
    sch = kicad_demo(folder) / f"{file or folder}.kicad_sch"
    assert _ours(sch) == _oracle(sch, tmp_path)


# --------------------------------------------------------------------------- the answer and the registered tool


def test_the_list_is_cut_by_default_and_whole_with_detail_and_the_counts_are_full(tmp_path):
    sheet = Sheet()
    for i in range(60):
        sheet.text("x", 20 + 4 * (i % 30), 50 + 20 * (i // 30), size=1.0)
    sch = sheet.save(project(tmp_path))
    short, full = check(sch, "text_size"), check(sch, "text_size", detail=True)
    assert len(short["findings"]) == 50 and short["findings_truncated"] is True and short["findings_count"] == 60 and short["counts"] == {"text_size": 60}
    assert "detail" in short["detail_note"] and len(full["findings"]) == 60 and full["findings_truncated"] is False


@pytest.mark.anyio
async def test_the_tool_answers_through_the_mcp_client_and_writes_nothing(tmp_path):
    sheet = Sheet()
    _divider(sheet, 50, grounds=(60, 62.54))
    sch = sheet.save(project(tmp_path))
    before = {p: p.read_bytes() for p in sch.parent.rglob("*") if p.is_file()}
    async with Client(build_server()) as client:
        await client.call_tool("load_toolset", {"name": "schematic"})
        answer = await client.call_tool("check_schematic_style", {"sch_path": str(sch), "rules": ["ground_alignment"], "thresholds": {"ground_y_tolerance_mm": 1}})
        out = json.loads(answer.content[0].text)
    assert out["status"] == "ok" and out["counts"] == {"ground_alignment": 1} and out["findings"][0]["fix"]
    assert {p: p.read_bytes() for p in sch.parent.rglob("*") if p.is_file()} == before


def test_the_tool_text_names_every_rule_and_threshold():
    text = inspect.getsource(schematic_toolset).split("def check_schematic_style(")[1].split("from boardproof import sheet_style")[0]
    assert [n for n in (*sheet_style.RULES, *sheet_style.DEFAULTS, *sheet_style.OVERLAP_KINDS) if n not in text and n != "paper"] == []
    assert set(sheet_style.DEFAULTS) == set(sheet_style._VALID) and set(sheet_style.RULES) == {*sheet_style._PER_SHEET, *sheet_style._PROJECT}


# --------------------------------------------------------------------------- review round 1


def _line(sheet: Sheet, y: float, supply: bool, name: str = "", x: float = 40) -> None:
    """A horizontal wire of 40 mm at ``y`` from x, with a part on its right end and a supply symbol or a label on its left end."""
    n = len(sheet.items)
    sheet.wire((x, y), (x + 40, y))
    sheet.symbol("Device:R", f"R{n + 1}", x + 40, y + 3.81)
    if supply:
        sheet.symbol("power:+5V", f"#PWR0{n}", x, y)
    if name:
        sheet.label(name, x, y)


def _crossed_by_a_directive(sheet: Sheet) -> None:
    _line(sheet, 50, True)
    sheet.wire((60, 40), (60, 70))
    sheet.symbol("Device:R", "R90", 60, 73.81)
    sheet.label("ISENSE_P", 60, 40)
    sheet.raw('(netclass_flag "" (length 2.54) (shape round) (at 60 50 0) (effects (font (size 1.27 1.27)) (justify left bottom)) @UUID@ '
              '(property "Netclass" "Power" (at 61 48 0) (effects (font (size 1.27 1.27)) (justify left))))')


def _jumper_pins(sheet: Sheet) -> None:
    _line(sheet, 50, True)
    _line(sheet, 80, False, "ISENSE_P")
    sheet.symbol("Device:R", "JP1", 60, 60)
    sheet.libs["Device:JP"] = sheet.libs["Device:R"].replace("Device:R", "Device:JP").replace('"R_', '"JP_').replace(
        "(in_bom yes)", '(jumper_pin_groups ("1" "2")) (in_bom yes)', 1)
    sheet.items[-1] = sheet.items[-1].replace('(lib_id "Device:R")', '(lib_id "Device:JP")')
    sheet.wire((60, 56.19), (60, 50))
    sheet.junction(60, 50)
    sheet.wire((60, 63.81), (60, 80))
    sheet.junction(60, 80)


def _name_with_a_variable(sheet: Sheet) -> None:
    sheet.paper = '(paper "A4") (title_block (title "ISENSE_P"))'
    _line(sheet, 50, True, "${TITLE}")
    _line(sheet, 80, False, "ISENSE_P")


def _nested_markup(sheet: Sheet) -> None:
    _line(sheet, 50, True, "~{ISENSE_{P}}")


def _two_names_of_one_bus(sheet: Sheet) -> None:
    sheet.raw("(bus (pts (xy 50 100) (xy 150 100)) (stroke (width 0) (type default)) @UUID@)")
    sheet.label("A[0..1]", 60, 100)
    sheet.label("ISNS[0..1]", 140, 100)
    _line(sheet, 50, True, "A0")
    _line(sheet, 80, False, "ISNS0")


def _bus_entry_without_a_bus(sheet: Sheet) -> None:
    _line(sheet, 50, True)
    _line(sheet, 52.54, False, "ISENSE_P", x=82.54)
    sheet.items = [i for i in sheet.items if '"R2"' not in i]
    sheet.raw("(bus_entry (at 80 50) (size 2.54 2.54) (stroke (width 0) (type default)) @UUID@)")


@pytest.mark.parametrize("build", [_crossed_by_a_directive, _nested_markup])
def test_a_directive_label_on_a_crossing_and_a_name_with_markup_are_followed(tmp_path, build):
    """Review B1: each is one net with +5V for kicad-cli."""
    sheet = Sheet()
    build(sheet)
    sch = sheet.save(project(tmp_path))
    out = check(sch, "sense_net_join")
    assert out["status"] == "ok" and [f["power_net"] for f in out["findings"]] == ["+5V"] and _ours(sch) == _oracle(sch, tmp_path)


@pytest.mark.parametrize("build, reason", [
    (_jumper_pins, "not those of kicad-cli"), (_name_with_a_variable, "text variable"), (_two_names_of_one_bus, "more than one name"),
    (_bus_entry_without_a_bus, "bus entry"),
])
def test_a_join_only_kicad_knows_is_incomplete(tmp_path, build, reason):
    """Review B1: each is one net with +5V for kicad-cli, and not followed here."""
    sheet = Sheet()
    build(sheet)
    out = check(sheet.save(project(tmp_path)), "sense_net_join")
    assert out["status"] == "incomplete" and any(reason in g["reason"] for g in out["not_measured"])


def test_a_bus_name_on_a_wire_is_incomplete(tmp_path):
    sheet = Sheet()
    _line(sheet, 50, True)
    uuid = sheet.label("D[0..1]", 60, 50)
    out = check(sheet.save(project(tmp_path)), "local_label_in_block")
    assert [g["uuids"] for g in out["not_measured"]] == [[uuid]] and "not on a bus" in out["not_measured"][0]["reason"]


def test_a_part_marked_off_board_is_not_missed_in_the_netlist(tmp_path):
    sheet = Sheet()
    _shunt(sheet, tie=True)
    sheet.symbol("Device:R", "R9", 80, 46.81 + 20, flags="(in_bom yes) (on_board no) (dnp no)")
    assert check(sheet.save(project(tmp_path)), "sense_net_join")["status"] == "ok"


@pytest.mark.parametrize("change", ["moved_pin", "further_net", "renamed_net"])
def test_any_difference_from_the_netlist_is_incomplete(tmp_path, monkeypatch, change):
    sheet = Sheet()
    _shunt(sheet, tie=True)
    sch = sheet.save(project(tmp_path))
    real = write_layer.load

    def changed(path, *args, **kw):
        root = real(path, *args, **kw)
        if Path(path).suffix == ".net":
            nets = root.find_children("nets")[0]
            if change == "moved_pin":  # the same number of nets, one pin on another one
                full, other = sorted(nets.find_children("net"), key=lambda n: -len(n.find_children("node")))[:2]
                node = full.find_children("node")[0]
                full.remove(node)
                other.append(node)
            elif change == "renamed_net":  # the same pins, but the label we saw on the net is not on KiCad's
                net = next(n for n in nets.find_children("net") if n.find_children("name")[0].get_string(0) == "/ISENSE_P")
                net.find_children("name")[0].set_value(0, "/OTHER")
            else:
                nets.append(parse_string('(net (code "99") (name "X") (node (ref "R77") (pin "1")))'))
        return root

    monkeypatch.setattr(write_layer, "load", changed)
    out = check(sch, "sense_net_join")
    assert out["status"] == "incomplete" and "not those of kicad-cli" in out["not_measured"][0]["reason"]


def test_the_sense_rule_needs_kicad_clis_netlist_to_agree(tmp_path, monkeypatch):
    sheet = Sheet()
    _shunt(sheet, tie=True)
    sch = sheet.save(project(tmp_path))
    assert check(sch, "sense_net_join")["no_findings"] is True
    with monkeypatch.context() as patch:  # a graph that misses a junction
        patch.setattr(sheet_style, "_JOINING", ())
        out = check(sch, "sense_net_join")
        assert out["status"] == "incomplete" and "kicad-cli" in out["not_measured"][0]["reason"]

    def fails(*_args, **_kw):
        raise kicad_cli.KicadCliError("no kicad-cli")

    monkeypatch.setattr(kicad_cli, "export_netlist", fails)
    out = check(sch, "sense_net_join")
    assert out["status"] == "incomplete" and "no kicad-cli" in out["not_measured"][0]["reason"]


def test_a_supply_name_that_joins_no_further_pin_is_seen_in_kicads_net_name(tmp_path, monkeypatch):
    """The supply symbol has no pin in the netlist, so a missed join to it alone shows only in the net's name."""
    sheet = Sheet()
    sheet.symbol("Device:R", "R1", 50, 50)
    sheet.wire((50, 46.19), (50, 30))
    sheet.label("ISENSE_P", 50, 35)
    sheet.symbol("power:+5V", "#PWR01", 60, 40)
    sheet.wire((40, 40), (60, 40))
    sheet.junction(50, 40)
    sch = sheet.save(project(tmp_path))
    assert check(sch, "sense_net_join")["counts"] == {"sense_net_join": 1}
    monkeypatch.setattr(sheet_style, "_JOINING", ())
    assert check(sch, "sense_net_join")["status"] == "incomplete"


def test_odd_wiring_makes_the_group_rules_incomplete_too(tmp_path):
    sheet = Sheet()
    _bus_entry_without_a_bus(sheet)
    out = check(sheet.save(project(tmp_path)), "ground_alignment", "local_label_in_block")
    assert {g["rule"] for g in out["not_measured"]} == {"ground_alignment", "local_label_in_block"}


def test_a_name_with_braces_on_a_wire_is_not_taken_for_a_bus(tmp_path):
    sheet = Sheet()
    for i in (0, 1):
        sheet.symbol("Device:R", f"R{i + 1}", 50 + 60 * i, 50)
        sheet.label(["A{slash}B", "A/B"][i], 50 + 60 * i, 53.81)
        sheet.label("~{ISENSE_{P}}", 50 + 60 * i, 46.19)
    sheet.symbol("Device:R", "R3", 80, 50)
    sheet.wire((50, 53.81), (50, 60), (80, 60), (80, 53.81))
    sheet.symbol("Device:R", "R4", 80, 42.38)
    sheet.wire((110, 46.19), (110, 38.57), (80, 38.57))
    sheet.libs["Device:R"] = sheet.libs["Device:R"]
    out = check(sheet.save(project(tmp_path)), "local_label_in_block")
    assert out["status"] == "ok" and {f["label"] for f in out["findings"]} == {"A{slash}B", "~{ISENSE_{P}}"}


def test_a_label_with_a_text_variable_is_incomplete_for_the_label_rule(tmp_path):
    sheet = Sheet()
    uuid = sheet.label("${TITLE}", 50, 50)
    out = check(sheet.save(project(tmp_path)), "local_label_in_block")
    assert out["status"] == "incomplete" and out["not_measured"][0]["uuids"] == [uuid]


def test_the_legacy_body_style_token_is_incomplete(tmp_path):
    sheet = Sheet()
    uuid = sheet.symbol("Device:R", "R1", 50, 50)
    sheet.items[0] = sheet.items[0].replace("(unit 1)", "(unit 1) (convert 2)", 1)
    out = check(sheet.save(project(tmp_path), broken=True), "text_size")
    assert out["status"] == "incomplete" and out["not_measured"][0]["uuids"] == [uuid]


def _settings(monkeypatch, sheets: list[str]) -> None:
    monkeypatch.setattr(sheet_style.json, "loads", lambda text: {"schematic": {"top_level_sheets": [{"filename": f} for f in sheets]}})


def test_a_second_top_level_sheet_given_as_root_is_incomplete_too(tmp_path, monkeypatch):
    """Review B2."""
    sch = Sheet().save(project(tmp_path))
    second = Sheet(2).save(sch.parent / "second.kicad_sch")
    below = Sheet(3).save(sch.parent / "sub" / "third.kicad_sch") if (sch.parent / "sub").mkdir() is None else None
    assert check(second, "paper_size", root_sch=str(second))["status"] == "ok"  # no project file names it
    _settings(monkeypatch, ["demo.kicad_sch", "fourth.kicad_sch"])
    assert check(second, "paper_size", root_sch=str(second))["status"] == "ok"  # nor is it one of this project's
    _settings(monkeypatch, ["demo.kicad_sch", "second.kicad_sch", "sub/third.kicad_sch"])
    for root in (sch, second, below):
        out = check(root, "paper_size", root_sch=str(root))
        assert out["status"] == "incomplete" and "top-level" in out["not_measured"][0]["reason"]


def test_repeated_references_do_not_hide_a_shared_block(tmp_path):
    """Review B3: a sheet used twice with one reference in both uses, and two sheets with the same references."""
    sch = project(tmp_path)
    root = Sheet()
    links = [root.child(n, "sub.kicad_sch", x, 50) for n, x in (("A", 50), ("B", 100))]
    child = Sheet(2, paths=[f"/{root.uuid}/{u}" for u in links])
    child.symbol("Device:R", ["R101", "R101"], 50, 50)
    child.save(sch.parent / "sub.kicad_sch")
    assert [f["problem"] for f in check(root.save(sch), "reference_block")["findings"]] == ["block_shared"]
    sch, _ = _two_sheets(tmp_path / "2", ["R1", "R2"], ["R1", "R2"])
    assert [f["problem"] for f in check(sch, "reference_block")["findings"]] == ["block_shared"]


def test_the_units_of_one_part_count_on_its_first_sheet_only(tmp_path):
    sch = project(tmp_path)
    root = Sheet()
    link = root.child("Sub", "sub.kicad_sch", 150, 50)
    root.symbol("Device:R", "U1", 50, 50)
    child = Sheet(2, paths=[f"/{root.uuid}/{link}"])
    child.symbol("Device:R", "U1", 50, 50, unit=2)
    child.symbol("Device:R", "R101", 80, 50)
    child.save(sch.parent / "sub.kicad_sch")
    assert check(root.save(sch), "reference_block")["no_findings"] is True


@pytest.mark.parametrize("instances", [
    '(path "/PATH" (reference "R1") (unit 1)) (path "/PATH" (reference "R2") (unit 1))',  # two entries for one use
    '(path "/PATH" (reference "R1") (unit 1)) (path "/not-an-id" (reference "R2") (unit 1))',  # a path KiCad's reading of is not proven
])
def test_each_doubt_about_a_reference_is_incomplete(tmp_path, instances):
    sheet = Sheet()
    uuid = sheet.symbol("Device:R", "R1", 50, 50, instances=instances.replace("PATH", sheet.uuid))
    out = check(sheet.save(project(tmp_path), broken=True), "reference_block")
    assert out["status"] == "incomplete" and out["not_measured"][0]["uuids"] == [uuid]


def test_a_doubtful_legacy_reference_table_is_incomplete(tmp_path):
    sheet = Sheet()
    sheet.symbol("Device:R", "R1", 50, 50)
    sheet.items.append('(symbol_instances (path "/not-an-id" (reference "R1") (unit 1) (value "") (footprint "")))')
    assert check(sheet.save(project(tmp_path), broken=True), "reference_block")["status"] == "incomplete"


@pytest.mark.parametrize("old, new", [
    ("(at 55 48.5 0)", "(at nan 48.5 0)"), ("(at 55 48.5 0)", "(at 55 48.5 x)"), ("(at 55 48.5 0)", ""),
    ("(start -1.016 -2.54)", "(start -1.016 oops)"), ("(length 1.27)", ""),
])
def test_an_unreadable_number_anywhere_in_a_symbol_is_incomplete(tmp_path, old, new):
    """Review B4."""
    sheet = Sheet()
    uuid = sheet.symbol("Device:R", "R1", 50, 50)
    sheet.items[0], sheet.libs["Device:R"] = sheet.items[0].replace(old, new, 1), sheet.libs["Device:R"].replace(old, new, 1)
    out = check(sheet.save(project(tmp_path), broken=True), "paper_size")
    assert out["status"] == "incomplete" and out["not_measured"][0]["uuids"] == [uuid]


@pytest.mark.parametrize("item", [
    '(table (column_count 1) (cells (table_cell "c" (at 100 50 0) (effects (font (size 1.27 1.27))))) @UUID@)',
    "(table (column_count 1) @UUID@)",
    "(rule_area (exclude_from_sim no) @UUID@)",
])
def test_a_table_or_rule_area_without_its_outline_is_incomplete(tmp_path, item):
    sheet = Sheet()
    uuid = sheet.raw(item)
    out = check(sheet.save(project(tmp_path), broken=True), "paper_size")
    assert out["not_measured"] and out["not_measured"][0]["uuids"] == [uuid]


def test_a_directive_text_and_a_visible_footprint_past_the_paper_are_found(tmp_path):
    """Review B5."""
    sheet = Sheet()
    flag = sheet.raw('(netclass_flag "" (length 2.54) (shape round) (at 280 50 0) (effects (font (size 1.27 1.27)) (justify left bottom)) @UUID@ '
                     '(property "Netclass" "A long net class name" (at 281 48 0) (effects (font (size 1.27 1.27)) (justify left))))')
    part = sheet.symbol("Device:R", "R1", 275, 100, show="Footprint")
    named = sheet.symbol("Device:R", "R2", 265, 150)
    sheet.items[-1] = sheet.items[-1].replace('"R2" (at 270 148.5 0) (effects (font (size 1.27 1.27)))',
                                              '"R2" (at 284 148.5 0) (show_name yes) (effects (font (size 1.27 1.27)))')
    out = check(sheet.save(project(tmp_path)), "outside_page")
    assert {f["uuid"] for f in out["findings"]} == {flag, part, named} and all(f["estimated"] for f in out["findings"])


def test_an_image_makes_the_overlap_rule_incomplete(tmp_path):
    """Review B6."""
    sheet = Sheet()
    image = sheet.raw('(image (at 50 50) (scale 1) @UUID@ (data "iVBORw0KGgo="))')
    out = check(sheet.save(project(tmp_path), broken=True), "overlap")
    assert out["status"] == "incomplete" and out["not_measured"][0]["uuids"] == [image]
    assert any("shapes" in line and "directive" in line for line in out["not_checked"])


def test_a_bus_on_a_sheet_pin_alone_is_incomplete(tmp_path):
    sch = project(tmp_path)
    root = Sheet()
    root.child("Sub", "sub.kicad_sch", 100, 30, pins={"D[0..3]": (100, 40)})
    _line(root, 80, False, "ISENSE_P")
    Sheet(2).save(sch.parent / "sub.kicad_sch")
    out = check(root.save(sch), "sense_net_join")
    assert out["status"] == "incomplete" and any("bus" in g["reason"] and g.get("uuids") for g in out["not_measured"])


def test_small_sheet_pins_are_found_and_texts_not_drawn_are_not(tmp_path):
    sch = project(tmp_path)
    root = Sheet()
    root.child("Sub", "sub.kicad_sch", 100, 30, pins={"IN": (100, 40)})
    root.items[-1] = root.items[-1].replace('(pin "IN" input (at 100 40 180) (effects (font (size 1.27 1.27)))', '(pin "IN" input (at 100 40 180) (effects (font (size 1 1)))')
    Sheet(2).save(sch.parent / "sub.kicad_sch")
    assert [(f["what"], f["at"]) for f in check(root.save(sch), "text_size")["findings"]] == [("sheet pin", [100.0, 40.0])]
    sheet = Sheet()
    sheet.symbol("Device:R", "R1", 50, 50)
    small = '(number "9" (effects (font (size 0.5 0.5))))'
    pin = f'(pin passive line (at 0 0 0) (length 1.27) HIDE (name "~" (effects (font (size 1.27 1.27)))) {small})'
    lib = sheet.libs["Device:R"].replace("(pin_numbers (hide yes))", "")
    other = f'(symbol "R_2_1" {pin.replace("HIDE", "")}) (symbol "R_1_2" {pin.replace("HIDE", "")})'
    sheet.libs["Device:R"] = lib.replace('(symbol "R_1_1"', f'{other} (symbol "R_1_1" {pin.replace("HIDE", "(hide yes)")}')
    assert check(sheet.save(sch, broken=True), "text_size")["no_findings"] is True  # hidden, another unit, another body style


def test_a_slanted_wire_joins_under_a_label(tmp_path):
    sheet = Sheet()
    sheet.symbol("Device:R", "R1", 50, 50)
    sheet.wire((50, 53.81), (70, 73.81))
    sheet.symbol("Device:R", "R2", 80, 63.81 - 3.81)
    sheet.wire((80, 63.81 - 3.81 + 3.81), (60, 63.81))
    sheet.label("X", 60, 63.81)
    sch = sheet.save(project(tmp_path))
    assert _ours(sch) == _oracle(sch, tmp_path) == {frozenset({("R1", "2"), ("R2", "2")})}


def test_a_turned_text_box_wraps_along_its_height(tmp_path):
    sheet = Sheet()
    uuid = sheet.raw('(text_box "a long note that wraps several times in here" (exclude_from_sim no) (at 50 50 90) (size 60 14) (margins 1 1 1 1) '
                     '(stroke (width 0) (type default)) (fill (type none)) (effects (font (size 1.27 1.27)) (justify left top)) @UUID@)')
    out = check(sheet.save(project(tmp_path)), "sheet_note")
    assert [(f["uuid"], f["problems"]) for f in out["findings"]] == [(uuid, ["too_many_lines"])]


def test_net_ties_on_an_already_joined_net_are_not_a_second_finding(tmp_path):
    sheet = Sheet()
    _shunt(sheet, tie=False)
    for i, x in enumerate((60, 66)):
        sheet.symbol("Device:NetTie_2", f"NT{i + 1}", x, 60)
        sheet.wire((x - 2.54, 60), (x - 2.54, 43))
        sheet.junction(x - 2.54, 43)
    assert [f["problem"] for f in check(sheet.save(project(tmp_path)), "sense_net_join")["findings"]] == ["no_net_tie"]


@pytest.mark.parametrize("text, hit", [("V = 0,8*(1+R1/R2) = 3,3", True), ("V = 5, I = a*b, P = 10", False)])
def test_a_decimal_comma_does_not_end_a_calculation(tmp_path, text, hit):
    assert bool(_note(tmp_path, text)) is hit


@pytest.mark.parametrize("name", ["Earth", "Earth_Protective", "Chassis"])
def test_earth_symbols_are_ground_symbols(name):
    assert sheet_style._matches(name, sheet_style.DEFAULTS["ground_patterns"])


def test_a_reference_with_a_letter_after_its_number_is_named_truly(tmp_path):
    sheet = Sheet()
    sheet.symbol("Device:R", "R101A", 50, 50)
    assert "does not end in a number" in check(sheet.save(project(tmp_path)), "reference_block")["findings"][0]["message"]


# --------------------------------------------------------------------------- delta review 1


def _jumper(sheet: Sheet, tokens: str, second: str = "2", flags: str = "(in_bom yes) (on_board yes) (dnp no)") -> None:
    """A two-pin part JP1 between the line at Y 50 and the line at Y 80; ``second`` is the number of its lower pin."""
    sheet.symbol("Device:R", "JP1", 60, 60, flags=flags)
    lib = sheet.libs["Device:R"].replace("Device:R", "Device:JP").replace('"R_', '"JP_').replace('(number "2"', f'(number "{second}"')
    sheet.libs["Device:JP"] = lib.replace("(in_bom yes)", f"{tokens} (in_bom yes)", 1)
    sheet.items[-1] = sheet.items[-1].replace('(lib_id "Device:R")', '(lib_id "Device:JP")')
    sheet.wire((60, 56.19), (60, 50))
    sheet.wire((60, 63.81), (60, 80))
    sheet.junction(60, 80)


@pytest.mark.parametrize("tokens, second, flags", [
    ("(duplicate_pin_numbers_are_jumpers yes)", "1", "(in_bom yes) (on_board yes) (dnp no)"),
    ('(jumper_pin_groups ("1" "2"))', "2", "(in_bom yes) (on_board no) (dnp no)"),
    ("", "1", "(in_bom yes) (on_board yes) (dnp no)"),
])
def test_a_named_net_the_netlist_cannot_prove_is_incomplete(tmp_path, tokens, second, flags):
    """D1 and D5: VBAT has no pin of its own in the comparison, so its join to the sense line would be missed in silence."""
    sheet = Sheet()
    sheet.wire((40, 50), (60, 50))
    sheet.label("VBAT", 40, 50)
    _line(sheet, 80, False, "ISENSE_P")
    _jumper(sheet, tokens, second, flags)
    out = check(sheet.save(project(tmp_path)), "sense_net_join")
    assert out["status"] == "incomplete" and out["no_findings"] is False


def test_a_unit_repeated_after_a_further_unit_is_another_part(tmp_path):
    """D2."""
    sch = project(tmp_path)
    root = Sheet()
    links = [root.child(n, f"{n}.kicad_sch", x, 50) for n, x in (("a", 100), ("b", 150))]
    root.symbol("Device:R", "U901", 50, 50)
    for i, n in enumerate("ab"):
        child = Sheet(2 + i, paths=[f"/{root.uuid}/{links[i]}"])
        uuid = child.symbol("Device:R", "U901", 50, 50, unit=2)
        child.symbol("Device:R", f"R{i + 1}01", 80, 50)
        child.symbol("Device:R", f"R{i + 1}02", 110, 50)
        child.save(sch.parent / f"{n}.kicad_sch")
    assert [(f["sheet"], f["uuid"], f["problem"]) for f in check(root.save(sch), "reference_block")["findings"]] == [("b.kicad_sch", uuid, "outside_block")]


def test_a_field_drawn_with_its_name_is_one_finding(tmp_path):
    """D3."""
    sheet = Sheet()
    uuid = sheet.symbol("Device:R", "R2", 265, 150)
    sheet.items[-1] = sheet.items[-1].replace('"R2" (at 270 148.5 0) (effects (font (size 1.27 1.27)))',
                                              '"R2" (at 296 148.5 0) (show_name yes) (effects (font (size 1.27 1.27)))')
    out = check(sheet.save(project(tmp_path)), "outside_page")
    assert [(f["uuid"], f["kind"]) for f in out["findings"]] == [(uuid, "property")] and "Reference: R2" in out["findings"][0]["message"]


def test_not_checked_names_what_overlap_leaves_out():
    """D4."""
    line = next(n for n in sheet_style.NOT_CHECKED if n.startswith("overlap"))
    assert [k for k in ("power symbol", "wires over symbols", "junctions", "no-connect", "bus entries", "buses", "shapes", "text boxes", "tables",
                        "directive labels", "sheet pins", "Footprint") if k not in line] == []


def test_a_finding_about_a_property_text_has_the_uuid_of_its_symbol(tmp_path):
    """D6."""
    sheet = Sheet()
    crossed = sheet.symbol("Device:R", "R1", 50, 50)
    sheet.wire((50, 48.5), (62, 48.5))
    outside = sheet.symbol("Device:R", "R2", 282, 100)
    out = check(sheet.save(project(tmp_path)), "overlap", "outside_page")
    assert {f["uuid"] for f in of(out, "overlap") if f["kind"] == "text_wire"} == {crossed}
    assert {f["uuid"] for f in of(out, "outside_page")} == {outside} and all(f["uuid"] for f in out["findings"])


def test_stacked_pin_numbers_are_expanded_as_in_the_netlist(tmp_path):
    """G1."""
    sheet = Sheet()
    _shunt(sheet, tie=True)
    sheet.libs["Device:R"] = sheet.libs["Device:R"].replace('(number "2"', '(number "[2-4,7]"')
    out = check(sheet.save(project(tmp_path)), "sense_net_join")
    assert out["status"] == "ok", out["not_measured"]


@pytest.mark.parametrize("number, pins", [("1", ["1"]), ("[1-3]", ["1", "2", "3"]), ("[A9-A10,B1]", ["A9", "A10", "B1"]), ("[x-y]", ["[x-y]"]), ("[3-1]", ["[3-1]"]), ("[A1-B3]", ["[A1-B3]"])])
def test_pin_number_expansion(number, pins):
    assert sheet_style._pin_numbers(number) == pins


def test_a_child_sheet_given_as_the_root_is_incomplete(tmp_path):
    """G3."""
    sch = _sense_over_a_sheet(tmp_path)
    child = sch.parent / "sub.kicad_sch"
    out = check(child, "paper_size", root_sch=str(child))
    assert out["status"] == "incomplete" and "demo.kicad_sch" in out["not_measured"][0]["reason"]


def test_the_footprint_text_of_a_turned_part_is_measured_as_drawn(tmp_path):
    """G4: turned by 90 degrees the text runs up the page, so it is not over the right frame."""
    sheet = Sheet()
    sheet.symbol("Device:R", "R1", 280, 100, angle=90, show="Footprint")
    assert check(sheet.save(project(tmp_path)), "outside_page")["no_findings"] is True


def test_a_net_named_by_a_sheet_pin_alone_is_proven(tmp_path):
    """G4: the child holds no label of that name, so KiCad names the net after the sheet pin."""
    sch = project(tmp_path)
    root = Sheet()
    root.child("Sub", "sub.kicad_sch", 100, 30, pins={"IN": (100, 40)})
    root.symbol("Device:R", "R1", 60, 43.81)
    root.wire((60, 40), (100, 40))
    _line(root, 80, False, "ISENSE_P")
    Sheet(2).save(sch.parent / "sub.kicad_sch")
    assert check(root.save(sch), "sense_net_join")["status"] == "ok"


def test_a_sheet_pin_on_a_named_bus_is_incomplete(tmp_path):
    """G4: the pin's own name is no bus name, but it sits on a bus."""
    sch = project(tmp_path)
    root = Sheet()
    root.child("Sub", "sub.kicad_sch", 100, 30, pins={"MEM": (100, 40)})
    root.raw("(bus (pts (xy 60 40) (xy 100 40)) (stroke (width 0) (type default)) @UUID@)")
    _line(root, 80, False, "ISENSE_P")
    Sheet(2).save(sch.parent / "sub.kicad_sch")
    out = check(root.save(sch), "sense_net_join")
    assert any("bus that crosses sheets" in g["reason"] for g in out["not_measured"])


def test_a_sense_name_on_a_sheet_pin_alone_is_judged(tmp_path):
    sch = project(tmp_path)
    root = Sheet()
    root.child("Sub", "sub.kicad_sch", 100, 30, pins={"ISENSE_P": (100, 50)})
    _line(root, 50, True)
    root.wire((80, 50), (100, 50))
    Sheet(2).save(sch.parent / "sub.kicad_sch")
    out = check(root.save(sch), "sense_net_join")
    assert [(f["at"], f["sense_net"], f["power_net"]) for f in out["findings"]] == [([100.0, 50.0], "ISENSE_P", "+5V")] and out["findings"][0]["uuid"]


def test_a_text_variable_alone_can_hide_a_sense_name(tmp_path):
    sheet = Sheet(paper='(paper "A4") (title_block (title "ISENSE_P"))')
    _line(sheet, 50, True, "${TITLE}")
    out = check(sheet.save(project(tmp_path)), "sense_net_join")
    assert out["measured"]["sense_nets"] == [] and out["status"] == "incomplete" and "text variable" in out["not_measured"][0]["reason"]


def test_a_root_beside_a_project_that_does_not_read_whole_is_incomplete(tmp_path):
    """The other project may hold this sheet: nothing is proven about it."""
    sch = project(tmp_path)
    root = Sheet()
    root.child("Gone", "gone.kicad_sch", 50, 50)
    root.save(sch, broken=True)
    other = Sheet(2).save(sch.parent / "other.kicad_sch")
    out = check(other, "paper_size", root_sch=str(other))
    assert out["status"] == "incomplete" and "may be a child sheet" in out["not_measured"][0]["reason"]


# --------------------------------------------------------------------------- delta review 2


def _bus(sheet: Sheet, *names: str, y: float = 100) -> None:
    sheet.raw(f"(bus (pts (xy 50 {y}) (xy 150 {y})) (stroke (width 0) (type default)) @UUID@)")
    for i, name in enumerate(names):
        sheet.label(name, 60 + 40 * i, y)


@pytest.mark.parametrize("build", [
    lambda s: _line(s, 50, True, "{ISENSE_P}"),
    lambda s: (_bus(s, "A[0..1]", "ISNS[0..1]"), _line(s, 50, True, "A0")),
    lambda s: _line(s, 50, True, "X{${TITLE}}"),
    lambda s: (_line(s, 50, True), s.raw("(bus (pts (xy 60 30) (xy 60 70)) (stroke (width 0) (type default)) @UUID@)"), s.label("ISENSE_P", 60, 50)),
])
def test_a_sense_name_inside_a_bus_name_or_on_a_bus_is_incomplete(tmp_path, build):
    """E1: none of these names is read as the name of a wire's net."""
    sheet = Sheet()
    build(sheet)
    out = check(sheet.save(project(tmp_path)), "sense_net_join")
    assert out["status"] == "incomplete" and out["no_findings"] is False


@pytest.mark.parametrize("outside, inside, wire", [("A[0..1]", "ISNS[0..1]", "A0"), ("Q{V X}", "M{ISENSE_P X}", "Q.V")])
def test_a_sense_name_inside_a_bus_that_crosses_sheets_is_incomplete(tmp_path, outside, inside, wire):
    """E1."""
    sch = project(tmp_path)
    root = Sheet()
    root.child("Sub", "sub.kicad_sch", 150, 90, pins={inside: (150, 100)})
    _bus(root, outside)
    _line(root, 50, True, wire)
    child = Sheet(2)
    child.label(inside, 50, 50, "hierarchical_label")
    child.save(sch.parent / "sub.kicad_sch")
    assert check(root.save(sch), "sense_net_join")["status"] == "incomplete"


@pytest.mark.parametrize("text, members", [
    ("D[0..2]", ["D0", "D1", "D2"]), ("D[2..1]", ["D1", "D2"]), ("USB{DP DM}", ["DP", "USB.DP", "DM", "USB.DM"]),
    ("{A[0..1]}", ["A0", "A1"]), ("NET", ["NET"]), ("~{RST}", ["~{RST}"]), ("D[0..99999]", None), ("A{B}C", None), ("${X}", None), ("{X D[0..99999]}", None), ("D[0..1]P", ["D0P", "D1P"]),
    # only the plain form is read; KiCad reads more (commas, quotes, escaped spaces, a range in markup, groups in groups)
    ("{X,VSEN}", None), ("{X, VSEN}", None), ('{"X Y" Z}', None), ("{X\\ Y}", None), ("~{BE[0..3]}", None), ("{A{B C}}", None), ("{X  Y}", None),
    ("{X\tY}", None), ("{}", None), ("{~{X} Y}", None), ("D[0..1][0..1]", None), ("{D[0..1][0..1] X}", None), ("{\u00b5A B}", None),
    # _{ opens subscript markup, not a group with the prefix VS_ (L1); equal ends and any other suffix are plain names in KiCad (M1)
    ("VS_{[1..2]}", None), ("X_{A[0..1]}", None), ("D_{[1..2] X}", None), ("_{[1..2]}", None), ("V_S{A B}", ["A", "V_S.A", "B", "V_S.B"]),
    ("A[3..3]", None), ("{A[3..3] B}", None), ("D[0..1]A", None), ("{D[0..1]A B}", None), ("D[0..1]+", ["D0+", "D1+"]), ("D[0..1]-", ["D0-", "D1-"]),
    ("D[0..1]N", ["D0N", "D1N"]), ("D[0..1]PN", None),
    # {brace} is an opening brace once KiCad has resolved it, and markup before a group ends in a brace, not in its own _ (N1)
    ("{brace}CSN CSP}", None), ("A{brace}B C}", None), ("_~{X}{CSN CSP}", None), ("^_{X}{B C}", None), ('A{"_{"}', None),
    ("A{brace}B", ["A{brace}B"]), ("A{B", ["A{B"]), ("_{brace}", ["_{brace}"]), ("_{brace}~{B}", ["_{brace}~{B}"]), ("~{A{slash}B}", ["~{A{slash}B}"]), ("~{A_{B}}", ["~{A_{B}}"]),
])
def test_the_names_a_text_can_give(text, members):
    assert sheet_style._names_in(text) == members


def test_a_bus_alias_keeps_the_sense_rule_from_stopping_early(tmp_path):
    """The members of an alias are names no label shows."""
    sch = project(tmp_path)
    root = Sheet()
    root.child("Sub", "sub.kicad_sch", 150, 90, pins={"MEM": (150, 100)})
    _bus(root, "MEM")
    Sheet(2).save(sch.parent / "sub.kicad_sch")
    out = check(root.save(sch), "sense_net_join")
    assert out["status"] == "incomplete" and "bus that crosses sheets" in out["not_measured"][0]["reason"]


def test_a_sense_net_without_a_pin_in_the_netlist_is_named(tmp_path):
    """E3: the sense wire hangs on an off-board jumper only; the supply side has a compared pin."""
    sheet = Sheet()
    _line(sheet, 50, True)
    sheet.wire((40, 80), (60, 80))
    sheet.label("ISENSE_P", 40, 80)
    _jumper(sheet, '(jumper_pin_groups ("1" "2"))', flags="(in_bom yes) (on_board no) (dnp no)")
    out = check(sheet.save(project(tmp_path)), "sense_net_join")
    assert out["status"] == "incomplete" and any("named nets without a pin" in g["reason"] and "ISENSE_P" in g["reason"] for g in out["not_measured"])


def test_the_tool_text_states_when_a_child_counts_as_a_root():
    """E2."""
    text = " ".join(inspect.getsource(schematic_toolset).split("def check_schematic_style(")[1].split("from boardproof import sheet_style")[0].split())
    assert "a sheet with a .kicad_pro of its own name is read as a project of its own" in text


def test_ki_fields_are_named_as_not_compared():
    assert any("ki_" in line for line in sheet_style.NOT_CHECKED if line.startswith("overlap"))


@pytest.mark.parametrize("where", ["sheet", "project", "unreadable"])
def test_an_alias_inside_a_bus_group_keeps_the_sense_rule_from_stopping_early(tmp_path, monkeypatch, where):
    sch = project(tmp_path)
    root = Sheet()
    root.child("Sub", "sub.kicad_sch", 150, 90, pins={"{MEM}": (150, 100)})
    _bus(root, "{MEM}")
    Sheet(2).save(sch.parent / "sub.kicad_sch")
    assert check(root.save(sch), "sense_net_join")["no_findings"] is True  # MEM is a plain member: no sense name anywhere
    if where == "sheet":
        root.items.insert(0, '(bus_alias "MEM" (members "ISENSE_P" "X"))')
        root.save(sch, broken=True)
    else:
        aliases = {"schematic": {"bus_aliases": {"MEM": ["ISENSE_P", "X"]}}}
        monkeypatch.setattr(sheet_style, "_other_roots", lambda *_a: None)
        monkeypatch.setattr(sheet_style.json, "loads", lambda text: aliases if where == "project" else [])
    out = check(sch, "sense_net_join")
    assert out["status"] == "incomplete" and any("bus that crosses sheets" in g["reason"] for g in out["not_measured"])


# --------------------------------------------------------------------------- delta review 3


@pytest.mark.parametrize("second", ["{X,VSEN}", "{X VSEN}"])
def test_a_sense_member_of_a_bus_group_is_incomplete_with_any_separator(tmp_path, second):
    """J1: KiCad splits a group at a space or a comma."""
    sch = project(tmp_path)
    sheet = Sheet()
    _bus(sheet, "{A,B}", second)
    _line(sheet, 50, True, "B")
    assert check(sheet.save(sch), "sense_net_join")["status"] == "incomplete"
    root = Sheet()
    root.child("Sub", "sub.kicad_sch", 150, 90, pins={second: (150, 100)})
    _bus(root, "{A,B}")
    _line(root, 50, True, "B")
    child = Sheet(2)
    child.label(second, 50, 50, "hierarchical_label")
    child.save(sch.parent / "sub.kicad_sch")
    assert check(root.save(sch), "sense_net_join")["status"] == "incomplete"


def test_a_sense_range_on_a_sheet_pin_without_a_child_label_is_incomplete(tmp_path):
    """J2."""
    sch = project(tmp_path)
    root = Sheet()
    root.child("Sub", "sub.kicad_sch", 150, 90, pins={"ISNS[0..1]": (150, 100)})
    _bus(root, "A[0..1]")
    _line(root, 50, True, "A0")
    Sheet(2).save(sch.parent / "sub.kicad_sch")
    assert check(root.save(sch), "sense_net_join")["status"] == "incomplete"


@pytest.mark.parametrize("name", ["ISENSE/VM", "ISENSE{slash}VM", "ISNS.P"])
def test_a_sense_name_with_a_slash_or_a_group_prefix_is_judged_whole(tmp_path, name):
    """K1 and K2."""
    sheet = Sheet()
    _line(sheet, 50, True, name)
    assert [f["sense_net"] for f in check(sheet.save(project(tmp_path)), "sense_net_join")["findings"]] == [name]


def test_the_tool_text_names_a_label_where_a_wire_meets_a_bus():
    """K3."""
    text = " ".join(inspect.getsource(schematic_toolset).split("def check_schematic_style(")[1].split("from boardproof import sheet_style")[0].split())
    assert "a label where a wire meets a bus" in text


# --------------------------------------------------------------------------- delta review 4


@pytest.mark.parametrize("second", ["VS[1..2]", "VS_{[1..2]}"])
def test_a_range_in_subscript_markup_is_not_read_as_a_group(tmp_path, second):
    """L1: KiCad names the second member VS2, which the caller's pattern matches; its net is the +5V wire Q2."""
    sheet = Sheet()
    _bus(sheet, "Q[1..2]", second)
    _line(sheet, 50, True, "Q2")
    out = check(sheet.save(project(tmp_path)), "sense_net_join", thresholds={"sense_patterns": [r"^VS\d"]})
    assert out["status"] == "incomplete" and out["no_findings"] is False


@pytest.mark.parametrize("low, high", [("CS_N", "CS_P"), ("CS.N", "CS.P"), ("CS/N", "CS/P"), ("CS{slash}N", "CS/P"), ("AMP.CSN", "AMP_CSP"), ("cs.n", "CS_P")])
def test_the_negative_side_of_a_sense_pair_is_found_in_every_spelling(tmp_path, low, high):
    """L2: slash and dot are read for the pair as they are for the patterns."""
    sch = project(tmp_path)
    sheet = Sheet()
    _shunt(sheet, tie=False, sense=low)
    assert check(sheet.save(sch), "sense_net_join")["measured"]["sense_nets"] == []
    sheet.label(high, 120, 100, "global_label")
    out = check(sheet.save(sch), "sense_net_join")
    assert [(f["problem"], f["sense_net"]) for f in out["findings"]] == [("no_net_tie", low)]


def test_a_negative_name_of_another_pair_stays_a_chip_select():
    assert sheet_style._sense_names({"SPI.CSN", "AMP.CSP", "U1/CSN", "U2/CSP"}, sheet_style.DEFAULTS["sense_patterns"]) == {"AMP.CSP", "U2/CSP"}


def test_the_tool_text_states_how_slashes_and_dots_are_read():
    """M2."""
    text = " ".join(inspect.getsource(schematic_toolset).split("def check_schematic_style(")[1].split("from boardproof import sheet_style")[0].split())
    assert "each side of a slash is also judged alone" in text and "in a sense name a dot also counts as an underscore" in text
    assert "CSN counts only beside its CSP (the same whole name with P for N)" in text


# --------------------------------------------------------------------------- delta review 5


@pytest.mark.parametrize("second, wire", [("{CSN CSP}", "CSN"), ("{brace}CSN CSP}", "CSN"), ("_~{X}{CSN CSP}", "_~{X}.CSN")])
def test_a_group_behind_an_escape_or_markup_on_a_wire_is_incomplete(tmp_path, second, wire):
    """N1: two bus names on one wire, no bus drawn. KiCad joins their first members, VBAT and the sense wire."""
    sheet = Sheet()
    sheet.wire((40, 120), (80, 120))
    sheet.label("{VBAT B}", 40, 120)
    sheet.label(second, 40, 120)
    _line(sheet, 50, False, "VBAT")
    _line(sheet, 80, False, wire)
    out = check(sheet.save(project(tmp_path)), "sense_net_join")
    assert out["status"] == "incomplete" and out["no_findings"] is False
