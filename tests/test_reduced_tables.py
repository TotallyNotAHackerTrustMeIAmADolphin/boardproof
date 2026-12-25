"""DRC and ERC get a configuration with only the libraries the files name (issue 651): the findings stay those of the
user's own tables, the user's folder is only read, and any doubt means the user's own configuration."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from boardproof import kicad_cli, project_rename, reduced_tables, verify_board, write_layer
from boardproof.footprint_proof import Unproven
from tests.test_replace_symbols_pads import _entry, _raw

FIXTURES = Path(__file__).parent / "fixtures"
FP = "${KICAD10_FOOTPRINT_DIR}"
SYM = "${KICAD10_SYMBOL_DIR}"
# Resistor_SMD points at another library, so that KiCad does not find the part there.
FOOTPRINTS = [_entry("LED_THT", f"{FP}/LED_THT.pretty"), _entry("Resistor_SMD", f"{FP}/Battery.pretty"),
              _entry("Buzzer_Beeper", f"{FP}/Buzzer_Beeper.pretty")]
SYMBOLS = [_entry("Device", f"{SYM}/power.kicad_sym"), _entry("power", f"{SYM}/power.kicad_sym"),
           _entry("Battery_Management", f"{SYM}/Battery_Management.kicad_sym")]


def _table(folder: Path, kind: str, *entries: str) -> None:
    _raw(folder / f"{kind}-lib-table", f"({kind}_lib_table (version 7) " + " ".join(entries) + ")")


@pytest.fixture
def config(tmp_path, monkeypatch) -> Path:
    """The user's configuration folder: three libraries of each kind, one of them named by no file."""
    folder = tmp_path / "user" / "10.0"
    folder.mkdir(parents=True)
    (folder / "kicad_common.json").write_text("{}", encoding="utf-8")
    _table(folder, "fp", *FOOTPRINTS)
    _table(folder, "sym", *SYMBOLS)
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(folder.parent))
    return folder


@pytest.fixture
def led(tmp_path) -> Path:
    (tmp_path / "p").mkdir()
    for file in FIXTURES.glob("simple_led.kicad_*"):
        shutil.copyfile(file, tmp_path / "p" / file.name)
    return tmp_path / "p" / "simple_led.kicad_pcb"


def _findings(report: dict) -> list[str]:
    """Without the item uuids: KiCad makes up a new one on every run for a pad that has none in the file."""
    lists = [report.get("violations", []), report.get("schematic_parity", []), *(s["violations"] for s in report.get("sheets", []))]
    return sorted(re.sub(r'"uuid": "[^"]*"', "", json.dumps(finding, sort_keys=True)) for found in lists for finding in found)


def _configured(monkeypatch, run) -> dict:
    def refuse(*_a, **_k):
        raise Unproven("switched off")

    with monkeypatch.context() as patch:
        patch.setattr(reduced_tables, "prepare", refuse)
        return run()


def _names(reduced: reduced_tables.Reduced, kind: str) -> list[str]:
    return re.findall(r'\(name "([^"]*)"', reduced.tables[f"{kind}-lib-table"].decode())


def test_the_findings_are_those_of_the_users_tables_and_the_users_folder_is_only_read(config, led, monkeypatch):
    kicad_cli.run_erc(led.with_suffix(".kicad_sch"))  # KiCad fills in its own settings files on a first run
    before = {path: path.read_bytes() for path in config.rglob("*") if path.is_file()}
    runs = [lambda: kicad_cli.run_drc(led, schematic_parity=True), lambda: kicad_cli.run_erc(led.with_suffix(".kicad_sch"))]
    reduced = [run() for run in runs]
    assert {path: path.read_bytes() for path in config.rglob("*") if path.is_file()} == before
    assert [r["library_tables"] for r in reduced] == [
        {"used": "reduced", "kept": "2 of 3 footprint libraries, 2 of 3 symbol libraries"}] * 2
    full = [_configured(monkeypatch, run) for run in runs]
    assert [r["library_tables"] for r in full] == [{"used": "configured", "reason": "switched off"}] * 2
    assert [_findings(r) for r in reduced] == [_findings(r) for r in full]
    # the libraries are still asked: Device lacks the parts, which is not the same as a missing library
    assert "not found in symbol library 'Device'" in "".join(_findings(reduced[1]))


def test_a_footprint_library_named_by_a_text_variable_gets_the_users_tables(config, led):
    """No library id in the sheet names Buzzer_Beeper, but KiCad looks it up: the finding that it is missing must not stand."""
    sheet = led.with_suffix(".kicad_sch")
    root = write_layer.load(sheet)
    fields = {"Value": "Buzzer_Beeper", "Footprint": "${VALUE}:Buzzer_12x9.5RM7.6"}
    for field in next(iter(root.find_children("symbol"))).find_children("property"):
        if field.get_string(0) in fields:
            write_layer.set_string(field, 1, fields[field.get_string(0)])
    write_layer.save(root, sheet)
    report = kicad_cli.run_erc(sheet)
    assert report["library_tables"] == {
        "used": "configured", "reason": "a finding names a library that was left out: buzzer_beeper"}
    assert "'Buzzer_Beeper'" not in "".join(_findings(report))


def test_rows_keep_their_text_and_order_and_unsure_ones_stay(config, led, tmp_path):
    nested = tmp_path / "more-table"
    shutil.copyfile(config / "fp-lib-table", nested)
    _raw(nested, "(fp_lib_table " + " ".join([
        _entry("resistor_smd", "/other", extra="(disabled)"), _entry("Unnamed", "/u"), _entry("With space", "/w"), _entry("Symbol", "/s"),
        _entry("Package", "${KICAD10_3RD_PARTY}/footprints/a/b.pretty")]) + ")")
    _table(config, "fp", _entry("LED_THT", "/first"), _entry("more", nested.as_posix(), "Table"),
           '(lib (name LED_THT)(type "KiCad")(uri "${MY}/second")(options "a=b")(descr "d")(hidden))')
    reduced = reduced_tables.prepare(led, tmp_path / "config", sheets=False)
    assert _names(reduced, "fp") == ["LED_THT", "resistor_smd", "With space", "Symbol", "Package", "LED_THT"]
    text = reduced.tables["fp-lib-table"].decode()
    assert '(uri "/other") (options "") (descr "") (disabled))' in text
    assert '(name "LED_THT") (type "KiCad") (uri "${MY}/second") (options "a=b") (descr "d") (hidden))' in text
    assert reduced.dropped == {"unnamed", "device", "power", "battery_management"}  # a DRC without parity reads no sheet
    assert (reduced.folder / "kicad_common.json").read_bytes() == (config / "kicad_common.json").read_bytes()


@pytest.mark.parametrize("change, reason", [
    (lambda c, p: _table(c, "fp", *FOOTPRINTS, "(include x)"), "not a token KiCad knows"),
    (lambda c, p: _table(c, "fp", *FOOTPRINTS, _entry("n", "${UNKNOWN}/t", "Table")), "UNKNOWN is not set"),
    (lambda c, p: _table(c, "fp", *FOOTPRINTS, _entry("n", "/t", "Table", "(disabled)")), "disabled nested table"),
    (lambda c, p: _table(c, "fp", *FOOTPRINTS, _entry("n", (c / "fp-lib-table").as_posix(), "Table")), "named twice"),
    (lambda c, p: _table(c, "sym", *SYMBOLS, _entry("n", "${KICAD_CONFIG_HOME}/x")), "KICAD_CONFIG_HOME"),
    (lambda c, p: [(c / f"{k}-lib-table").unlink() for k in ("fp", "sym")], "could be left out"),
    (lambda c, p: (c / "kicad_common.json").unlink(), "no kicad_common.json"),
    (lambda c, p: (c / "kicad.json").write_text('{"libraries": {"overrides": {"/t": {"a": {}}}}}'), "single libraries"),
    (lambda c, p: (c / "kicad.json").write_text("{"), "Expecting"),
    (lambda c, p: (c / "big").write_bytes(b"0" * 20_000_001), "too large"),
], ids=["grammar", "variable", "nested-disabled", "cycle", "own-home", "no-tables", "first-run", "override", "settings", "size"])
def test_any_doubt_about_the_configuration_uses_the_users_own(config, led, monkeypatch, change, reason):
    change(config, led)
    homes = []

    def run(args, timeout=None, *, config_home=None):
        homes.append(config_home)
        Path(args[args.index("-o") + 1]).write_text('{"violations": []}', encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(reduced_tables._Tables, "_version", lambda _self: "10.0.9")
    monkeypatch.setattr(kicad_cli, "_run", run)
    tables = kicad_cli.run_drc(led)["library_tables"]
    assert homes == [None] and tables["used"] == "configured" and reason in tables["reason"], tables


def _file_reads(monkeypatch, name: str, change) -> None:
    """Every read of the bytes of a file called ``name`` gives ``change(its bytes)``."""
    real = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda path: change(real(path)) if path.name == name else real(path))


def _project_table(p: Path, nested: str) -> None:
    """The project's table names only a second table, which holds ``nested``."""
    _raw(p.parent / "more-table", f"(fp_lib_table {nested})")
    _table(p.parent, "fp", _entry("more", "${KIPRJMOD}/more-table", "Table"))


def _setting(config: Path, name: str, value: str) -> None:
    (config / "kicad_common.json").write_text(json.dumps({"environment": {"vars": {name: value}}}), encoding="utf-8")


OWN_HOME = b" ${KICAD_CONFIG_HOME} "


@pytest.mark.parametrize("change, reason", [
    # its parts take their base symbols from other libraries, which no sheet names
    (lambda c, p, m: _table(c, "sym", _entry("Device", "/x.kicad_httplib", "HTTP"), *SYMBOLS[1:]), "type 'HTTP'"),
    (lambda c, p, m: _table(c, "sym", _entry("Device", "/x.kicad_dbl", "Database"), *SYMBOLS[1:]), "type 'Database'"),
    (lambda c, p, m: _table(p.parent, "sym", _entry("Parts", "/x.kicad_httplib", "HTTP")), "type 'HTTP'"),
    (lambda c, p, m: _project_table(p, _entry("Resistor_SMD", "${KICAD_CONFIG_HOME}/R.pretty")), "KICAD_CONFIG_HOME"),
    (lambda c, p, m: _project_table(p, "(include x)"), "not a token KiCad knows"),
    (lambda c, p, m: _table(p.parent, "fp", _entry("more", "${KIPRJMOD}/gone", "Table")), "is not a file"),
    (lambda c, p, m: _table(c, "fp", *FOOTPRINTS, '(lib (name x)(type "KiCad")(uri /a"b))'), "with a quote"),
    (lambda c, p, m: _table(c, "fp", *FOOTPRINTS, '(lib (name x)(name y)(type "KiCad")(uri "/a"))'), "repeated item"),
    (lambda c, p, m: _table(c, "fp", *FOOTPRINTS, '(lib (name x)(type "KiCad"))'), "without a name, type or uri"),
    (lambda c, p, m: _file_reads(m, p.name, lambda raw: raw + OWN_HOME), "KICAD_CONFIG_HOME"),
    (lambda c, p, m: _file_reads(m, "simple_led.kicad_sch", lambda raw: raw + OWN_HOME), "KICAD_CONFIG_HOME"),
    (lambda c, p, m: _file_reads(m, "simple_led.kicad_pro", lambda raw: raw + OWN_HOME), "KICAD_CONFIG_HOME"),
    (lambda c, p, m: _file_reads(m, "kicad_common.json", lambda raw: raw + OWN_HOME), "KICAD_CONFIG_HOME"),
    (lambda c, p, m: m.setenv("MY_LIBRARIES", "$kicad_config_home/${SUB}"), "MY_LIBRARIES"),
    (lambda c, p, m: m.setenv("MY_LIBRARIES", "%KICAD_CONFIG_HOME%"), "MY_LIBRARIES"),
    # KiCad expands a value again, so only a plain variable with a plain value is known to give the same path
    (lambda c, p, m: (m.setenv("MINE", "${A}_HOME}"), _project_table(p, _entry("R", "${MINE}/R.pretty"))), "MINE holds a '$' or '%'"),
    (lambda c, p, m: (m.setenv("KICAD9_X", "$B"), _project_table(p, _entry("R", "${KICAD10_X}/R.pretty"))), "KICAD9_X holds a '$' or '%'"),
    (lambda c, p, m: (_setting(c, "MINE", "/plain"), m.setenv("MINE", "${A}_HOME}"),
                      _project_table(p, _entry("R", "${MINE}/R.pretty"))), "MINE holds a '$' or '%'"),
    (lambda c, p, m: (_setting(c, "MINE", "${A}_HOME}"), _project_table(p, _entry("R", "${MINE}/R.pretty"))), "MINE holds a '$' or '%'"),
    (lambda c, p, m: _project_table(p, _entry("R", "${A${B}}/R.pretty")), "only plain variables"),
    (lambda c, p, m: _table(c, "fp", *FOOTPRINTS[1:], _entry("LED_THT", "$MINE/R.pretty")), "only plain variables"),
    (lambda c, p, m: (m.setattr(reduced_tables._Tables, "_text_variables", lambda _self: {"MINE"}),
                      _project_table(p, _entry("R", "${MINE}/R.pretty"))), "text variable"),
    (lambda c, p, m: _file_reads(m, "simple_led.kicad_pro", lambda _raw: b'{"schematic": {"top_level_sheets": [{}, {}]}}'),
     "more than one top-level sheet"),
    (lambda c, p, m: p.with_suffix(".kicad_sch").rename(p.with_suffix(".sch")), "old format"),
    (lambda c, p, m: m.setattr(reduced_tables._Tables, "_version", lambda _self: "10.1.0"), "KiCad 10.1 have not been measured"),
], ids=lambda value: "change" if callable(value) else "reason")
def test_any_doubt_about_the_files_is_refused(config, led, monkeypatch, tmp_path, change, reason):
    monkeypatch.setattr(reduced_tables._Tables, "_version", lambda _self: "10.0.9")
    reduced_tables.prepare(led, tmp_path / "before", sheets=True)
    change(config, led, monkeypatch)
    with pytest.raises(Exception, match=re.escape(reason)):
        reduced_tables.prepare(led, tmp_path / "config", sheets=True)


def test_only_boards_and_sheets_are_prepared(config, led, tmp_path):
    with pytest.raises(Unproven, match="neither a .kicad_pcb nor a .kicad_sch"):
        reduced_tables.prepare(led.with_suffix(".kicad_pro"), tmp_path / "config", sheets=False)


def test_a_run_that_does_not_list_every_severity_gets_the_users_tables(config, led):
    assert kicad_cli.run_erc(led.with_suffix(".kicad_sch"), severity_all=False)["library_tables"]["used"] == "configured"


def test_a_doubtful_report_is_never_returned_for_a_repeat_that_failed(config, led, monkeypatch):
    def run(args, timeout=None, *, config_home=None):
        if config_home is not None:
            (config_home / "10.1").mkdir()  # KiCad set up a folder of another version: it did not read the reduced tables
            Path(args[args.index("-o") + 1]).write_text('{"sheets": []}', encoding="utf-8")
        return subprocess.CompletedProcess(args, 0 if config_home else 3, "", "cannot load")

    monkeypatch.setattr(reduced_tables._Tables, "_version", lambda _self: "10.0.9")
    monkeypatch.setattr(kicad_cli, "_run", run)
    with pytest.raises(kicad_cli.KicadCliError, match="did not produce a report"):
        kicad_cli.run_erc(led.with_suffix(".kicad_sch"))


def test_a_rename_does_not_compare_the_library_tables():
    reports = [{"violations": [], "library_tables": {"used": used}} for used in ("reduced", "configured")]
    assert list(project_rename._findings(reports[0])) == list(project_rename._findings(reports[1]))


def _tree(monkeypatch, tmp_path, texts: dict[str, bytes]) -> Path:
    for name in texts:
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).touch()
    monkeypatch.setattr(reduced_tables, "_raw", lambda path: texts[path.relative_to(tmp_path).as_posix()])
    return tmp_path / "a.kicad_sch"


def test_every_sheet_below_the_root_is_read(monkeypatch, tmp_path):
    root = _tree(monkeypatch, tmp_path, {
        "a.kicad_sch": b'(lib_id "One:R") (sheet (at 1 1) (property "Sheetfile" "sub/b.kicad_sch"))',
        "sub/b.kicad_sch": b'(sheet (property "Sheet file" "c.kicad_sch")) (sheet_instances)',
        "sub/c.kicad_sch": b'(lib_id "Deep.Lib-2:R")',
    })
    assert reduced_tables._sheet_names(root) == {b"one", b"deep.lib-2"}


@pytest.mark.parametrize("text", [
    b"(sheet (at 1 1))", b'(sheet (property Sheetfile "b.kicad_sch"))', b'(sheet (property "Sheetfile" "gone.kicad_sch"))',
    b'(sheet (property "Sheetfile" "${X}.kicad_sch"))', b'(sheet (property "Sheetfile" "b.sch"))', b'(lib_id "\\x44evice:R")',
])
def test_a_sheet_that_cannot_be_followed_is_refused(monkeypatch, tmp_path, text):
    with pytest.raises(Unproven):
        reduced_tables._sheet_names(_tree(monkeypatch, tmp_path, {"a.kicad_sch": text, "b.kicad_sch": b"", "b.sch": b""}))


def test_tables_kicad_changed_repeat_a_saving_run_from_the_same_board(config, led, monkeypatch):
    """KiCad adds the libraries of new packages to the tables it is given; that run is not used, nor the board it saved."""
    seen, original = [], led.read_bytes()

    def run(args, timeout=None, *, config_home=None):
        seen.append((config_home is not None, led.read_bytes() == original))
        if config_home is not None:
            _raw(config_home / "10.0" / "fp-lib-table", "(fp_lib_table)")
            led.write_bytes(b"saved")
        Path(args[args.index("-o") + 1]).write_text('{"violations": []}', encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(reduced_tables._Tables, "_version", lambda _self: "10.0.9")
    monkeypatch.setattr(kicad_cli, "_run", run)
    report = kicad_cli.refill_and_save(led, compare_only=True)
    assert seen == [(True, True), (False, True)]
    assert report["library_tables"]["reason"] == "KiCad changed the library tables during the run"


def test_the_gate_names_the_tables_of_each_run():
    progress = verify_board._Progress(None)
    progress.timed("DRC", lambda: {"library_tables": {"used": "reduced", "kept": "1 of 2 footprint libraries"}})()
    assert progress.record["runs"][0]["library_tables"] == {"used": "reduced", "kept": "1 of 2 footprint libraries"}


def test_every_drc_and_erc_goes_through_the_one_place():
    """kicad_tools starts its own kicad-cli for an ERC, with every installed library."""
    source = Path(kicad_cli.__file__).parent
    direct = re.compile(r"(?<!kicad_cli)\.run_erc\((?!\))|[\"'](?:pcb|sch)[\"'],\s*[\"'](?:drc|erc)[\"']")
    found = {path.name for path in source.rglob("*.py") if direct.search(path.read_text(encoding="utf-8"))}
    assert found <= {"kicad_cli.py"}
