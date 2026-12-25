"""replace_symbols: pads of the footprint that get no net after the swap (GitHub issue 516), with real kicad-cli.

A symbol with fewer pins than the footprint has pads was accepted without a word. Which pins exist is
read from kicad-cli's netlist before and after, which pads exist from the raw ``(pad ...)`` tokens of
the library footprint. A footprint that cannot be read is reported as unknown, never as fine.
"""

from __future__ import annotations

import functools
import os
from pathlib import Path

import shutil

import pytest
from kicad_tools.sexp import parse_string

from boardproof import kicad_cli, sheet_editing, write_layer
from boardproof.toolsets import library as library_toolset
from boardproof.toolsets import project as project_toolset
from tests._kicad_faults import rewrite_bytes
from tests import test_replace_symbols as base
from tests.test_replace_symbols import _bytes, _replace, _tools

_need_kicad_cli, sheet = base._need_kicad_cli, base.sheet  # the fixtures of the replace_symbols tests

SOIC8 = "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"
R0603 = "Resistor_SMD:R_0603_1608Metric"


def _template_table() -> Path:
    """The global table KiCad copies on its first start."""
    return kicad_cli.find_kicad_cli().parent.parent / "share" / "kicad" / "template" / "fp-lib-table"


@functools.cache
def _config_version() -> str:
    """The version part of KiCad's configuration folder, asked once per process (issue 691): the answer cannot change."""
    return ".".join(kicad_cli._run(["version"]).stdout.split(".")[:2])


@pytest.fixture(autouse=True)
def config_home(tmp_path, monkeypatch) -> Path:
    """A KiCad configuration of this test's own, with the global table KiCad creates on first start (its template)."""
    version = _config_version()
    home = tmp_path / "kicad-config"
    (home / version).mkdir(parents=True)
    shutil.copyfile(_template_table(), home / version / "fp-lib-table")
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(home))
    for name in [n for n in os.environ if n.endswith(("_FOOTPRINT_DIR", "_TEMPLATE_DIR"))]:
        monkeypatch.delenv(name)
    return home / version


def _footprint(sch, ref: str, value: str) -> None:
    out = _tools()["set_properties"](str(sch), [{"reference": ref, "set": {"Footprint": value}}])
    assert out["ok"] is True, out


def _check(result: dict, ref: str = "R1") -> dict:
    entry = next(e for e in result.get("replaced", result.get("would_replace")) if e["reference"] == ref)
    assert len(entry["pad_check"]) == 1, entry["pad_check"]
    return entry["pad_check"][0]


def _j8_on_soic(sch) -> None:
    assert _replace(sch, [{"reference": "R1", "lib_id": "parts:J8"}])["ok"] is True
    _footprint(sch, "R1", SOIC8)


@pytest.mark.parametrize("dry_run", [False, True])
def test_pads_without_a_pin_on_the_new_symbol_are_warned_with_the_nets_they_lose(sheet, dry_run):
    _footprint(sheet, "R1", SOIC8)
    result = _replace(sheet, [{"reference": "R1", "lib_id": "parts:OnlyOne"}], allow_connectivity_change=True, dry_run=dry_run)
    assert result["ok"] is True, result
    check = _check(result)
    assert check["status"] == "pads_without_net" and check["footprint"] == SOIC8 and check["reference"] == "R1"
    assert check["pads_without_pin"] == ["2", "3", "4", "5", "6", "7", "8"]
    assert check["pads_losing_net"] == [{"pad": "2", "net": "/GNDX"}]  # pads 3 to 8 never had a net
    assert result["warnings"] == [check]


def test_a_pad_that_had_only_an_unconnected_pin_is_listed_but_loses_no_net(sheet):
    _j8_on_soic(sheet)
    result = _replace(sheet, [{"reference": "R1", "lib_id": "parts:Quad"}], allow_connectivity_change=True)
    check = _check(result)
    assert check["pads_without_pin"] == ["5", "6", "7", "8"] and check["pads_losing_net"] == [], result


def test_no_warning_when_every_pad_has_a_pin(sheet):
    _footprint(sheet, "R1", R0603)
    result = _replace(sheet, [{"reference": "R1", "lib_id": "Device:R_Small"}], allow_connectivity_change=True)
    assert result["ok"] is True, result
    assert _check(result)["status"] == "ok" and result["warnings"] == []


@pytest.mark.parametrize("footprint, reason", [
    ("", "no footprint"),
    ("Package_SO:NoSuchPart", "NoSuchPart"),
    ("nowhere:Part", "nowhere"),
    ("JustAName", "no library nickname"),
])
def test_a_footprint_that_cannot_be_resolved_is_unknown_not_fine(sheet, footprint, reason):
    if footprint:
        _footprint(sheet, "R1", footprint)
    result = _replace(sheet, [{"reference": "R1", "lib_id": "parts:Quad"}])
    assert result["ok"] is True, result
    check = _check(result)
    assert check["status"] == "unknown" and reason in check["reason"], check
    assert "pads_without_pin" not in check and result["warnings"] == [check]


@pytest.mark.parametrize("content", [
    '(footprint "Part" (version 20240108) (pad "1" smd rect)',  # truncated
    "garbage",
    '(kicad_pcb (version 20240108))',  # write_layer.save refuses it: kicad-cli crashes on such a .kicad_mod
])
def test_an_unreadable_footprint_file_is_unknown_not_fine(sheet, content):
    file = _project_footprint(sheet)
    rewrite_bytes(file, lambda _old: content.encode("utf-8"))  # a deliberately broken input
    _footprint(sheet, "R1", "mine:Part")
    result = _replace(sheet, [{"reference": "R1", "lib_id": "parts:Quad"}])
    assert result["ok"] is True, result
    assert _check(result)["status"] == "unknown", result


def test_the_footprint_the_netlist_carries_after_library_fields_is_the_one_compared(sheet):
    _footprint(sheet, "R1", SOIC8)
    result = _replace(sheet, [{"reference": "R1", "lib_id": "parts:Quad", "library_fields": True}])
    assert _check(result)["footprint"] == SOIC8  # the library's empty Footprint does not replace a filled field


def test_the_warning_is_also_on_a_connectivity_changed_refusal(sheet):
    _footprint(sheet, "R1", SOIC8)
    before = _bytes(sheet)
    result = _replace(sheet, [{"reference": "R1", "lib_id": "parts:Shifted"}])
    assert result["ok"] is False and result["code"] == "connectivity_changed", result
    assert result["warnings"][0]["pads_without_pin"] == ["3", "4", "5", "6", "7", "8"]
    assert _bytes(sheet) == before


def test_a_reference_on_more_than_one_symbol_is_unknown(sheet):
    _footprint(sheet, "R1", SOIC8)
    _footprint(sheet, "R2", SOIC8)
    uuid = _tools()["get_symbol_pins"](str(sheet), ["R2"])["symbols"][0]["uuid"]
    out = _tools()["set_properties"](str(sheet), [{"uuid": uuid, "set": {"Value": "10k"}}])
    assert out["ok"] is True, out
    root = write_layer.load(sheet)
    node = next(s for s in root.children if not s.is_atom and s.name == "symbol" and sheet_editing._uuid(s) == uuid)
    write_layer.set_string(sheet_editing._property(node, "Reference"), 1, "R1")
    path = node.find_children("instances")[0].children[0].find_children("path")[0]
    write_layer.set_string(path.find_children("reference")[0], 0, "R1")
    write_layer.save(root, sheet)  # a duplicate reference, built through the S-expression model on tmp_path
    result = _replace(sheet, [{"uuid": uuid, "lib_id": "parts:Quad"}], allow_connectivity_change=True)
    assert result["ok"] is True, result
    check = _check(result)
    assert check["status"] == "unknown" and "more than one" in check["reason"], check


def test_pads_of_a_unit_that_is_not_placed_get_no_net(sheet):
    _footprint(sheet, "R1", SOIC8)
    result = _replace(sheet, [{"reference": "R1", "lib_id": "parts:Dual"}], allow_connectivity_change=True)
    assert _check(result)["pads_without_pin"] == ["3", "4", "5", "6", "7", "8"], result  # pins 3 and 4 are unit 2's


def _project_footprint(sch, pads: str = "") -> Path:
    """``mine:Part`` in a project library, built through the write layer and registered through the tool."""
    lib = sch.parent / "mine.pretty"
    lib.mkdir(exist_ok=True)
    file = lib / "Part.kicad_mod"
    write_layer.save(parse_string(f'(footprint "Part" (version 20240108) (generator "test") (layer "F.Cu") {pads})'), file)
    registered = _tools(library_toolset)["register_library_asset"](str(sch.parent), footprint_lib_path=str(lib))
    assert registered["footprint"]["status"] == "ok", registered
    return file


def _pad(number: str, kind: str, layers: str, x: float) -> str:
    drill = "(drill 0.5) " if kind.endswith("thru_hole") else ""
    return f'(pad "{number}" {kind} circle (at {x} 0) (size 1 1) {drill}(layers {layers}))'


def test_only_numbered_copper_pads_count(sheet):
    _project_footprint(sheet, " ".join([
        _pad("1", "smd", '"F.Cu"', 0), _pad("2", "thru_hole", '"*.Cu"', 2), _pad("2", "smd", '"F.Cu"', 3),
        _pad("10", "smd", '"F.Cu"', 4), _pad("9", "smd", '"F.Cu"', 5), _pad("", "smd", '"F.Cu"', 6),
        _pad("NP", "np_thru_hole", '"*.Cu"', 8), _pad("P", "smd", '"F.Paste"', 10)]))
    _footprint(sheet, "R1", "mine:Part")
    result = _replace(sheet, [{"reference": "R1", "lib_id": "Device:R_Small"}], allow_connectivity_change=True)
    assert _check(result)["pads_without_pin"] == ["9", "10"], result  # numeric order, not "10" before "9"


def test_a_long_list_of_pads_is_bounded_and_counted(sheet):
    _project_footprint(sheet, " ".join(_pad(str(n), "smd", '"F.Cu"', 2 * n) for n in range(1, 63)))
    _footprint(sheet, "R1", "mine:Part")
    result = _replace(sheet, [{"reference": "R1", "lib_id": "Device:R_Small"}], allow_connectivity_change=True)
    check = _check(result)
    assert len(check["pads_without_pin"]) == sheet_editing.MAX_LISTED and check["pads_without_pin_count"] == 60, check


def test_an_unreadable_project_footprint_table_is_unknown(sheet):
    _footprint(sheet, "R1", R0603)
    _project_footprint(sheet)
    rewrite_bytes(sheet.parent / "fp-lib-table", lambda old: old[: len(old) // 2])  # a truncated table
    result = _replace(sheet, [{"reference": "R1", "lib_id": "Device:R_Small"}], allow_connectivity_change=True)
    assert result["ok"] is True, result
    assert _check(result)["status"] == "unknown" and "table" in _check(result)["reason"], result


def test_an_unannotated_reference_is_unknown_not_every_pad_lost(sheet):
    assert _tools()["add_symbols"](str(sheet), [{"lib_id": "Device:R", "x": 127, "y": 50.8, "ref": "R?", "value": "1k"}])["status"] == "ok"
    _footprint(sheet, "R?", R0603)
    result = _replace(sheet, [{"reference": "R?", "lib_id": "Device:R_Small"}], allow_connectivity_change=True)
    check = _check(result, "R?")
    assert check["status"] == "unknown" and "not annotated" in check["reason"], result


def test_a_reference_the_netlist_leaves_out_is_unknown(sheet, monkeypatch):
    real = sheet_editing._components_of
    monkeypatch.setattr(sheet_editing, "_components_of", lambda parsed: [c for c in real(parsed) if c["ref"] != "R1"])
    result = _replace(sheet, [{"reference": "R1", "lib_id": "Device:R_Small"}], allow_connectivity_change=True)
    check = _check(result)
    assert check["status"] == "unknown" and "0 components" in check["reason"], result


def test_a_stale_instance_path_is_unknown(sheet):
    _footprint(sheet, "R1", R0603)
    root = write_layer.load(sheet)
    node = next(s for s in root.children if not s.is_atom and s.name == "symbol" and sheet_editing._ref(s) == "R1")
    path = node.find_children("instances")[0].children[0].find_children("path")[0]
    write_layer.set_string(path, 0, "/00000000-0000-0000-0000-00000000dead")
    write_layer.save(root, sheet)
    result = _replace(sheet, [{"reference": "R1", "lib_id": "Device:R_Small"}], allow_connectivity_change=True)
    assert result["ok"] is True, result
    assert _check(result, "R1")["status"] == "unknown" and "instance" in _check(result, "R1")["reason"], result


def test_a_symbol_excluded_from_the_board_is_not_applicable(sheet):
    _footprint(sheet, "R1", SOIC8)
    root = write_layer.load(sheet)
    node = next(s for s in root.children if not s.is_atom and s.name == "symbol" and sheet_editing._ref(s) == "R1")
    node.find_children("on_board")[0].set_atom(0, "no")
    write_layer.save(root, sheet)
    result = _replace(sheet, [{"reference": "R1", "lib_id": "parts:OnlyOne"}], allow_connectivity_change=True)
    assert result["ok"] is True, result
    assert _check(result)["status"] == "not_applicable" and result["warnings"] == [], result


def test_a_sub_sheet_in_a_subfolder_used_twice_is_checked_for_each_reference(tmp_path):
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    root_sch = Path(made["schematic_path"])
    child = root_sch.parent / "sheets" / "child.kicad_sch"
    child.parent.mkdir()
    tools = _tools()
    assert tools["create_sheets"](str(root_sch), [{"file": "sheets/child.kicad_sch"}])["status"] == "ok"
    added = tools["add_sheet_symbols"](str(root_sch), [{"file": "sheets/child.kicad_sch", "x": 50.8, "y": 50.8,
                                                       "pins": [{"name": "A", "direction": "passive"}]}])
    assert added["ok"] is True, added
    assert tools["add_symbols"](str(child), [{"lib_id": "Device:R", "x": 101.6, "y": 101.6, "ref": "R1", "value": "1k"}])["status"] == "ok"
    _project_footprint(root_sch, " ".join(_pad(n, "smd", '"F.Cu"', 2 * i) for i, n in enumerate("123")))
    out = tools["set_properties"](str(child), [{"reference": "R1", "set": {"Footprint": "mine:Part"}}], root_sch=str(root_sch))
    assert out["ok"] is True, out

    root = write_layer.load(root_sch)  # a second use of the same file, through the S-expression model on tmp_path
    first = next(c for c in root.children if not c.is_atom and c.name == "sheet")
    first_uuid = sheet_editing._uuid(first)
    second = parse_string(write_layer.serialise(first, compact=True))
    second_uuid = "11111111-2222-3333-4444-555555555555"
    write_layer.set_string(second.find_children("uuid")[0], 0, second_uuid)
    second.find_children("at")[0].set_atom(0, 152.4)
    write_layer.set_string(sheet_editing._property(second, "Sheetname"), 1, "again")
    root.children.insert(root.children.index(first) + 1, second)
    write_layer.save(root, root_sch)
    sub = write_layer.load(child)
    node = next(c for c in sub.children if not c.is_atom and c.name == "symbol")
    project = node.find_children("instances")[0].children[0]
    path = next(p for p in project.find_children("path") if first_uuid in p.get_string(0))
    other = parse_string(write_layer.serialise(path, compact=True))
    write_layer.set_string(other, 0, path.get_string(0).replace(first_uuid, second_uuid))
    write_layer.set_string(other.find_children("reference")[0], 0, "R101")
    project.children.append(other)
    write_layer.save(sub, child)

    result = tools["replace_symbols"](str(child), [{"reference": "R1", "lib_id": "Device:R_Small"}], root_sch=str(root_sch), detail=True)
    assert result["ok"] is True, result
    checks = result["replaced"][0]["pad_check"]
    assert {c["reference"]: (c["status"], c["pads_without_pin"]) for c in checks} == {
        "R1": ("pads_without_net", ["3"]), "R101": ("pads_without_net", ["3"])}, checks


def test_the_tool_text_says_what_the_pad_check_reports():
    text = " ".join(_tools()["replace_symbols"].__doc__.split())
    for part in ("pad_check", "warnings", "pads_without_net", "pads_losing_net", "unknown", "not that the pads are fine", "not placed"):
        assert part in text, part


# --------------------------------------------------------------------------- the review of 23f9930: ok only when the library is proven


def _raw(path: Path, text: str) -> None:
    """A library table with exactly this text (no tool writes these shapes)."""
    if not path.is_file():
        shutil.copyfile(_template_table(), path)
    rewrite_bytes(path, lambda _old: text.encode("utf-8"))


def _entry(nick: str, uri: str, kind: str = "KiCad", extra: str = "") -> str:
    return f'(lib (name "{nick}") (type "{kind}") (uri "{uri}") (options "") (descr "") {extra})'


def _table_text(*entries: str) -> str:
    return "(fp_lib_table (version 7) " + " ".join(entries) + ")"


def _other_r0603(sch: Path) -> Path:
    """A library ``other.pretty`` whose R_0603 has a third pad."""
    lib = sch.parent / "other.pretty"
    lib.mkdir()
    pads = " ".join(_pad(n, "smd", '"F.Cu"', 2 * i) for i, n in enumerate("123"))
    write_layer.save(parse_string(f'(footprint "R_0603_1608Metric" (version 20240108) (generator "test") (layer "F.Cu") {pads})'),
                     lib / "R_0603_1608Metric.kicad_mod")
    return lib


def _swap_r1(sch: Path) -> dict:
    _footprint(sch, "R1", R0603)
    result = _replace(sch, [{"reference": "R1", "lib_id": "Device:R_Small"}], allow_connectivity_change=True)
    assert result["ok"] is True, result
    return _check(result)


@pytest.mark.parametrize("table", [
    _table_text(_entry("Resistor_SMD", "${NOT_SET_516}/Resistor_SMD.pretty")),
    "garbage",
    "(sym_lib_table (version 7))",
    _table_text('(lib (name "Resistor_SMD") (type "KiCad") (options "") (descr ""))'),
    _table_text(_entry("Resistor_SMD", "other.pretty")),
], ids=["unset_variable", "garbage", "sym_lib_table", "no_uri", "relative_uri"])
def test_a_project_table_that_is_not_fully_understood_is_unknown_not_ok(sheet, monkeypatch, table):
    _other_r0603(sheet)
    monkeypatch.chdir(sheet.parent)  # a relative uri must not be read from the current directory
    _raw(sheet.parent / "fp-lib-table", table)
    check = _swap_r1(sheet)
    assert check["status"] == "unknown" and "pads_without_pin" not in check, check


def test_a_nested_table_that_binds_the_nickname_is_the_one_compared(sheet):
    _other_r0603(sheet)
    _raw(sheet.parent / "nested-table", _table_text(_entry("Resistor_SMD", "${KIPRJMOD}/other.pretty")))
    _raw(sheet.parent / "fp-lib-table", _table_text(_entry("more", "${KIPRJMOD}/nested-table", "Table")))
    assert _swap_r1(sheet)["pads_without_pin"] == ["3"]


def test_a_global_table_that_binds_the_nickname_is_the_one_compared(sheet, config_home):
    lib = _other_r0603(sheet)
    _raw(config_home / "fp-lib-table", _table_text(_entry("Resistor_SMD", lib.as_posix())))
    assert _swap_r1(sheet)["pads_without_pin"] == ["3"]


def test_every_record_has_uuid_reference_status_and_footprint(sheet):
    _footprint(sheet, "R1", R0603)
    root = write_layer.load(sheet)
    node = next(s for s in root.children if not s.is_atom and s.name == "symbol" and sheet_editing._ref(s) == "R1")
    uuid = sheet_editing._uuid(node)
    path = node.find_children("instances")[0].children[0].find_children("path")[0]
    write_layer.set_string(path, 0, "/00000000-0000-0000-0000-00000000dead")
    write_layer.save(root, sheet)
    result = _replace(sheet, [{"reference": "R1", "lib_id": "Device:R_Small"}], allow_connectivity_change=True)
    check = _check(result)
    assert (check["uuid"], check["reference"], check["footprint"], check["status"]) == (uuid, None, None, "unknown"), check


def test_an_ordinary_record_has_the_same_keys(sheet):
    _footprint(sheet, "R1", R0603)
    result = _replace(sheet, [{"reference": "R1", "lib_id": "Device:R_Small"}], allow_connectivity_change=True)
    check = _check(result)
    assert check["uuid"] == result["replaced"][0]["uuid"] and check["reference"] == "R1" and check["footprint"] == R0603, check


def test_a_power_symbol_is_not_applicable(sheet):
    assert _tools()["add_symbols"](str(sheet), [{"lib_id": "power:GND", "x": 127, "y": 50.8, "ref": "#PWR01"}])["status"] == "ok"
    result = _replace(sheet, [{"reference": "#PWR01", "lib_id": "power:GNDD"}], allow_connectivity_change=True)
    check = _check(result, "#PWR01")
    assert check["status"] == "not_applicable" and result["warnings"] == [], result


def test_a_sheet_that_no_project_holds_is_unknown(sheet):
    _footprint(sheet, "R1", R0603)
    for project_file in sheet.parent.glob("*.kicad_pro"):
        project_file.unlink()
    result = _replace(sheet, [{"reference": "R1", "lib_id": "Device:R_Small"}], allow_connectivity_change=True)
    assert result["ok"] is True and result["standalone_sheet"] is True, result
    assert _check(result)["status"] == "unknown" and "no project" in _check(result)["reason"], result


@pytest.mark.parametrize("through_link", ["sheet", "root_sch", None])
def test_a_project_opened_through_a_link_is_not_ok_where_kicad_would_read_the_links_parent(sheet, tmp_path, through_link):
    """``${KIPRJMOD}/../libs``: KiCad takes the parent of the path the project is opened by (issue 516 delta 2)."""
    for parent, pads in ((sheet.parent.parent, "12"), (tmp_path / "links", "123")):
        lib = parent / "libs.pretty"
        lib.mkdir(parents=True)
        text = " ".join(_pad(n, "smd", '"F.Cu"', 2 * i) for i, n in enumerate(pads))
        write_layer.save(parse_string(f'(footprint "Part" (version 20240108) (generator "test") (layer "F.Cu") {text})'),
                         lib / "Part.kicad_mod")
    _raw(sheet.parent / "fp-lib-table", _table_text(_entry("mine", "${KIPRJMOD}/../libs.pretty")))
    _footprint(sheet, "R1", "mine:Part")
    link = tmp_path / "links" / "proj"
    link.symlink_to(sheet.parent)
    result = _replace(link / sheet.name if through_link == "sheet" else sheet, [{"reference": "R1", "lib_id": "Device:R_Small"}],
                      root_sch=str(link / sheet.name) if through_link == "root_sch" else None, allow_connectivity_change=True, dry_run=True)
    assert result["ok"] is True, result
    assert _check(result)["status"] == ("unknown" if through_link else "ok"), result
