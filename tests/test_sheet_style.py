"""check_schematic_style (issue 505): each rule on fixture sheets, with the finding's uuid and raw position, and every way a sheet
can be unreadable. An unread sheet is incomplete, never free of findings."""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import kicad_cli, sheet_overlaps, sheet_style, sheet_tree, write_layer
from boardproof.toolsets import schematic as schematic_toolset
from tests._style_fixture import Sheet, project


def check(sch: Path, *rules: str, **kw) -> dict:
    return sheet_style.check_schematic_style(str(sch), rules=list(rules) or None, **kw)


def of(out: dict, rule: str) -> list[dict]:
    return [f for f in out["findings"] if f["rule"] == rule]


# --------------------------------------------------------------------------- paper_size


@pytest.mark.parametrize("paper", ['(paper "Letterish")'])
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
    '(symbol (lib_id "Device:Gone") (at 10 10 0) @UUID@)',
])
def test_an_item_that_cannot_be_read_makes_the_result_incomplete(tmp_path, item):
    sheet = Sheet()
    uuid = sheet.raw(item)
    out = check(sheet.save(project(tmp_path), broken=True), "paper_size")
    assert out["status"] == "incomplete" and out["not_measured"][0]["uuids"] == [uuid] and out["no_findings"] is False


def test_a_library_pin_without_a_position_is_incomplete(tmp_path):
    sheet = Sheet()
    uuid = sheet.symbol("Device:R", "R1", 50, 50)
    sheet.libs["Device:R"] = sheet.libs["Device:R"].replace("(at 0 3.81 270)", "", 1)
    out = check(sheet.save(project(tmp_path), broken=True), "sense_net_join")
    assert out["status"] == "incomplete" and out["not_measured"][0]["uuids"] == [uuid]


@pytest.mark.parametrize("sheets, reason", [
    ([{"filename": "demo.kicad_sch"}, {"filename": "second.kicad_sch"}], "second.kicad_sch"),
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


# --------------------------------------------------------------------------- text_size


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


def test_two_sheets_on_one_block_and_numbers_that_are_missing(tmp_path):
    sch, ids = _two_sheets(tmp_path, ["R101", "R102"], ["R103", "R?", "RX"])
    out = check(sch, "reference_block")
    assert {(f["uuid"], f["problem"]) for f in out["findings"]} == {(ids["R103"], "block_shared"), (ids["R?"], "no_number"), (ids["RX"], "no_number")}


def test_a_reference_kicad_may_read_differently_is_incomplete(tmp_path):
    sch = project(tmp_path)
    sheet = Sheet()
    uuid = sheet.symbol("Device:R", "R1", 50, 50, instances='(path "/11111111-1111-4111-8111-111111111111" (reference "R9") (unit 1))')
    out = check(sheet.save(sch), "reference_block")
    assert out["status"] == "incomplete" and out["not_measured"][0]["uuids"] == [uuid]


# --------------------------------------------------------------------------- overlap and outside_page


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


def test_texts_stacked_line_by_line_are_one_note(tmp_path):
    sheet = Sheet()
    ids = [sheet.text(f"line {i} of the note", 50, 50 + 2.54 * i) for i in range(4)]
    for i in range(4):
        sheet.text(f"apart {i}", 120, 50 + 10 * i)
    out = check(sheet.save(project(tmp_path)), "sheet_note")
    assert [(f["uuid"], f["lines"], [i["uuid"] for i in f["items"]]) for f in out["findings"]] == [(ids[0], 4, ids)]


def test_ticket_patterns_are_a_threshold_and_a_bad_one_is_refused(tmp_path):
    assert [f["problems"] for f in _note(tmp_path, "ABC-12", ticket_patterns=[r"ABC-\d+"])] == [["ticket_number"]]
    assert check(tmp_path / "proj" / "demo.kicad_sch", thresholds={"ticket_patterns": ["("]})["code"] == "invalid_spec"


# --------------------------------------------------------------------------- ground_alignment


def test_the_deviating_ground_symbol_is_named_against_the_common_y(tmp_path):
    sheet = Sheet()
    for i, y in enumerate((60, 60, 65)):
        sheet.symbol("Device:R", f"R{i + 1}", 50 + 20 * i, 50)
        sheet.wire((50 + 20 * i, 53.81), (50 + 20 * i, y))
        last = sheet.symbol("power:GND", f"#PWR0{i + 1}", 50 + 20 * i, y)
    sheet.wire((50, 46.19), (70, 46.19), (90, 46.19))
    out = check(sheet.save(project(tmp_path)), "ground_alignment")
    assert [(f["uuid"], f["at"], f["common_y"]) for f in out["findings"]] == [(last, [90.0, 65.0], 60.0)]


# --------------------------------------------------------------------------- local_label_in_block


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


def test_a_net_tie_is_known_by_its_footprint_too(tmp_path):
    sheet = Sheet()
    _shunt(sheet, tie=True)
    sheet.symbol("Device:R", "NT2", 60, 30, fields={"Footprint": "NetTie:NetTie-2_SMD_Pad0.5mm"})
    sheet.wire((60, 26.19), (50, 26.19), (50, 40))
    sheet.wire((60, 33.81), (66, 33.81), (66, 43))
    sheet.junction(66, 43)
    out = check(sheet.save(project(tmp_path)), "sense_net_join")
    assert [(f["problem"], f["net_ties"]) for f in out["findings"]] == [("several_net_ties", ["NT1", "NT2"])]


@pytest.mark.parametrize("name", ["pic_programmer"])
def test_the_nets_of_a_kicad_demo_are_kicad_clis(kicad_demo, tmp_path, name):
    folder, _, file = name.partition("/")
    sch = kicad_demo(folder) / f"{file or folder}.kicad_sch"
    assert _ours(sch) == _oracle(sch, tmp_path)


# --------------------------------------------------------------------------- the answer and the registered tool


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


def _bus_entry_without_a_bus(sheet: Sheet) -> None:
    _line(sheet, 50, True)
    _line(sheet, 52.54, False, "ISENSE_P", x=82.54)
    sheet.items = [i for i in sheet.items if '"R2"' not in i]
    sheet.raw("(bus_entry (at 80 50) (size 2.54 2.54) (stroke (width 0) (type default)) @UUID@)")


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


@pytest.mark.parametrize("instances", [
    '(path "/PATH" (reference "R1") (unit 1)) (path "/PATH" (reference "R2") (unit 1))',  # a path KiCad's reading of is not proven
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
    ("(at 55 48.5 0)", "(at 55 48.5 x)"),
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


def test_a_turned_text_box_wraps_along_its_height(tmp_path):
    sheet = Sheet()
    uuid = sheet.raw('(text_box "a long note that wraps several times in here" (exclude_from_sim no) (at 50 50 90) (size 60 14) (margins 1 1 1 1) '
                     '(stroke (width 0) (type default)) (fill (type none)) (effects (font (size 1.27 1.27)) (justify left top)) @UUID@)')
    out = check(sheet.save(project(tmp_path)), "sheet_note")
    assert [(f["uuid"], f["problems"]) for f in out["findings"]] == [(uuid, ["too_many_lines"])]


@pytest.mark.parametrize("name", ["Earth", "Earth_Protective", "Chassis"])
def test_earth_symbols_are_ground_symbols(name):
    assert sheet_style._matches(name, sheet_style.DEFAULTS["ground_patterns"])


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
    ('(jumper_pin_groups ("1" "2"))', "2", "(in_bom yes) (on_board no) (dnp no)"),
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


def test_not_checked_names_what_overlap_leaves_out():
    """D4."""
    line = next(n for n in sheet_style.NOT_CHECKED if n.startswith("overlap"))
    assert [k for k in ("power symbol", "wires over symbols", "junctions", "no-connect", "bus entries", "buses", "shapes", "text boxes", "tables",
                        "directive labels", "sheet pins", "Footprint") if k not in line] == []


@pytest.mark.parametrize("number, pins", [("1", ["1"]), ("[1-3]", ["1", "2", "3"]), ("[A9-A10,B1]", ["A9", "A10", "B1"]), ("[x-y]", ["[x-y]"]), ("[3-1]", ["[3-1]"]), ("[A1-B3]", ["[A1-B3]"])])
def test_pin_number_expansion(number, pins):
    assert sheet_style._pin_numbers(number) == pins


def test_a_child_sheet_given_as_the_root_is_incomplete(tmp_path):
    """G3."""
    sch = _sense_over_a_sheet(tmp_path)
    child = sch.parent / "sub.kicad_sch"
    out = check(child, "paper_size", root_sch=str(child))
    assert out["status"] == "incomplete" and "demo.kicad_sch" in out["not_measured"][0]["reason"]


def test_a_sense_name_on_a_sheet_pin_alone_is_judged(tmp_path):
    sch = project(tmp_path)
    root = Sheet()
    root.child("Sub", "sub.kicad_sch", 100, 30, pins={"ISENSE_P": (100, 50)})
    _line(root, 50, True)
    root.wire((80, 50), (100, 50))
    Sheet(2).save(sch.parent / "sub.kicad_sch")
    out = check(root.save(sch), "sense_net_join")
    assert [(f["at"], f["sense_net"], f["power_net"]) for f in out["findings"]] == [([100.0, 50.0], "ISENSE_P", "+5V")] and out["findings"][0]["uuid"]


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
    lambda s: (_bus(s, "A[0..1]", "ISNS[0..1]"), _line(s, 50, True, "A0")),
])
def test_a_sense_name_inside_a_bus_name_or_on_a_bus_is_incomplete(tmp_path, build):
    """E1: none of these names is read as the name of a wire's net."""
    sheet = Sheet()
    build(sheet)
    out = check(sheet.save(project(tmp_path)), "sense_net_join")
    assert out["status"] == "incomplete" and out["no_findings"] is False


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


def test_the_tool_text_states_when_a_child_counts_as_a_root():
    """E2."""
    text = " ".join(inspect.getsource(schematic_toolset).split("def check_schematic_style(")[1].split("from boardproof import sheet_style")[0].split())
    assert "a sheet with a .kicad_pro of its own name is read as a project of its own" in text


def test_ki_fields_are_named_as_not_compared():
    assert any("ki_" in line for line in sheet_style.NOT_CHECKED if line.startswith("overlap"))


# --------------------------------------------------------------------------- delta review 3


def test_the_tool_text_names_a_label_where_a_wire_meets_a_bus():
    """K3."""
    text = " ".join(inspect.getsource(schematic_toolset).split("def check_schematic_style(")[1].split("from boardproof import sheet_style")[0].split())
    assert "a label where a wire meets a bus" in text


# --------------------------------------------------------------------------- delta review 4


def test_a_negative_name_of_another_pair_stays_a_chip_select():
    assert sheet_style._sense_names({"SPI.CSN", "AMP.CSP", "U1/CSN", "U2/CSP"}, sheet_style.DEFAULTS["sense_patterns"]) == {"AMP.CSP", "U2/CSP"}


def test_the_tool_text_states_how_slashes_and_dots_are_read():
    """M2."""
    text = " ".join(inspect.getsource(schematic_toolset).split("def check_schematic_style(")[1].split("from boardproof import sheet_style")[0].split())
    assert "each side of a slash is also judged alone" in text and "in a sense name a dot also counts as an underscore" in text
    assert "CSN counts only beside its CSP (the same whole name with P for N)" in text


# --------------------------------------------------------------------------- delta review 5


@pytest.mark.parametrize("second, wire", [("{CSN CSP}", "CSN")])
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
