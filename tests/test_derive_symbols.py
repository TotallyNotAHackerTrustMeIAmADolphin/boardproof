"""derive_symbols: library symbols with extra hidden stacked pins (GitHub issue 515), with real kicad-cli.

The source symbols are KiCad's own and a small library ``src`` built here through the write layer. What the tool
claims is read back from the raw library file and from kicad-cli's netlist of a sheet that places the result.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp, parse_string

from boardproof import kicad_cli, symbol_derive, symbol_libs, write_layer
from boardproof.toolsets import library as library_toolset
from boardproof.toolsets import project as project_toolset
from tests import test_replace_symbols_pads as pads
from tests._kicad_faults import drift, rewrite_bytes
from tests.test_replace_symbols import _tools

_need_kicad_cli, config_home = pads.base._need_kicad_cli, pads.config_home

MOSFET = "Transistor_FET:BSC040N10NS5"  # extends Q_NMOS_SSSGD_AvalancheRated: S 1 (2 and 3 hidden on it), G 4, D 5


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
def project(tmp_path) -> Path:
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    assert made["status"] == "created", made
    folder = tmp_path / "proj"
    write_layer.save(parse_string('(kicad_symbol_lib (version 20231120) (generator "test") ' + " ".join(_SOURCES) + ")"), folder / "src.kicad_sym")
    assert _tools(library_toolset)["register_library_asset"](str(folder), symbol_lib_path=str(folder / "src.kicad_sym"))["status"] == "ok"
    return folder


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


# --------------------------------------------------------------------------- what is derived


@pytest.mark.parametrize("footprint, status", [(pads.R0603, "mismatch")])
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


def test_the_name_of_an_installed_library_is_refused(project):
    """A project library named Device would hide KiCad's Device from every sheet of the project. This test's KiCad
    configuration has no global symbol table, so only the installed files tell."""
    before = _files(project)
    result = _derive(project, _spec("Device:R", {"1": ["3"]}), library_name="Device")
    assert (result["ok"], result["code"]) == (False, "library_name_taken"), result
    assert _files(project) == before


def _table(path: Path, name: str, uri: str, lib_type: str = "KiCad") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    row = library_toolset._make_lib_entry(name, uri, lib_type=lib_type)
    assert library_toolset._write_table(library_toolset._read_table(path, "sym"), row) == []
    return path


@pytest.mark.parametrize("where, uri", [
    ("project", "${NOT_SET}/sym-lib-table"),
])
def test_a_table_that_cannot_be_resolved_leaves_the_name_unproven(project, config_home, where, uri):
    """An unset variable, a missing table, a table that nests itself."""
    outer = (project if where == "project" else config_home) / "sym-lib-table"
    _table(outer, "nest", uri or str(outer), "Table")
    before = _files(project)
    result = _derive(project, _spec("src:Two", {"1": ["3"]}))
    assert (result["ok"], result["code"]) == (False, "library_name_unproven"), result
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
