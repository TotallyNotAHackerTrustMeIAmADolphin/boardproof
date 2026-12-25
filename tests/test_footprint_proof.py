"""``footprint_proof``: a footprint file is named only when the library resolution is proven (GitHub issue 516)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from kicad_tools.sexp import parse_string

from boardproof import footprint_proof, kicad_cli, write_layer
from boardproof.ipc import discovery
from tests import test_replace_symbols_pads as pads
from tests._kicad_faults import rewrite_bytes
from tests.test_replace_symbols_pads import _entry, _raw, _table_text

config_home = pads.config_home  # the autouse fixture: a KiCad configuration of each test's own

FP = "mine:Part"


@pytest.fixture
def project(tmp_path) -> Path:
    """A project folder with ``mine.pretty/Part.kicad_mod``. Only the path of the footprint file matters here."""
    directory = tmp_path / "p"
    (directory / "mine.pretty").mkdir(parents=True)
    (directory / "mine.pretty" / "Part.kicad_mod").touch()
    return directory


def _resolve(project: Path, footprint: str = FP) -> Path:
    return footprint_proof.ProvenResolver(project).resolve(footprint)


def _refused(project: Path, footprint: str = FP) -> str:
    with pytest.raises(footprint_proof.Unproven) as caught:
        _resolve(project, footprint)
    return str(caught.value)


def _bind(project: Path, *entries: str) -> None:
    _raw(project / "fp-lib-table", _table_text(*entries))


MINE = _entry("mine", "${KIPRJMOD}/mine.pretty")


def test_a_project_entry_resolves(project):
    _bind(project, MINE)
    assert _resolve(project) == project / "mine.pretty" / "Part.kicad_mod"


def test_a_hidden_library_still_resolves(project):
    _bind(project, _entry("mine", "${KIPRJMOD}/mine.pretty", extra="(hidden)"))
    assert _resolve(project).name == "Part.kicad_mod"


def test_the_stock_table_resolves_a_stock_library(project):
    assert _resolve(project, "Resistor_SMD:R_0603_1608Metric").is_file()


def test_the_nested_template_table_of_a_new_installation_resolves(project, config_home):
    _raw(config_home / "fp-lib-table", _table_text(_entry("KiCad", "${KICAD10_TEMPLATE_DIR}/fp-lib-table", "Table")))
    assert _resolve(project, "Resistor_SMD:R_0603_1608Metric").is_file()


@pytest.mark.parametrize("entries, reason", [
    ([_entry("mine", "${KIPRJMOD}/mine.pretty", extra="(disabled)")], "disabled"),
    ([_entry("mine", "${KIPRJMOD}/mine.pretty", "Legacy")], "'Legacy'"),
    ([MINE, MINE], "declared 2 times"),
    ([MINE, _entry("x", "${KIPRJMOD}/x", extra="(novelty)")], "not a token KiCad knows"),
    ([MINE, _entry("x", "${KIPRJMOD}/x", extra='(name "mine")')], "repeated item"),
    ([MINE, "(include x)"], "not a token KiCad knows"),
    ([MINE, '(lib (name "x") (type "KiCad") (options "") (descr ""))'], "without a name, type or uri"),
    ([MINE, _entry("t", "${KIPRJMOD}/fp-lib-table", "Table")], "cycle"),
    ([MINE, _entry("t", "${KIPRJMOD}/gone", "Table")], "cannot be read"),
    ([MINE, _entry("t", "${KIPRJMOD}/gone", "Table", "(disabled)")], "disabled nested table"),
    ([_entry("mine", "${KIPRJMOD}/elsewhere.pretty")], "has no Part.kicad_mod"),
    ([_entry("mine", "$(NOT_SET_516)/mine.pretty")], "NOT_SET_516 is not set"),
    ([_entry("mine", "${KIPRJMOD}/${BROKEN/mine.pretty")], "not an absolute path"),
])
def test_a_project_table_that_proves_nothing_is_refused(project, entries, reason):
    _bind(project, *entries)
    assert reason in _refused(project), _refused(project)


def test_without_a_global_table_nothing_outside_the_project_table_is_proven(project, config_home):
    (config_home / "fp-lib-table").unlink()
    assert "no global library table" in _refused(project, "Resistor_SMD:R_0603_1608Metric")
    _bind(project, MINE)
    assert _resolve(project).is_file()  # the project table wins, so the global one is not consulted


def test_an_installed_library_no_table_declares_is_refused(project, config_home):
    _raw(config_home / "fp-lib-table", _table_text())
    assert "no library table declares" in _refused(project, "Resistor_SMD:R_0603_1608Metric")


@pytest.mark.parametrize("footprint", ["mine:../Part", "mine:", ":Part", "mine:sub/Part", "mine:sub\\Part", "mine:a:b", "mine:..", "mine:."])
def test_a_name_that_is_not_plain_is_refused_even_when_a_file_would_match(project, footprint):
    _bind(project, MINE)
    for file in ("Part", "mine.pretty/sub/Part", "mine.pretty/sub\\Part", "mine.pretty/a:b", "mine.pretty/...", "mine.pretty/..", "mine.pretty/"):
        target = project / f"{file}.kicad_mod"
        target.parent.mkdir(exist_ok=True)
        target.touch()
    assert "not a plain" in _refused(project, footprint)


def test_a_name_without_a_library_is_refused(project):
    assert "no library nickname" in _refused(project, "Part")


def test_a_path_variable_of_the_settings_is_used_and_a_conflict_is_refused(project, config_home, monkeypatch):
    _bind(project, _entry("mine", "${MYLIBS_516}/mine.pretty"))
    common = config_home / "kicad_common.json"
    common.write_text('{"environment": {"vars": {"MYLIBS_516": "%s"}}}' % project.as_posix(), encoding="utf-8")
    assert _resolve(project).is_file()
    monkeypatch.setenv("MYLIBS_516", str(project / "other"))
    assert "differs" in _refused(project)
    resolver = footprint_proof.ProvenResolver(project)  # before the damage: kicad-cli rewrites a broken settings file
    common.write_text("{", encoding="utf-8")
    with pytest.raises(footprint_proof.Unproven, match="cannot be read"):
        resolver.resolve(FP)


# --------------------------------------------------------------------------- delta review 1: only what KiCad has been shown to accept


def _row(extra: str = "", *, name: str = '(name "mine")', kind: str = '(type "KiCad")', uri: str = '(uri "${KIPRJMOD}/mine.pretty")',
         options: str = '(options "")', descr: str = '(descr "")') -> str:
    return f"(lib {name} {kind} {uri} {options} {descr} {extra})".replace("  ", " ").replace(" )", ")")


def _with_head(head: str, *rows: str) -> str:
    return "(fp_lib_table " + head + " " + " ".join(rows or (_row(),)) + ")"


V7 = "(version 7)"


@pytest.mark.parametrize("table", [
    _with_head(V7, _row(options='(options "a" "b")')),
    _with_head(V7, _row(options="(options)")),
    _with_head(V7, _row(options="(options (x))")),
    _with_head(V7, _row(descr="(descr)")),
    _with_head(V7, _row("(disabled yes)")),
    _with_head(V7, _row("(hidden yes)")),
    _with_head(V7, _row(), _row(name='(name "x")', options='(options "a" "b")')),
    _with_head(V7 + V7),
    _with_head("(version)"),
    _with_head("(version 7 8)"),
    "(fp_lib_table " + _row() + " (version 7))",
    "(fp_lib_table (version 7)\n# a comment\n " + _row() + ")",
    _with_head(V7) + "\n# a comment\n",
    "\ufeff" + _with_head(V7),
    _with_head(V7, _row(descr='(descr "a \\"b\\" c")')),
    _with_head(V7, _row(descr="(descr 'x y')")),
    _with_head("(version 7 )"),
    " " + _with_head(V7),
], ids=["options_two", "options_empty", "options_list", "descr_empty", "disabled_yes", "hidden_yes", "bad_item_elsewhere", "version_twice",
        "version_empty", "version_two", "version_after_lib", "comment", "trailing_comment", "bom", "escaped_quote", "single_quoted",
        "space_before_paren", "space_before_table"])
def test_a_table_kicad_rejects_proves_nothing(project, table):
    _raw(project / "fp-lib-table", table)
    assert "library table" in _refused(project)


def test_a_table_that_is_a_folder_proves_nothing(project):
    (project / "fp-lib-table").mkdir()
    assert "library table" in _refused(project, "Resistor_SMD:R_0603_1608Metric")


def test_another_major_version_of_kicad_is_unknown(project, monkeypatch):
    _bind(project, MINE)
    real = kicad_cli._run
    monkeypatch.setattr(kicad_cli, "_run", lambda args, **kw: SimpleNamespace(stdout="9.0.1\n") if args == ["version"] else real(args, **kw))
    with pytest.raises(footprint_proof.Unproven, match="KiCad 10"):
        _resolve(project)


def _text_variables(project: Path, value: object) -> None:
    write_layer.save_project({"text_variables": value}, project / "demo.kicad_pro")


@pytest.mark.parametrize("uri, variable", [
    ("${MYLIBS_516}/mine.pretty", "MYLIBS_516"),
    ("${KIPRJMOD}/mine.pretty", "KIPRJMOD"),
])
def test_a_project_text_variable_of_the_same_name_is_unknown(project, monkeypatch, uri, variable):
    """KiCad takes the project's text variable over the environment and over KIPRJMOD (measured)."""
    monkeypatch.setenv("MYLIBS_516", str(project))
    _bind(project, _entry("mine", uri))
    assert _resolve(project).is_file()
    _text_variables(project, {variable: str(project / "elsewhere")})
    assert "text variable" in _refused(project)


def test_a_text_variable_of_the_stock_folder_is_unknown(project):
    _text_variables(project, {"KICAD10_FOOTPRINT_DIR": str(project)})
    assert "text variable" in _refused(project, "Resistor_SMD:R_0603_1608Metric")


@pytest.mark.parametrize("content", ["{", "[]", '{"text_variables": []}'])
def test_a_project_file_that_cannot_be_read_is_unknown(project, content):
    _bind(project, MINE)
    write_layer.save_project({}, project / "demo.kicad_pro")
    rewrite_bytes(project / "demo.kicad_pro", lambda _old: content.encode("utf-8"))  # a broken project file
    assert "demo.kicad_pro" in _refused(project)


@pytest.mark.parametrize("name, value", [("MYLIBS_516", ""), ("KICAD10_FOOTPRINT_DIR", ""), ("KIPRJMOD", "/somewhere/else")])
def test_an_environment_value_kicad_has_not_been_shown_to_take_is_unknown(project, monkeypatch, name, value):
    _bind(project, _entry("mine", "${%s}/mine.pretty" % name))
    monkeypatch.setenv(name, value)
    footprint = FP
    if name == "KICAD10_FOOTPRINT_DIR":  # empty must not fall through to the stock folder
        footprint = "Resistor_SMD:R_0603_1608Metric"
    reason = _refused(project, footprint)
    assert name in reason and ("empty" in reason or name == "KIPRJMOD"), reason


def test_a_version_kicad_cli_does_not_print_is_unknown(project, monkeypatch):
    monkeypatch.setattr(kicad_cli, "_run", lambda args, **kw: SimpleNamespace(stdout="nightly\n"))
    with pytest.raises(footprint_proof.Unproven, match="cannot be read"):
        footprint_proof.ProvenResolver(project)


def test_without_a_configuration_folder_it_is_unknown(project, monkeypatch):
    monkeypatch.delenv("KICAD_CONFIG_HOME")
    monkeypatch.setattr(discovery, "_config_root", lambda: None)
    with pytest.raises(footprint_proof.Unproven, match="configuration folder"):
        footprint_proof.ProvenResolver(project)


def test_a_relative_uri_is_not_read_from_the_current_directory(project, monkeypatch):
    monkeypatch.chdir(project)
    _bind(project, _entry("mine", "mine.pretty"))
    assert "not an absolute path" in _refused(project)


def test_a_setting_that_is_not_text_is_unknown(project, config_home):
    _bind(project, _entry("mine", "${MYLIBS_516}/mine.pretty"))
    resolver = footprint_proof.ProvenResolver(project)  # before the write: kicad-cli may rewrite its settings file
    (config_home / "kicad_common.json").write_text('{"environment": {"vars": {"MYLIBS_516": 5}}}', encoding="utf-8")
    with pytest.raises(footprint_proof.Unproven, match="not text"):
        resolver.resolve(FP)


# --------------------------------------------------------------------------- delta review 2: the path text and the filesystem must agree


def _part(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "Part.kicad_mod").touch()


def test_dot_dot_after_a_link_is_not_followed_through_the_link(project, tmp_path):
    """KiCad collapses ``link/..`` in the text (measured); the filesystem follows the link first."""
    (tmp_path / "out" / "deep").mkdir(parents=True)
    _part(tmp_path / "out" / "mine.pretty")
    (project / "link").symlink_to(tmp_path / "out" / "deep")
    _bind(project, _entry("mine", "${KIPRJMOD}/link/../mine.pretty"))
    assert "goes up from a link" in _refused(project)


@pytest.mark.parametrize("uri", ["${KIPRJMOD}/../libs/mine.pretty", "${KIPRJMOD}/nowhere/../../libs/mine.pretty"])
def test_dot_dot_that_reads_the_same_either_way_resolves_as_kicad_collapses_it(project, uri):
    _part(project.parent / "libs" / "mine.pretty")
    _bind(project, _entry("mine", uri))
    assert _resolve(project) == project.parent / "libs" / "mine.pretty" / "Part.kicad_mod"


def test_a_nested_table_behind_a_link_and_dot_dot_is_unknown(project, tmp_path):
    (tmp_path / "out" / "deep").mkdir(parents=True)
    (project / "link").symlink_to(tmp_path / "out" / "deep")
    _raw(project / "nested-table", _table_text(MINE))
    _raw(tmp_path / "out" / "nested-table", _table_text(MINE))
    _bind(project, _entry("more", "${KIPRJMOD}/link/../nested-table", "Table"))
    assert "goes up from a link" in _refused(project)


def test_a_configuration_folder_behind_a_link_and_dot_dot_is_unknown(project, tmp_path, config_home, monkeypatch):
    home = config_home.parent
    (tmp_path / "out" / "deep").mkdir(parents=True)
    (tmp_path / "out" / home.name / config_home.name).mkdir(parents=True)
    _raw(tmp_path / "out" / home.name / config_home.name / "fp-lib-table", _table_text())  # what following the link would read
    (tmp_path / "link").symlink_to(tmp_path / "out" / "deep")
    monkeypatch.setenv("KICAD_CONFIG_HOME", f"{tmp_path}/link/../{home.name}")
    assert "goes up from a link" in _refused(project, "Resistor_SMD:R_0603_1608Metric")
    monkeypatch.chdir(tmp_path)  # kicad-cli creates the folder where it runs
    monkeypatch.setenv("KICAD_CONFIG_HOME", "relative-home")
    assert "absolute" in _refused(project, "Resistor_SMD:R_0603_1608Metric")


@pytest.mark.parametrize("uri", ["${KIPRJMOD}\\mine.pretty", "${KIPRJMOD}/mine.pretty ", " ${KIPRJMOD}/mine.pretty"])
def test_a_uri_kicad_reads_otherwise_is_unknown(project, uri):
    for name in ("p\\mine.pretty", "p/mine.pretty "):  # folders the literal text would find
        _part(project.parent / name)
    _bind(project, _entry("mine", uri))
    assert "uri" in _refused(project)


@pytest.fixture
def linked(tmp_path) -> tuple[Path, Path]:
    """A project folder ``real/p`` and a link ``p`` to it, each parent with its own ``libs``."""
    real = tmp_path / "real" / "p"
    real.mkdir(parents=True)
    (tmp_path / "p").symlink_to(real)
    for parent in (tmp_path, tmp_path / "real"):
        _part(parent / "libs" / "mine.pretty")
    _part(real / "mine.pretty")
    (real / "demo.kicad_sch").touch()
    return real, tmp_path / "p" / "demo.kicad_sch"


def test_a_project_reached_through_a_link_is_unknown_where_the_two_paths_differ(linked):
    """Opened by the link KiCad reads the link's parent, opened by the real path the target's (measured)."""
    real, spelled = linked
    _bind(real, _entry("mine", "${KIPRJMOD}/../libs/mine.pretty"))
    with pytest.raises(footprint_proof.Unproven, match="goes up from a link"):
        footprint_proof.ProvenResolver(real, [spelled]).resolve(FP)


def test_a_project_reached_through_a_link_resolves_what_both_paths_agree_on(linked):
    real, spelled = linked
    _bind(real, _entry("mine", "${KIPRJMOD}/mine.pretty"))
    found = footprint_proof.ProvenResolver(real, [spelled]).resolve(FP)
    assert found.resolve() == (real / "mine.pretty" / "Part.kicad_mod").resolve()


def test_a_sheet_that_is_a_link_out_of_the_project_folder_is_unknown(project, tmp_path):
    _bind(project, MINE)
    (tmp_path / "elsewhere.kicad_sch").touch()
    (project / "child.kicad_sch").symlink_to(tmp_path / "elsewhere.kicad_sch")
    assert footprint_proof.ProvenResolver(project, [project / "child.kicad_sch"]).resolve(FP)  # spelled inside the project
    with pytest.raises(footprint_proof.Unproven, match="outside"):
        footprint_proof.ProvenResolver(tmp_path / "other-folder", [project / "child.kicad_sch"])


def test_a_kicad_cli_that_is_a_link_to_another_installation_proves_no_stock_folder(project, tmp_path, monkeypatch):
    real = kicad_cli.find_kicad_cli()
    (tmp_path / "shim" / "bin").mkdir(parents=True)
    (tmp_path / "shim" / "share" / "kicad" / "footprints" / "Resistor_SMD.pretty").mkdir(parents=True)
    (tmp_path / "shim" / "share" / "kicad" / "footprints" / "Resistor_SMD.pretty" / "R_0603_1608Metric.kicad_mod").touch()
    (tmp_path / "shim" / "bin" / "kicad-cli").symlink_to(real)
    monkeypatch.setenv("KICAD_CLI_PATH", str(tmp_path / "shim" / "bin" / "kicad-cli"))
    assert "kicad-cli" in _refused(project, "Resistor_SMD:R_0603_1608Metric")


# every row and table shape the resolver accepts, so that the oracle below proves each one


def _oracle_rows(project: Path) -> dict[str, str]:
    lib = "${KIPRJMOD}/mine.pretty"

    def q(nick: str, uri: str = lib, rest: str = '(options "") (descr "")') -> str:
        return f'(lib (name "{nick}") (type "KiCad") (uri "{uri}") {rest})'

    return {
        "plain": q("plain"),
        "nooptions": q("nooptions", rest='(descr "")'),
        "nodescr": q("nodescr", rest='(options "")'),
        "neither": q("neither", rest=""),
        "filled": q("filled", rest='(options "a b") (descr "two\nlines \u00e4 (x) #y ;z")'),
        "bare": f"(lib (name bare) (type KiCad) (uri {lib}) (options x) (descr y))",
        "typefirst": f'(lib (type "KiCad") (name "typefirst") (uri "{lib}"))',
        "urifirst": f'(lib (descr "") (uri "{lib}") (options "") (type "KiCad") (name "urifirst"))',
        "hiddenlast": q("hiddenlast", rest="(hidden)"),
        "hiddenfirst": f'(lib (hidden) (name "hiddenfirst") (type "KiCad") (uri "{lib}"))',
        "tight": f'(lib (name "tight")(type "KiCad")(uri "{lib}")(options "")(descr ""))',
        "with space": q("with space"),
        "paren": q("paren", "$(KIPRJMOD)/mine.pretty"),
        "slash": q("slash", lib + "/"),
        "doubled": q("doubled", "${KIPRJMOD}//./mine.pretty"),
        "up": q("up", "${KIPRJMOD}/../p/mine.pretty"),
        "gone": q("gone", "${KIPRJMOD}/nowhere/../mine.pretty"),
        "absolute": q("absolute", f"{project.as_posix()}/mine.pretty"),
        "envvar": q("envvar", "${ENV_516}/mine.pretty"),
        "setting": q("setting", "${SET_516}/mine.pretty"),
    }


@pytest.mark.parametrize("head, gap", [("(version 7)", " "), ("", ""), ('(version "7")', "\r\n\t"), ("(version x)", "\v\f")],
                         ids=["plain", "no_version", "quoted_version", "word_version"])
def test_every_shape_accepted_here_is_loaded_by_kicad(project, config_home, monkeypatch, head, gap):
    """The oracle: kicad-cli's DRC says whether it has each library of a board's footprints."""
    rows = _oracle_rows(project)
    monkeypatch.setenv("ENV_516", str(project))
    (config_home / "kicad_common.json").write_text(json.dumps({"environment": {"vars": {"SET_516": str(project)}}}), encoding="utf-8")
    pad = '(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu"))'
    write_layer.save(parse_string(f'(footprint "Part" (version 20240108) (generator "test") (layer "F.Cu") {pad})'),
                     project / "mine.pretty" / "Part.kicad_mod")
    _raw(project / "nested-table", _table_text(_entry("nested", "${KIPRJMOD}/mine.pretty")))
    nicks = [*rows, "nested"]
    footprints = "".join(f'(footprint "{nick}:Part" (layer "F.Cu") (at {100 + 5 * i} 100) {pad})' for i, nick in enumerate(nicks))
    write_layer.save(parse_string('(kicad_pcb (version 20240108) (generator "test") (general (thickness 1.6)) (layers (0 "F.Cu" signal) '
                                  f'(31 "B.Cu" signal)) {footprints})'), project / "b.kicad_pcb")
    table = gap.join(["(fp_lib_table", head, *rows.values(), _entry("more", "${KIPRJMOD}/nested-table", "Table"), ")"])
    _raw(project / "fp-lib-table", table)
    kicad_cli._run(["pcb", "drc", "--format", "json", "--severity-all", "-o", str(project / "drc.json"), str(project / "b.kicad_pcb")])
    unknown_to_kicad = [v["description"] for v in json.loads((project / "drc.json").read_text(encoding="utf-8"))["violations"]
                        if v["type"] == "lib_footprint_issues"]
    assert unknown_to_kicad == []
    for nick in nicks:
        assert _resolve(project, f"{nick}:Part").name == "Part.kicad_mod", nick


def test_a_sheet_path_that_goes_up_from_a_link_is_unknown(project, tmp_path):
    (tmp_path / "out" / "deep").mkdir(parents=True)
    (project / "link").symlink_to(tmp_path / "out" / "deep")
    with pytest.raises(footprint_proof.Unproven, match="goes up from a link"):
        footprint_proof.ProvenResolver(project, [f"{project}/link/../demo.kicad_sch"])
