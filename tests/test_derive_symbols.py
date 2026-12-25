"""derive_symbols: library symbols with extra hidden stacked pins (GitHub issue 515), with real kicad-cli.

The source symbols are KiCad's own and a small library ``src`` built here through the write layer. What the tool
claims is read back from the raw library file and from kicad-cli's netlist of a sheet that places the result.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import threading
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp, parse_string

from boardproof import kicad_cli, sheet_editing, symbol_derive, symbol_libs, write_layer
from boardproof.sheet_tree import property_parts
from boardproof.toolsets import library as library_toolset
from boardproof.toolsets import project as project_toolset
from tests import test_replace_symbols_pads as pads
from tests._fixture_copy import built_once, copy_fixture
from tests._kicad_faults import drift, rewrite_bytes, write_unchecked
from tests.test_replace_symbols import _tools

_need_kicad_cli, config_home = pads.base._need_kicad_cli, pads.config_home

MOSFET = "Transistor_FET:BSC040N10NS5"  # extends Q_NMOS_SSSGD_AvalancheRated: S 1 (2 and 3 hidden on it), G 4, D 5
DRAIN = {"5": ["6", "7", "8"]}


def _pin(number: str, name: str, x: float, y: float, kind: str = "passive", extra: str = "") -> str:
    return (f'(pin {kind} line (at {x} {y} 0) (length 1.27) {extra} (name "{name}" (effects (font (size 1.27 1.27)))) '
            f'(number "{number}" (effects (font (size 1.27 1.27)))))')


def _field(name: str, value: str) -> str:
    return f'(property "{name}" "{value}" (at 0 0 0) (effects (font (size 1.27 1.27))))'


def _symbol(name: str, *pins: str, flags: str = "(in_bom yes) (on_board yes)") -> str:
    return (f'(symbol "{name}" {flags} {_field("Reference", "U")} {_field("Value", name)} {_field("Footprint", "")} '
            f'{_field("Datasheet", "")} (symbol "{name}_1_1" {" ".join(pins)}))')


def _child(name: str, parent: str, *fields: str) -> str:
    return f'(symbol "{name}" (extends "{parent}") {" ".join(fields)})'


_A, _B = _pin("1", "A", -5.08, 0), _pin("2", "B", -5.08, -2.54)
_DRIVERS = ("passive", "output", "power_out", "tri_state", "bidirectional", "power_in")
_NO_DRIVERS = ("input", "unspecified", "open_collector", "open_emitter")
_SOURCES = [
    *[_symbol(f"T_{kind}", _A, _pin("2", "B", -5.08, -2.54, kind)) for kind in (*_DRIVERS, *_NO_DRIVERS)],
    _symbol("Common", _A).replace('(symbol "Common_1_1"', f'(symbol "Common_0_1" {_pin("9", "V", 0, 5.08, "unspecified")}) '
                                 f'(symbol "Common_2_1" {_pin("2", "B", -5.08, 0)}) (symbol "Common_1_1"'),
    _symbol("Private", _A, _B).replace("(symbol \"Private_1_1\"", '(property private "P1" "one" (at 0 0 0) (effects (font (size 1.27 1.27)))) (symbol "Private_1_1"'),
    _child("PrivateChild", "Private", _field("Reference", "U"), _field("Value", "PrivateChild"),
           '(property private "P2" "two" (at 0 0 0) (effects (font (size 1.27 1.27))))'),
    _symbol("Two", _A, _B),
    _symbol("Hidden", _A, _pin("2", "A", -5.08, 0, extra="(hide yes)")),
    _symbol("Nc", _A, _pin("2", "B", -5.08, -2.54, "no_connect")),
    _symbol("Free", _A, _pin("2", "B", -5.08, -2.54, "free")),
    _symbol("Range", _A, _pin("[2-4]", "B", -5.08, -2.54)),
    _symbol("Twice", _A, _B, _pin("2", "B", -5.08, -5.08)),
    _symbol("Alt", _A, _pin("2", "B", -5.08, -2.54, "bidirectional", '(alternate "SDA" output line)')),
    _symbol("NoBom", _A, _B, flags="(in_bom no) (on_board yes)"),
    _child("NoBomChild", "NoBom", _field("Reference", "U"), _field("Value", "NoBomChild")),
    _child("NoBomGrandchild", "NoBomChild", _field("Reference", "U"), _field("Value", "NoBomGrandchild")),
    _child("Mid", "Two", _field("Reference", "Q"), _field("Value", "Mid"), _field("Maker", "mid"), _field("Own", "mid")),
    _child("Leaf", "Mid", _field("Reference", ""), _field("Value", "Leaf"), _field("Datasheet", "leaf.pdf"), _field("Maker", "leaf")),
]


@pytest.fixture
def project(tmp_path, request) -> Path:
    """A copy of the project of ``_build_project``, built once per process (issue 691)."""
    return built_once("derive_symbols project", _build_project, request, tmp_path / "proj").parent


def _build_project(folder: Path) -> Path:
    """A project with the library ``src`` of ``_SOURCES`` registered; returns its root sheet."""
    made = project_toolset._project_create(str(folder), "demo")
    assert made["status"] == "created", made
    write_layer.save(parse_string('(kicad_symbol_lib (version 20231120) (generator "test") ' + " ".join(_SOURCES) + ")"), folder / "src.kicad_sym")
    assert _tools(library_toolset)["register_library_asset"](str(folder), symbol_lib_path=str(folder / "src.kicad_sym"))["status"] == "ok"
    return Path(made["schematic_path"])


def _derive(project: Path, *symbols: dict, **kwargs) -> dict:
    return _tools(library_toolset)["derive_symbols"](str(project), list(symbols), **kwargs)


def _spec(lib_id: str, stacks: dict, name: str = "New", **more) -> dict:
    return {"lib_id": lib_id, "name": name, "stacked_pins": stacks, **more}


def _files(folder: Path) -> dict[str, bytes | None]:
    return {str(p.relative_to(folder)): p.read_bytes() if p.is_file() else None for p in folder.rglob("*")}


def _library(project: Path) -> Path:
    return project / "lib" / "derived_symbols.kicad_sym"


def _node(file: Path, name: str):
    found = [s for s in write_layer.load(file).find_children("symbol") if s.get_string(0) == name]
    assert len(found) == 1
    return found[0]


def _fields(symbol) -> dict[str, str]:
    return {p.get_string(0): p.get_string(1) for p in symbol.find_children("property")}


def _raw_pins(symbol) -> dict[str, dict]:
    out = {}
    for block in symbol.find_children("symbol"):
        for pin in block.find_children("pin"):
            hide = pin.find("hide")
            out[pin.find("number").get_string(0)] = {
                "block": block.get_string(0), "type": pin.get_string(0), "at": pin.find("at").values, "name": pin.find("name").get_string(0),
                "hidden": hide is not None and hide.get_string(0) == "yes", "alternates": len(pin.find_children("alternate"))}
    return out


# --------------------------------------------------------------------------- what is derived


def test_every_pad_of_an_eight_pad_footprint_ends_on_the_right_net(project):
    """The reported case: BSC040N10NS5 plus drain pins 6 to 8, placed and wired by its visible pins only."""
    result = _derive(project, _spec(MOSFET, DRAIN, "BSC040N10NS5_8", footprint=pads.SOIC8))
    assert result["ok"] is True and result["written"] is True and result["registered"] is True, result
    row = result["symbols"][0]
    assert row["lib_id"] == "derived_symbols:BSC040N10NS5_8" and row["status"] == "derived"
    assert row["flattened_from"] == ["Q_NMOS_SSSGD_AvalancheRated"]
    assert [(p["number"], p["stacked_on"], p["type"], p["hidden"]) for p in row["added_pins"]] == [(n, "5", "passive", True) for n in "678"]
    assert row["pad_check"]["status"] == "ok" and result["warnings"] == [], row

    sch = project / "demo.kicad_sch"
    tools = _tools()
    placed = tools["add_symbols"](str(sch), [{"lib_id": row["lib_id"], "x": 101.6, "y": 101.6, "ref": "Q1", "value": "BSC040N10NS5"}])
    assert placed["status"] == "ok", placed
    # raw library positions: S (2.54, -5.08), G (-5.08, 0), D (2.54, 5.08); sheet y = origin y - pin y
    labels = [{"text": t, "x": x, "y": y, "kind": "global"} for t, x, y in (("SRC", 104.14, 106.68), ("GATE", 96.52, 101.6), ("DRAIN", 104.14, 96.52))]
    labelled = tools["add_labels"](str(sch), labels)
    assert labelled["status"] == "ok", labelled
    nets = sheet_editing.nets_from(sch)
    assert {name: {pin for _ref, pin in nodes} for name, nodes in nets.items()} == {
        "SRC": {"1", "2", "3"}, "GATE": {"4"}, "DRAIN": {"5", "6", "7", "8"}}


def _wired_erc(project: Path, lib_id: str, pin_xy: tuple[float, float]) -> dict[str, int]:
    """ERC finding counts of a new sheet with two copies of the symbol whose pin at ``pin_xy`` (library) shares a label."""
    folder = project.parent / f"erc-{lib_id.replace(':', '-')}"
    copy_fixture(project, folder)
    sch, tools = folder / "demo.kicad_sch", _tools()
    placed = tools["add_symbols"](str(sch), [{"lib_id": lib_id, "x": x, "y": 101.6, "ref": f"Q{i}", "value": "Q"} for i, x in ((1, 50.8), (2, 101.6))])
    assert placed["status"] == "ok", placed
    dx, dy = pin_xy
    assert tools["add_labels"](str(sch), [{"text": "JOINED", "x": x + dx, "y": 101.6 - dy, "kind": "global"} for x in (50.8, 101.6)])["status"] == "ok"
    out: dict[str, int] = {}
    for page in kicad_cli.run_erc(sch)["sheets"]:
        for v in page["violations"]:
            out[v["type"]] = out.get(v["type"], 0) + 1
    return out


def test_a_gate_that_nothing_drives_stays_an_erc_error(project):
    """KiCad counts a passive pin as a driver, so a passive pin stacked on an input would hide pin_not_driven."""
    assert _derive(project, _spec(MOSFET, {"4": ["9"]}))["ok"] is True
    source, derived = (_wired_erc(project, lib_id, (-5.08, 0)) for lib_id in (MOSFET, "derived_symbols:New"))
    assert source["pin_not_driven"] == derived["pin_not_driven"] == 1, (source, derived)


def test_an_added_pin_is_passive_only_where_that_drives_nothing_new(project):
    kinds = [*_DRIVERS, *_NO_DRIVERS]
    result = _derive(project, *[_spec(f"src:T_{kind}", {"2": ["3", "4"]}, f"N_{kind}") for kind in kinds])
    assert result["ok"] is True, result
    expected = {kind: "passive" if kind in _DRIVERS else kind for kind in kinds}
    assert {kind: row["added_pins"][0]["type"] for kind, row in zip(kinds, result["symbols"], strict=True)} == expected
    assert {kind: _raw_pins(_node(_library(project), f"N_{kind}"))["3"]["type"] for kind in kinds} == expected


def test_an_unspecified_pin_common_to_all_units_can_be_stacked_on(project):
    result = _derive(project, _spec("src:Common", {"9": ["10", "11"]}))
    assert result["ok"] is True, result
    assert [(p["unit"], p["type"]) for p in result["symbols"][0]["added_pins"]] == [(0, "unspecified")] * 2


def test_private_fields_of_a_symbol_that_extends_another_are_all_kept(project):
    result = _derive(project, _spec("src:PrivateChild", {"1": ["3"]}))
    assert result["ok"] is True, result
    parts = [property_parts(p) for p in _node(_library(project), "New").find_children("property")]
    assert ("P1", "one", True) in parts and ("P2", "two", True) in parts, parts


def test_a_symbol_that_extends_another_becomes_stand_alone_with_its_own_fields(project):
    source = Path(_derive(project, _spec(MOSFET, DRAIN), dry_run=True)["symbols"][0]["source_file"])
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    assert _derive(project, _spec(MOSFET, DRAIN))["ok"] is True
    node = _node(_library(project), "New")
    assert not node.find_children("extends")
    child, parent = _node(source, "BSC040N10NS5"), _node(source, "Q_NMOS_SSSGD_AvalancheRated")
    assert _fields(node) == {**_fields(parent), **_fields(child)}
    assert _fields(node)["Value"] == "BSC040N10NS5"
    assert {b.get_string(0) for b in node.find_children("symbol")} == {"New_0_1", "New_1_1"}
    assert {n: (p["type"], p["at"], p["name"]) for n, p in _raw_pins(node).items() if n not in "678"} == {
        n: (p["type"], p["at"], p["name"]) for n, p in _raw_pins(parent).items()}
    assert hashlib.sha256(source.read_bytes()).hexdigest() == before  # KiCad's library is only read


def test_two_levels_of_extends_are_flattened_from_the_root_down(project):
    result = _derive(project, _spec("src:Leaf", {"1": ["3"]}))
    assert result["ok"] is True and result["symbols"][0]["flattened_from"] == ["Mid", "Two"], result
    fields = _fields(_node(_library(project), "New"))
    assert fields["Reference"] == "Q"  # empty in Leaf: Mid's stays
    assert (fields["Value"], fields["Datasheet"], fields["Maker"], fields["Own"]) == ("Leaf", "leaf.pdf", "leaf", "mid")


def test_a_batch_with_a_multi_unit_part_puts_each_pin_into_the_unit_of_its_target(project):
    result = _derive(project, _spec("Amplifier_Operational:LM324", {"4": ["15", "EP"], "7": ["16"]}, "Quad"), _spec("src:Alt", {"2": ["3"]}, "Bus"))
    assert result["ok"] is True, result
    assert [(p["number"], p["unit"]) for p in result["symbols"][0]["added_pins"]] == [("15", 5), ("EP", 5), ("16", 2)]
    pins = _raw_pins(_node(_library(project), "Quad"))
    for new, target in (("15", "4"), ("EP", "4"), ("16", "7")):
        assert {k: pins[new][k] for k in ("block", "at", "name")} == {k: pins[target][k] for k in ("block", "at", "name")}
        assert (pins[new]["type"], pins[new]["hidden"]) == ("passive", True)
    assert pins["4"]["type"] == "power_in" and pins["4"]["hidden"] is False
    bus = _raw_pins(_node(_library(project), "Bus"))
    assert bus["2"]["alternates"] == 1 and bus["3"]["alternates"] == 0 and bus["2"]["type"] == "bidirectional"


def test_a_second_call_adds_to_the_library_and_an_equal_one_changes_nothing(project):
    assert _derive(project, _spec("src:Two", {"1": ["3"]}, "First"))["ok"] is True
    first = write_layer.serialise(_node(_library(project), "First"))
    second = _derive(project, _spec("src:Two", {"1": ["3"]}, "First"), _spec("src:Two", {"2": ["3"]}, "Second"))
    assert [s["status"] for s in second["symbols"]] == ["already_present", "derived"], second
    assert write_layer.serialise(_node(_library(project), "First")) == first
    before = _files(project)
    again = _derive(project, _spec("src:Two", {"2": ["3"]}, "Second"))
    assert again["ok"] is True and again["written"] is False and again["registered"] is True
    assert _files(project) == before


def test_a_dry_run_checks_everything_and_writes_nothing(project):
    before = _files(project)
    result = _derive(project, _spec("src:Two", {"1": ["3"]}), dry_run=True)
    assert result["ok"] is True and result["symbols"][0]["status"] == "proposed"
    assert result["written"] is False and result["registered"] is False
    assert _files(project) == before


@pytest.mark.parametrize("footprint, status", [(pads.SOIC8, "mismatch"), (pads.R0603, "mismatch"), ("nowhere:Part", "unknown"), (None, "unknown")])
def test_pads_and_pins_that_do_not_match_are_warned(project, footprint, status):
    more = {"footprint": footprint} if footprint else {}
    result = _derive(project, _spec("src:Two", {"1": ["3"]}, **more), dry_run=True)
    check = result["symbols"][0]["pad_check"]
    assert result["ok"] is True and check["status"] == status, result
    assert result["warnings"] == [{"lib_id": "derived_symbols:New", **check}]
    if footprint == pads.SOIC8:
        assert check["pads_without_pin"] == ["4", "5", "6", "7", "8"] and check["pins_without_pad"] == []
    elif footprint == pads.R0603:
        assert check["pads_without_pin"] == [] and check["pins_without_pad"] == ["3"]
    else:
        assert check["reason"]


# --------------------------------------------------------------------------- refusals


@pytest.mark.parametrize("spec, code", [
    (_spec("src:Two", {"9": ["3"]}), "pin_not_found"),
    (_spec("src:Twice", {"1": ["3"]}), "unsupported_symbol"),
    (_spec("src:Two", {"1": ["2"]}), "pin_number_taken"),
    (_spec("src:Hidden", {"2": ["3"]}), "unsupported_pin"),
    (_spec("src:Nc", {"2": ["3"]}), "unsupported_pin"),
    (_spec("src:Free", {"2": ["3"]}), "unsupported_pin"),
    (_spec("src:Range", {"1": ["3"]}), "unsupported_symbol"),
    (_spec("src:NoBomGrandchild", {"1": ["3"]}), "unsupported_symbol"),
    (_spec("74xx:74LS00", {"1": ["15"]}), "unsupported_symbol"),
    (_spec("power:GND", {"1": ["2"]}), "unsupported_symbol"),
    (_spec("src:Absent", {"1": ["3"]}), "symbol_not_found"),
    (_spec("nolib:Two", {"1": ["3"]}), "lib_unresolved"),
    (_spec("Two", {"1": ["3"]}), "invalid_spec"),
    (_spec("src:Two", {}), "invalid_spec"),
    (_spec("src:Two", {"1": []}), "invalid_spec"),
    (_spec("src:Two", {"1": "3"}), "invalid_spec"),
    (_spec("src:Two", {"1": [3]}), "invalid_spec"),
    (_spec("src:Two", {"1": ["3-\n"]}), "invalid_spec"),
    (_spec("src:Two", {"1": ["[3-5]"]}), "invalid_spec"),
    (_spec("src:Two", {"1": ["3"], "2": ["3"]}), "invalid_spec"),
    (_spec("src:Two", {"1": ["3"]}, "a:b"), "invalid_spec"),
    (_spec("src:Two", {"1": ["3"]}, "a\n"), "invalid_spec"),
    (_spec("src:Two", {"1": ["3"]}, footprint="NoColon"), "invalid_spec"),
    ({"lib_id": "src:Two", "name": "New"}, "invalid_spec"),
    (_spec("src:Two", {"1": ["3"]}, pins={}), "invalid_spec"),
])
def test_a_refused_symbol_refuses_the_whole_call_and_writes_nothing(project, spec, code):
    before = _files(project)
    result = _derive(project, _spec("src:Two", {"1": ["3"]}, "Good"), spec)
    assert (result["ok"], result["code"]) == (False, code), result
    assert _files(project) == before


def test_a_flag_that_is_not_the_default_is_kept_over_one_level_of_extends(project):
    assert _derive(project, _spec("src:NoBomChild", {"1": ["3"]}))["ok"] is True
    assert _node(_library(project), "New").find("in_bom").get_string(0) == "no"


def test_embedded_files_of_a_symbol_that_extends_another_are_refused():
    """On the tree: a library with a file blob KiCad accepts cannot be built by hand."""
    child, parent = parse_string(_child("C", "Two", "(embedded_files)")), parse_string(_symbol("Two", _A))
    with pytest.raises(symbol_derive.SheetAuthoringError, match="embedded files"):
        symbol_derive._flattened([child, parent], "New", "src:C")
    assert symbol_derive._flattened([parse_string(_child("C", "Two")), parent], "New", "src:C").get_string(0) == "New"


def test_the_same_name_twice_in_a_call_is_refused(project):
    assert _derive(project, _spec("src:Two", {"1": ["3"]}), _spec("src:Two", {"2": ["3"]}))["code"] == "invalid_spec"


def test_another_symbol_of_that_name_is_never_overwritten(project):
    assert _derive(project, _spec("src:Two", {"1": ["3"]}))["ok"] is True
    before = _files(project)
    assert _derive(project, _spec("src:Two", {"2": ["3"]}))["code"] == "symbol_exists"
    assert _files(project) == before


def test_a_library_of_another_file_version_is_not_extended(project):
    (project / "lib").mkdir()
    write_layer.save(parse_string(f'(kicad_symbol_lib (version 20231120) (generator "test") {_symbol("Old", _A)})'), _library(project))
    before = _files(project)
    assert _derive(project, _spec("src:Two", {"1": ["3"]}))["code"] == "library_version_differs"
    assert _files(project) == before


def test_only_a_library_inside_the_project_is_written(project, tmp_path, monkeypatch):
    spec = _spec("src:Two", {"1": ["3"]})
    assert _derive(project, spec, library_dir="../out")["code"] == "invalid_spec"
    assert _derive(project, spec, library_name="a/b")["code"] == "invalid_spec"
    assert _derive(tmp_path, spec)["code"] == "not_a_project"
    (tmp_path / "out").mkdir()
    (project / "link").symlink_to(tmp_path / "out", target_is_directory=True)
    assert _derive(project, spec, library_dir="link")["code"] == "outside_project"
    assert list((tmp_path / "out").iterdir()) == []
    monkeypatch.setattr(symbol_libs, "kicad_symbol_dirs", lambda: [project])
    assert _derive(project, spec)["code"] == "installed_library"
    assert not _library(project).exists()


def test_a_taken_or_disabled_library_name_is_refused(project):
    before = _files(project)
    assert _derive(project, _spec("src:Two", {"1": ["3"]}), library_name="src")["code"] == "library_name_taken"
    assert _files(project) == before


@pytest.mark.parametrize("rows", [
    [("derived_symbols", "lib/derived_symbols", ("disabled",))],
    [("other", "lib/derived_symbols", ())],
    [("other", "lib/derived_symbols", ()), ("derived_symbols", "lib/else", ())],
])
def test_a_library_registered_disabled_or_under_another_name_is_refused(project, rows):
    for nickname, file, flags in rows:
        row = library_toolset._make_lib_entry(nickname, f"${{KIPRJMOD}}/{file}.kicad_sym")
        for flag in flags:
            row.append(SExp.list(flag))
        assert library_toolset._write_table(library_toolset._read_table(project / "sym-lib-table", "sym"), row) == []
    before = _files(project)
    assert _derive(project, _spec("src:Two", {"1": ["3"]}))["code"] == "library_name_taken"
    assert _files(project) == before


def test_a_library_file_that_is_a_link_is_refused(project):
    (project / "lib").mkdir()
    _library(project).symlink_to(project / "src.kicad_sym")
    before = _files(project)
    assert _derive(project, _spec("src:Two", {"1": ["3"]}))["code"] == "outside_project"
    assert _files(project) == before


def test_a_registration_that_does_not_resolve_is_no_success(project, monkeypatch):
    real = library_toolset._register_one
    monkeypatch.setattr(library_toolset, "_register_one", lambda folder, *a: {"status": "ok"} if folder == project else real(folder, *a))
    result = _derive(project, _spec("src:Two", {"1": ["3"]}))
    assert (result["ok"], result["code"], result["written"]) == (False, "library_not_registered", True), result


def test_the_name_of_an_installed_library_is_refused(project):
    """A project library named Device would hide KiCad's Device from every sheet of the project. This test's KiCad
    configuration has no global symbol table, so only the installed files tell."""
    before = _files(project)
    result = _derive(project, _spec("Device:R", {"1": ["3"]}), library_name="Device")
    assert (result["ok"], result["code"]) == (False, "library_name_taken"), result
    assert _files(project) == before


def test_a_library_the_project_already_has_under_an_installed_name_is_extended(project):
    """The project's row hid KiCad's Device before the call, so the call changes nothing about that."""
    first = _derive(project, _spec("src:Two", {"1": ["3"]}, "First"))
    library = _library(project).rename(project / "lib" / "Device.kicad_sym")
    assert first["ok"] is True
    assert _tools(library_toolset)["register_library_asset"](str(project), symbol_lib_path=str(library))["status"] == "ok"
    result = _derive(project, _spec("src:Two", {"1": ["3"]}, "Second"), library_name="Device")
    assert (result["ok"], result["written"], result["symbols"][0]["lib_id"]) == (True, True, "Device:Second"), result


def _table(path: Path, name: str, uri: str, lib_type: str = "KiCad") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    row = library_toolset._make_lib_entry(name, uri, lib_type=lib_type)
    assert library_toolset._write_table(library_toolset._read_table(path, "sym"), row) == []
    return path


@pytest.mark.parametrize("where", ["global", "global nested", "project nested"])
def test_a_name_that_any_table_kicad_reads_declares_is_refused(project, config_home, tmp_path, where):
    """config_home is KICAD_CONFIG_HOME's version folder."""
    outer = (project if where.startswith("project") else config_home) / "sym-lib-table"
    if where == "global":
        _table(outer, "mine", "/somewhere/mine.kicad_sym")
    else:
        inner = _table(tmp_path / "inner" / "sym-lib-table", "mine", "/somewhere/mine.kicad_sym")
        _table(outer, "nest", str(inner), "Table")
    before = _files(project)
    result = _derive(project, _spec("src:Two", {"1": ["3"]}), library_name="mine")
    assert (result["ok"], result["code"]) == (False, "library_name_taken"), result
    assert _derive(project, _spec("src:Two", {"1": ["3"]}), dry_run=True)["ok"] is True  # another name is free
    assert _files(project) == before


@pytest.mark.parametrize("where, uri", [
    ("global", "${NOT_SET}/sym-lib-table"), ("global", "/nowhere/sym-lib-table"), ("global", None), ("project", "${NOT_SET}/sym-lib-table"),
])
def test_a_table_that_cannot_be_resolved_leaves_the_name_unproven(project, config_home, where, uri):
    """An unset variable, a missing table, a table that nests itself."""
    outer = (project if where == "project" else config_home) / "sym-lib-table"
    _table(outer, "nest", uri or str(outer), "Table")
    before = _files(project)
    result = _derive(project, _spec("src:Two", {"1": ["3"]}))
    assert (result["ok"], result["code"]) == (False, "library_name_unproven"), result
    assert _files(project) == before


def test_kicads_own_nested_default_table_is_followed(project, config_home):
    """What KiCad 10 creates on its first start: one row that nests its template."""
    _table(config_home / "sym-lib-table", "KiCad", "${KICAD10_TEMPLATE_DIR}/sym-lib-table", "Table")
    assert _derive(project, _spec("src:Two", {"1": ["3"]}))["ok"] is True
    assert _derive(project, _spec("src:Two", {"1": ["3"]}), library_name="Device")["code"] == "library_name_taken"


def test_a_registered_library_whose_name_a_nested_table_also_has_is_refused(project, tmp_path):
    assert _derive(project, _spec("src:Two", {"1": ["3"]}))["ok"] is True
    inner = _table(tmp_path / "inner" / "sym-lib-table", "derived_symbols", "/somewhere/derived_symbols.kicad_sym")
    _table(project / "sym-lib-table", "nest", str(inner), "Table")
    assert _derive(project, _spec("src:Two", {"1": ["3"]}))["code"] == "library_name_taken"


@pytest.mark.parametrize("dry_run, name", [(False, "First"), (True, "First"), (True, "Second")])
def test_a_library_kicad_cannot_load_is_never_ok(project, dry_run, name):
    assert _derive(project, _spec("src:Two", {"1": ["3"]}, "First"))["ok"] is True
    root = write_layer.load(_library(project))
    root.append(parse_string(_child("Orphan", "Nobody", _field("Reference", "U"), _field("Value", "Orphan"))))
    write_unchecked(root, _library(project))
    before = _files(project)
    result = _derive(project, _spec("src:Two", {"1": ["3"]}, name), dry_run=dry_run)
    assert (result["ok"], result["code"]) == (False, "parse_check_failed"), result
    assert _files(project) == before


@pytest.mark.parametrize("content, code", [
    ("(kicad_sch (version 20250114))", "library_unreadable"),
    ("(kicad_symbol_lib (version 20251024", "library_unreadable"),
])
def test_a_target_that_is_no_symbol_library_is_refused(project, content, code):
    (project / "lib").mkdir()
    rewrite_bytes(_touched(_library(project)), lambda _old: content.encode())
    before = _files(project)
    assert _derive(project, _spec("src:Two", {"1": ["3"]}))["code"] == code
    assert _files(project) == before


def _touched(path: Path) -> Path:
    path.touch()
    return path


def test_a_name_that_the_library_holds_twice_is_refused(project):
    assert _derive(project, _spec("src:Two", {"1": ["3"]}))["ok"] is True
    root = write_layer.load(_library(project))
    root.append(root.find_children("symbol")[0])
    write_unchecked(root, _library(project))
    assert _derive(project, _spec("src:Two", {"1": ["3"]}))["ok"] is False
    with pytest.raises(symbol_derive.SheetAuthoringError, match="already has another symbol"):
        symbol_derive._merged(_library(project), [{"name": "New", "node": root.find_children("symbol")[0], "version": root.find("version")}])


def test_a_source_library_kicad_cannot_load_is_refused(project, monkeypatch):
    real = kicad_cli._run
    monkeypatch.setattr(kicad_cli, "_run", lambda args, *a: real(["sym", "upgrade", "/nowhere.kicad_sym"]) if args[:2] == ["sym", "upgrade"] else real(args, *a))
    assert _derive(project, _spec("src:Two", {"1": ["3"]}))["code"] == "source_unreadable"
    assert not _library(project).exists()


def test_a_dry_run_that_is_not_a_boolean_is_refused(project):
    before = _files(project)
    assert _derive(project, _spec("src:Two", {"1": ["3"]}), dry_run="false")["code"] == "invalid_spec"
    assert _files(project) == before


def test_a_symbol_that_extends_itself_is_refused():
    """On the tree: KiCad does not write such a library."""
    with pytest.raises(symbol_derive.SheetAuthoringError, match="extends itself"):
        symbol_derive._chain(parse_string(f'(kicad_symbol_lib {_child("Loop", "Loop")})'), "Loop", "src:Loop")


@pytest.mark.parametrize("how", ["locked", "read-only"])
def test_a_table_that_cannot_be_replaced_refuses_before_the_library_is_written(project, monkeypatch, how):
    table = project / "sym-lib-table"
    if how == "locked":
        (project / "~demo.kicad_pro.lck").write_bytes(b'{"hostname":"SOMEONE-ELSES-PC","username":"someone"}')
    else:
        access = os.access  # root may write any file, so the mode alone does not show it
        monkeypatch.setattr(os, "access", lambda path, mode: False if Path(path) == table else access(path, mode))
    before = _files(project)
    result = _derive(project, _spec("src:Two", {"1": ["3"]}))
    assert (result["ok"], result["code"]) == (False, "file_open_in_kicad" if how == "locked" else "file_read_only"), result
    assert _files(project) == before


def test_a_call_waits_for_another_call_that_writes_the_library(project, monkeypatch):
    monkeypatch.setattr(write_layer, "LOCK_TIMEOUT_S", 0.1)
    held, done = threading.Event(), threading.Event()

    def hold() -> None:
        with write_layer.path_lock([_library(project)]):
            held.set()
            done.wait(60)

    other = threading.Thread(target=hold)
    other.start()
    try:
        assert held.wait(10)
        result = _derive(project, _spec("src:Two", {"1": ["3"]}))
    finally:
        done.set()
        other.join()
    assert (result["ok"], result["code"]) == (False, "file_busy"), result


def test_an_unreadable_library_table_is_refused_before_anything_is_written(project):
    rewrite_bytes(project / "sym-lib-table", lambda data: data + b"x")
    before = _files(project)
    result = _derive(project, _spec("src:Two", {"1": ["3"]}))
    assert (result["ok"], result["code"]) == (False, "lib_table_unparseable")
    assert _files(project) == before


def test_a_table_that_cannot_be_written_is_reported_and_the_same_call_repairs_it(project, monkeypatch):
    real = library_toolset._register_one
    held = {"status": "error", "reason": "held open"}
    monkeypatch.setattr(library_toolset, "_register_one", lambda folder, *a: held if folder == project else real(folder, *a))
    result = _derive(project, _spec("src:Two", {"1": ["3"]}))
    assert (result["ok"], result["code"], result["written"]) == (False, "library_not_registered", True), result
    assert "held open" in result["reason"] and _library(project).is_file()
    second = _derive(project, _spec("src:Two", {"1": ["3"]}))  # fails again, with the symbol already there
    assert (second["code"], second["written"]) == ("library_not_registered", False) and "was written" not in second["reason"], second
    monkeypatch.setattr(library_toolset, "_register_one", real)
    again = _derive(project, _spec("src:Two", {"1": ["3"]}))
    assert again["ok"] is True and again["written"] is False and again["registered"] is True
    assert symbol_libs.resolve_symbol_libraries(project / "demo.kicad_sch", ["derived_symbols:New"]).files["derived_symbols"] == _library(project)


def test_an_error_while_the_table_is_written_says_that_the_library_exists(project, monkeypatch):
    real = library_toolset._register_one

    def fail(folder, *a):
        if folder == project:
            raise write_layer.WriteLayerError("parse_check_failed", "no")
        return real(folder, *a)

    monkeypatch.setattr(library_toolset, "_register_one", fail)
    result = _derive(project, _spec("src:Two", {"1": ["3"]}))
    assert (result["ok"], result["code"], result["written"]) == (False, "library_not_registered", True), result
    assert "nothing was written" not in result["reason"] and _library(project).is_file()


def test_a_folder_that_cannot_be_made_is_a_refusal(project):
    (project / "lib").write_text("a file, not a folder", encoding="utf-8")
    before = _files(project)
    assert _derive(project, _spec("src:Two", {"1": ["3"]}))["code"] == "library_not_written"
    assert _files(project) == before


# --------------------------------------------------------------------------- the checks fire


def _break_pin(monkeypatch, change) -> None:
    real = symbol_derive._stacked

    def broken(like, number):
        pin = real(like, number)
        change(pin)
        return pin

    monkeypatch.setattr(symbol_derive, "_stacked", broken)


def _show(pin) -> None:
    pin.children[:] = [c for c in pin.children if c.is_atom or c.name != "hide"]


@pytest.mark.parametrize("change, check", [
    (_show, "drawing_unchanged"),
    (lambda pin: write_layer.set_number(pin.find("at"), 1, 0), "every_pin_on_its_net"),
    (lambda pin: write_layer.set_string(pin.find("number"), 0, "99"), "every_pin_on_its_net"),
    (lambda pin: write_layer.set_symbol(pin, 0, "unspecified"), "erc_unchanged"),
])
def test_a_wrong_pin_is_caught_by_kicad_and_nothing_is_written(project, monkeypatch, change, check):
    _break_pin(monkeypatch, change)
    before = _files(project)
    result = _derive(project, _spec("src:Alt", {"2": ["3"]}))
    assert (result["ok"], result["code"], result.get("check")) == (False, "write_not_verified", check), result
    assert _files(project) == before


def test_a_passive_pin_on_an_input_is_caught_by_the_erc_check(project, monkeypatch):
    _break_pin(monkeypatch, lambda pin: write_layer.set_symbol(pin, 0, "passive"))
    result = _derive(project, _spec("src:T_input", {"2": ["3"]}))
    assert (result["code"], result.get("check")) == ("write_not_verified", "erc_unchanged"), result


@pytest.mark.parametrize("change", [
    lambda symbol: write_layer.set_symbol(symbol.find("in_bom"), 0, "no"),
    lambda symbol: symbol.children.insert(1, parse_string(_field("Invented", "x"))),
])
def test_a_changed_flag_or_an_invented_field_is_caught(project, monkeypatch, change):
    real = symbol_derive._flattened

    def broken(*args):
        out = real(*args)
        change(out)
        return out

    monkeypatch.setattr(symbol_derive, "_flattened", broken)
    result = _derive(project, _spec("src:Two", {"1": ["3"]}))
    assert (result["code"], result.get("check")) == ("write_not_verified", "settings_kept"), result


def test_a_pin_the_netlist_leaves_out_is_no_success(project, monkeypatch):
    real = sheet_editing.nets_from
    monkeypatch.setattr(sheet_editing, "nets_from", lambda sheet: {n: nodes - {("X0", "2")} for n, nodes in real(sheet).items()})
    result = _derive(project, _spec("src:Two", {"1": ["3"]}))
    assert (result["code"], result.get("check")) == ("write_not_verified", "every_pin_on_its_net"), result


def test_a_library_the_erc_did_not_compare_with_is_no_success(project, monkeypatch):
    real = library_toolset._register_one
    monkeypatch.setattr(library_toolset, "_register_one", lambda folder, *a: real(folder, *a) if folder == project else {"status": "ok"})
    result = _derive(project, _spec("src:Two", {"1": ["3"]}))
    assert (result["code"], result.get("check")) == ("write_not_verified", "source_matches_library"), result


def test_a_wrong_flattening_is_caught_by_kicads_own(project, monkeypatch):
    real = symbol_derive._put_property

    def wrong(symbol, prop):
        write_layer.set_string(prop, 1, "wrong")
        real(symbol, prop)

    monkeypatch.setattr(symbol_derive, "_put_property", wrong)
    result = _derive(project, _spec("src:Leaf", {"1": ["3"]}))
    assert (result["code"], result.get("check")) == ("write_not_verified", "source_matches_library"), result
    assert not _library(project).exists()


def test_a_corrupted_write_is_refused_and_leaves_the_library_alone(project, monkeypatch):
    assert _derive(project, _spec("src:Two", {"1": ["3"]}, "First"))["ok"] is True
    before = _files(project)
    real = write_layer.save

    def corrupted(root, path, **kwargs):
        if Path(path) == _library(project):
            write_layer.set_string(root.find_children("symbol")[0].find("property"), 1, "BAD")  # a symbol that was there before
        return real(root, path, **kwargs)

    monkeypatch.setattr(write_layer, "save", corrupted)
    result = _derive(project, _spec("src:Two", {"2": ["3"]}, "Second"))
    assert (result["ok"], result["code"], result.get("check")) == (False, "write_not_verified", "reload"), result
    assert _files(project) == before


def test_a_refused_first_save_leaves_no_folder_behind(project, monkeypatch):
    real = write_layer.save

    def fail(root, path, **kwargs):
        if Path(path).name == "derived_symbols.kicad_sym" and Path(path).is_relative_to(project):
            raise write_layer.WriteLayerError("parse_check_failed", "no")
        return real(root, path, **kwargs)

    monkeypatch.setattr(write_layer, "save", fail)
    before = _files(project)
    assert _derive(project, _spec("src:Two", {"1": ["3"]}), library_dir="a/b")["code"] == "parse_check_failed"
    assert _files(project) == before


def test_a_library_changed_during_the_call_is_not_overwritten(project, monkeypatch):
    assert _derive(project, _spec("src:Two", {"1": ["3"]}, "First"))["ok"] is True
    real = symbol_derive._prove

    def prove(plans, scratch):
        real(plans, scratch)
        drift(_library(project))

    monkeypatch.setattr(symbol_derive, "_prove", prove)
    result = _derive(project, _spec("src:Two", {"2": ["3"]}, "Second"))
    assert (result["ok"], result["code"]) == (False, "drift_detected"), result
    assert "Second" not in _library(project).read_text(encoding="utf-8")


def test_a_failing_kicad_cli_is_no_success(project, monkeypatch):
    def fail(*_a, **_k):
        raise kicad_cli.KicadCliError("timed out")

    monkeypatch.setattr(kicad_cli, "run_erc", fail)
    before = _files(project)
    result = _derive(project, _spec("src:Two", {"1": ["3"]}))
    assert (result["ok"], result["code"]) == (False, "kicad_cli_failed")
    assert _files(project) == before


def test_the_source_library_is_read_from_the_projects_table_first(project):
    """A project library that shadows an installed nickname is the source, as for add_symbols."""
    shutil.copyfile(project / "src.kicad_sym", project / "Device.kicad_sym")
    assert _tools(library_toolset)["register_library_asset"](str(project), symbol_lib_path=str(project / "Device.kicad_sym"))["status"] == "ok"
    result = _derive(project, _spec("Device:Two", {"1": ["3"]}), dry_run=True)
    assert result["symbols"][0]["source_file"] == str(project / "Device.kicad_sym"), result
