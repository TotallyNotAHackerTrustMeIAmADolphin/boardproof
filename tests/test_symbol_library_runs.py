"""Issue 681: KiCad is asked once, not twice, about the same symbol library.

The write layer remembers a library that loaded, as it does for a sheet (``tests/test_load_check_memo.py``);
``lib_refresh._upgraded`` takes one ``sym upgrade`` both as the check and as the rewritten library; ``derive_symbols``
draws its proof library with one run. Every run counted here is a real one of kicad-cli.
"""

from __future__ import annotations

import os
import subprocess

import pytest
from kicad_tools.sexp import SExp, parse_string

from boardproof import kicad_cli, lib_refresh, symbol_derive
from boardproof import write_layer as wl
from boardproof.toolsets import library as library_toolset
from tests import test_derive_symbols as derive
from tests.test_replace_symbols import _tools

project = derive.project  # the fixture: a project with the small library ``src``


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture
def runs(monkeypatch) -> list[str]:
    """The first three words of each kicad-cli run."""
    seen: list[str] = []
    real = subprocess.run

    def counting(cmd, *args, **kwargs):
        seen.append(" ".join(str(c) for c in cmd[1:4]))
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", counting)
    return seen


def _symbols(*names: str) -> list[SExp]:
    return [parse_string(derive._symbol(n, derive._pin(str(i), "A", 2.54 * i, 0))) for i, n in enumerate(names, start=1)]


def _tree(*names: str) -> SExp:
    return lib_refresh._library_tree(_symbols(*names), 20231120)


def _broken(symbol: SExp) -> SExp:
    symbol.append(SExp.list("boardproof_marker", 1))
    return symbol


# --------------------------------------------------------------------------- the memo of the write layer


def test_a_library_that_loaded_is_not_checked_again_until_its_bytes_or_the_environment_change(tmp_path, runs, monkeypatch):
    """Mutant: ``sym`` left out of the remembered kinds; a key without the bytes or without the environment."""
    file, other = tmp_path / "a.kicad_sym", tmp_path / "b.kicad_sym"
    wl.save(_tree("A"), file)
    wl.save(_tree("A"), file)
    wl.save(_tree("A"), other)  # KiCad's answer does not depend on the name before the extension (measured)
    assert runs == ["sym upgrade --force"]
    wl.save(_tree("B"), file)
    assert len(runs) == 2
    monkeypatch.setenv("KICAD_TEST_MARKER", "other")
    wl.save(_tree("B"), file)
    assert len(runs) == 3


def test_a_library_that_does_not_load_is_refused_every_time(tmp_path, runs):
    """Mutant: remembering before the exit code is read."""
    file = tmp_path / "a.kicad_sym"
    wl.save(_tree("A"), file)
    before = file.read_bytes()
    for _ in range(2):
        with pytest.raises(wl.WriteLayerError) as raised:
            wl.save(lib_refresh._library_tree([_broken(_symbols("A")[0])], 20231120), file)
        assert raised.value.code == "parse_check_failed" and file.read_bytes() == before
    assert len(runs) == 3


def test_the_key_names_the_extension(tmp_path):
    """kicad-cli takes a symbol library by its extension: the bytes of a good one exit 4 as ``.lib`` (measured)."""
    cli = kicad_cli.find_kicad_cli()
    file = wl.save(_tree("A"), tmp_path / "a.kicad_sym")
    keys = [wl._load_check_key("sym", file, cli)]
    keys.append(wl._load_check_key("sym", file.rename(tmp_path / "a.lib"), cli))
    assert None not in keys and keys[0] != keys[1]


# --------------------------------------------------------------------------- one run for the check and the rewritten library


def test_the_rewritten_library_takes_one_run_and_that_run_is_the_check(tmp_path, runs):
    """The second call runs KiCad again although the load is remembered: it needs the rewritten file. Mutant: ``rewritten``
    returning on a remembered load gives the tree back in its old version."""
    for count in (1, 2):
        out = lib_refresh._upgraded(_symbols("A"), 20231120)
        assert len(runs) == count and lib_refresh._file_version(out) > 20231120
    wl.save(_tree("A"), tmp_path / "a.kicad_sym")  # the same bytes: KiCad loaded them above
    assert len(runs) == 2


def test_a_symbol_kicad_does_not_take_is_named_and_never_remembered(runs):
    """The planted fault, on a load asked for twice. Mutant: the exit code of the one run not looked at."""
    for count in (1, 2):
        why = lib_refresh._upgraded([_broken(_symbols("A")[0])], 20231120)
        assert isinstance(why, str) and "KiCad cannot load" in why and "exited 2" in why and len(runs) == count
    assert wl._load_check_memo_size() == 0


def test_a_run_that_does_not_end_is_no_answer_about_the_symbol(monkeypatch):
    def hangs(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 1)

    monkeypatch.setattr(wl.subprocess, "run", hangs)
    with pytest.raises(kicad_cli.KicadCliError, match="did not finish"):
        lib_refresh._upgraded(_symbols("A"), 20231120)


@pytest.mark.parametrize("leaves", [lambda file: None, lambda file: os.truncate(file, 0), os.unlink], ids=["untouched", "empty", "gone"])
def test_a_run_that_wrote_nothing_is_no_rewritten_library_and_not_remembered(monkeypatch, leaves):
    """Exit 0 alone would hand the caller its own file back as KiCad's. Mutants: the time stamp, the size, the absence not looked at."""
    def fake(cmd, **kwargs):
        leaves(cmd[-1])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(wl.subprocess, "run", fake)
    with pytest.raises(kicad_cli.KicadCliError, match="wrote no file"):
        lib_refresh._upgraded(_symbols("A"), 20231120)
    assert wl._load_check_memo_size() == 0


def test_only_a_symbol_library_is_rewritten():
    with pytest.raises(wl.WriteLayerError) as raised:
        wl.rewritten(parse_string("(kicad_sch (version 20250114))"), "a.kicad_sch")
    assert raised.value.code == "unsupported_file"


# --------------------------------------------------------------------------- the drawings of derive_symbols


def test_the_drawings_of_a_library_are_those_of_each_symbol_alone(tmp_path, runs):
    """The names share the start of their file names or hold every sign a new name may have. Two names that differ only in case would share a file on some
    systems and are drawn one by one."""
    for names, count in ((["A", "A_unit1", "A.1", "A+B-", "A."], 1), (["A", "a"], 2)):
        library = wl.save(_tree(*names), tmp_path / f"{len(names)}.kicad_sym")
        runs.clear()
        got = symbol_derive._library_drawings(library, names, tmp_path / f"all{len(names)}")
        assert runs == ["sym export svg"] * count
        assert got == {n: symbol_derive._drawings(library, n, tmp_path / f"one{len(names)}{i}") for i, n in enumerate(names)}
        assert len({tuple(d) for d in got.values()}) == len(names)


def test_a_symbol_without_a_drawing_is_refused(tmp_path):
    """kicad-cli can leave a symbol out of a whole library and still exit 0 (measured with ``{slash}`` in a name)."""
    library = wl.save(_tree("A", "B"), tmp_path / "l.kicad_sym")
    with pytest.raises(symbol_derive._Refused, match="no SVG of 'C'") as raised:
        symbol_derive._library_drawings(library, ["A", "C"], tmp_path / "out")
    assert raised.value.code == "write_not_verified"


def test_a_batch_is_drawn_with_one_run_per_source_symbol_and_one_for_the_new_ones(project, runs, monkeypatch):
    """Both extend or are ``src:Two``. The second call plants a visible pin on the second symbol only."""
    specs = [derive._spec("src:Two", {"2": ["3"]}, "First"), derive._spec("src:Leaf", {"2": ["4"]}, "Second")]
    runs.clear()
    assert derive._derive(project, *specs, dry_run=True)["ok"] is True
    assert runs.count("sym export svg") == 2
    derive._break_pin(monkeypatch, lambda pin: derive._show(pin) if pin.find("number").get_string(0) == "4" else None)
    result = derive._derive(project, *specs)
    assert (result["ok"], result.get("check")) == (False, "drawing_unchanged") and "'Second'" in result["reason"], result
    assert not derive._library(project).exists()


def test_two_libraries_with_a_symbol_of_one_name_keep_their_own_drawings(project):
    """Mutant: the source drawing remembered by the symbol's name without its library."""
    other = parse_string(derive._symbol("Two", derive._A, derive._B.replace("(length 1.27)", "(length 2.54)")))
    file = wl.save(lib_refresh._library_tree([other], 20231120), project / "oth.kicad_sym")
    assert _tools(library_toolset)["register_library_asset"](str(project), symbol_lib_path=str(file))["status"] == "ok"
    result = derive._derive(project, derive._spec("src:Two", {"2": ["3"]}, "First"), derive._spec("oth:Two", {"2": ["3"]}, "Second"), dry_run=True)
    assert result["ok"] is True, result
