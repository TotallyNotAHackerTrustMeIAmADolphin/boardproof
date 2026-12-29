"""The test-side netlist memo (issue 451, item 3): a hit equals a real export apart from the date
line, and every input change, a sheet outside the root's folder and the kill switch miss."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest

from boardproof import kicad_cli
from boardproof import schematic_import as si
from boardproof import write_layer
from tests import _netlist_memo as memo

FIXTURE = Path(__file__).parent / "fixtures" / "simple_led.kicad_sch"

def _copy(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    return Path(shutil.copy(FIXTURE, folder / FIXTURE.name))


def _no_date(text: str) -> str:
    return re.sub(r'\(date "[^"]*"\)', "", text, count=1)


@pytest.fixture
def fresh_memo(monkeypatch):
    monkeypatch.setattr(memo, "_cache", {})
    monkeypatch.setattr(memo, "stats", {"hits": 0, "misses": 0, "bypassed": 0})
    monkeypatch.delenv(memo.ENV_OFF, raising=False)
    return memo.stats


def test_the_memo_is_installed():
    assert kicad_cli.export_netlist is memo.export_netlist
    assert si._kicad_cli_export is memo.si_export


def test_a_hit_equals_a_real_export_but_for_the_date(tmp_path, fresh_memo):
    kicad_cli.export_netlist(_copy(tmp_path / "a"), tmp_path / "a.net")
    second = _copy(tmp_path / "b")
    hit = kicad_cli.export_netlist(second, tmp_path / "b.net").read_text(encoding="utf-8")
    assert fresh_memo == {"hits": 1, "misses": 1, "bypassed": 0}
    real = memo._REAL_EXPORT(second, tmp_path / "real.net").read_text(encoding="utf-8")
    assert _no_date(hit) == _no_date(real)
    assert str(second).replace("\\", "\\\\") in hit


def test_a_hit_is_not_seen_by_a_spy_on_the_codes_own_text_writes(tmp_path, fresh_memo, monkeypatch):
    """With the real call kicad-cli writes the netlist, so a test that records ``Path.write_text`` must not
    see a hit either, or it fails or passes by what ran before it in the same worker (issue 583)."""
    kicad_cli.export_netlist(_copy(tmp_path / "a"), tmp_path / "a.net")
    second, seen, real = _copy(tmp_path / "b"), [], Path.write_text
    monkeypatch.setattr(Path, "write_text", lambda self, *a, **k: (seen.append(self), real(self, *a, **k))[1])
    kicad_cli.export_netlist(second, tmp_path / "b.net")
    assert fresh_memo["hits"] == 1 and (tmp_path / "b.net").is_file()
    assert seen == []


def test_schematic_import_export_hits_too(tmp_path, fresh_memo):
    si._kicad_cli_export(_copy(tmp_path / "a"), tmp_path / "a.net")
    si._kicad_cli_export(_copy(tmp_path / "b"), tmp_path / "b.net")
    assert fresh_memo["hits"] == 1 and (tmp_path / "b.net").is_file()


def test_a_changed_sheet_byte_misses(tmp_path, fresh_memo):
    kicad_cli.export_netlist(_copy(tmp_path / "a"), tmp_path / "a.net")
    other = _copy(tmp_path / "b")
    other.write_bytes(other.read_bytes() + b"\n")
    kicad_cli.export_netlist(other, tmp_path / "b.net")
    assert fresh_memo["hits"] == 0 and fresh_memo["misses"] == 2


def test_another_file_in_the_folder_misses(tmp_path, fresh_memo):
    kicad_cli.export_netlist(_copy(tmp_path / "a"), tmp_path / "a.net")
    other = _copy(tmp_path / "b")
    (other.parent / "notes.txt").write_text("any file under the root's folder counts", encoding="utf-8")
    kicad_cli.export_netlist(other, tmp_path / "b.net")
    assert fresh_memo["hits"] == 0


def test_a_different_argv_misses(tmp_path, fresh_memo):
    a = _copy(tmp_path / "a")
    kicad_cli.export_netlist(a, tmp_path / "a.net")
    assert memo.key_for(a, tmp_path / "x.net", "kicad_cli") != memo.key_for(a, tmp_path / "x.net", "schematic_import")
    renamed = tmp_path / "b" / "other_name.kicad_sch"
    renamed.parent.mkdir()
    shutil.copy(FIXTURE, renamed)
    assert memo.key_for(renamed, tmp_path / "x.net", "kicad_cli") != memo.key_for(a, tmp_path / "x.net", "kicad_cli")


def test_a_sheet_outside_the_root_folder_is_not_memoised(kicad_demo, tmp_path, fresh_memo):
    root = kicad_demo("complex_hierarchy") / "complex_hierarchy.kicad_sch"
    assert memo.key_for(root, tmp_path / "o.net", "kicad_cli") is not None
    tree = write_layer.load(root)
    sheet = next(n for n in tree.iter_all() if n.name == "sheet")
    prop = next(p for p in sheet.find_all("property") if p.get_string(0) == "Sheetfile")
    shutil.copy(root.parent / prop.get_string(1), root.parent.parent / "outside.kicad_sch")
    write_layer.set_string(prop, 1, "../outside.kicad_sch")
    write_layer.save(tree, root)
    assert memo.key_for(root, tmp_path / "o.net", "kicad_cli") is None


def test_the_kill_switch_turns_it_off(tmp_path, fresh_memo, monkeypatch):
    monkeypatch.setenv(memo.ENV_OFF, "1")
    kicad_cli.export_netlist(_copy(tmp_path / "a"), tmp_path / "a.net")
    kicad_cli.export_netlist(_copy(tmp_path / "b"), tmp_path / "b.net")
    assert fresh_memo == {"hits": 0, "misses": 0, "bypassed": 2}


@pytest.mark.no_netlist_memo
def test_the_marker_turns_it_off(tmp_path, fresh_memo):
    assert memo.key_for(_copy(tmp_path / "a"), tmp_path / "a.net", "kicad_cli") is None


def test_a_patched_seam_below_turns_it_off(tmp_path, fresh_memo, monkeypatch):
    a = _copy(tmp_path / "a")
    assert memo.key_for(a, tmp_path / "a.net", "kicad_cli") is not None
    monkeypatch.setattr(kicad_cli, "_run", lambda *a, **k: None)
    assert memo.key_for(a, tmp_path / "a.net", "kicad_cli") is None


@pytest.mark.parametrize("name", ["find_kicad_cli", "ensure_kicad_cli_on_path"])
def test_a_patched_cli_finder_turns_it_off_before_it_is_called(tmp_path, fresh_memo, monkeypatch, name):
    calls = []
    monkeypatch.setattr(kicad_cli, name, lambda: calls.append(name) or Path("fake-kicad-cli"))
    assert memo.key_for(_copy(tmp_path / "a"), tmp_path / "a.net", "schematic_import") is None
    assert memo.key_for(_copy(tmp_path / "b"), tmp_path / "b.net", "kicad_cli") is None
    assert calls == []


def test_kicad_environment_is_in_the_key(tmp_path, fresh_memo, monkeypatch):
    a = _copy(tmp_path / "a")
    before = memo.key_for(a, tmp_path / "a.net", "kicad_cli")
    monkeypatch.setenv("KICAD_SOMETHING", str(tmp_path / "cfg"))
    after = memo.key_for(a, tmp_path / "a.net", "kicad_cli")
    assert before is not None and after is not None and after != before


def test_a_time_limit_probe_is_not_memoised(tmp_path, fresh_memo, monkeypatch):
    kicad_cli.export_netlist(_copy(tmp_path / "a"), tmp_path / "a.net", timeout=300)
    monkeypatch.setattr(kicad_cli, "_TIMEOUT_SECONDS", 1)
    assert memo.key_for(_copy(tmp_path / "b"), tmp_path / "b.net", "kicad_cli") is None
    assert fresh_memo["bypassed"] == 1 and fresh_memo["hits"] == 0


def test_a_spy_on_any_global_under_the_export_sees_every_call(tmp_path, fresh_memo, monkeypatch):
    calls = []
    real = kicad_cli._project_locks_present
    monkeypatch.setattr(kicad_cli, "_project_locks_present", lambda args: calls.append(1) or real(args))
    kicad_cli.export_netlist(_copy(tmp_path / "a"), tmp_path / "a.net")
    kicad_cli.export_netlist(_copy(tmp_path / "b"), tmp_path / "b.net")
    assert len(calls) == 2 and fresh_memo["hits"] == 0


def test_a_spy_on_a_kicad_lock_global_sees_every_call(tmp_path, fresh_memo, monkeypatch):
    from boardproof import kicad_lock

    calls = []
    real = kicad_lock._project_locks_in
    monkeypatch.setattr(kicad_lock, "_project_locks_in", lambda d: calls.append(1) or real(d))
    kicad_cli.export_netlist(_copy(tmp_path / "a"), tmp_path / "a.net")
    kicad_cli.export_netlist(_copy(tmp_path / "b"), tmp_path / "b.net")
    assert len(calls) >= 2 and fresh_memo["hits"] == 0


def test_a_spy_on_subprocess_run_sees_every_export(tmp_path, fresh_memo, monkeypatch):
    import subprocess

    exports = []
    real = subprocess.run

    def spy(args, *a, **k):
        if "netlist" in args:
            exports.append(1)
        return real(args, *a, **k)

    monkeypatch.setattr(subprocess, "run", spy)
    kicad_cli.export_netlist(_copy(tmp_path / "a"), tmp_path / "a.net")
    kicad_cli.export_netlist(_copy(tmp_path / "b"), tmp_path / "b.net")
    assert len(exports) == 2 and fresh_memo["hits"] == 0


# --- what kicad-cli reads outside the root's folder (issue 774, the two probes of issue 756) ---

LIB_ROW = '(lib (name "{}") (type "{}") (uri "{}") (options "") (descr ""))'


def _table(path: Path, *rows: str) -> None:
    data = ("(sym_lib_table\n\t(version 7)\n" + "".join(f"\t{r}\n" for r in rows) + ")\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    write_layer.save_bytes(data, path, verify=lambda temp: write_layer.same_bytes(temp, data))


def _project(folder: Path, *rows: str) -> Path:
    """A copy of the fixture with a project file (without one kicad-cli reads no project table) and its table."""
    sch = _copy(folder)
    shutil.copy(FIXTURE.parent / "krt_stress_congestion.kicad_pro", sch.with_suffix(".kicad_pro"))
    _table(folder / "sym-lib-table", *rows)
    return sch


def _equals_a_real_export(sch: Path, out: Path) -> str:
    text = kicad_cli.export_netlist(sch, out).read_text(encoding="utf-8")
    assert _no_date(text) == _no_date(memo._REAL_EXPORT(sch, out.with_suffix(".real")).read_text(encoding="utf-8"))
    return text


def test_a_library_outside_the_root_folder_does_not_reach_the_netlist(tmp_path, fresh_memo):
    """Probe (a) of issue 756: the project table names a library outside the folder, there or not there."""
    row = LIB_ROW.format("Device", "KiCad", "${KIPRJMOD}/../shared/Device.kicad_sym")
    with_lib = _project(tmp_path / "x" / "a", row)
    (tmp_path / "x" / "shared").mkdir()
    shutil.copy(FIXTURE, tmp_path / "x" / "shared" / "Device.kicad_sym")
    first = _equals_a_real_export(with_lib, tmp_path / "a.net")
    assert "${KIPRJMOD}/../shared/Device.kicad_sym" in first
    _equals_a_real_export(_project(tmp_path / "y" / "a", row), tmp_path / "b.net")
    assert fresh_memo["hits"] == 1


def _own_config(tmp_path: Path, monkeypatch, *rows: str) -> Path:
    """A config folder of the test's own, set up by kicad-cli, with this global table."""
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path / "cfg"))
    memo._REAL_EXPORT(_copy(tmp_path / "setup"), tmp_path / "setup.net")
    table = tmp_path / "cfg" / "10.0" / "sym-lib-table"
    _table(table, *rows)
    return table


def test_a_changed_global_library_table_misses(tmp_path, fresh_memo, monkeypatch):
    """Probe (b) of issue 756: the global table changes inside the same KICAD_CONFIG_HOME."""
    table = _own_config(tmp_path, monkeypatch, LIB_ROW.format("Device", "KiCad", "${KIPRJMOD}/first.kicad_sym"))
    sch = _copy(tmp_path / "a")
    assert "first.kicad_sym" in _equals_a_real_export(sch, tmp_path / "a.net")
    _table(table, LIB_ROW.format("Device", "KiCad", "${KIPRJMOD}/other.kicad_sym"))
    assert "other.kicad_sym" in _equals_a_real_export(sch, tmp_path / "b.net")


def test_a_hit_with_a_nested_global_table(tmp_path, fresh_memo, monkeypatch):
    """KiCad 10's global table can be one row of type Table: still memoised, and the nested bytes are in the key."""
    nested = tmp_path / "stock" / "sym-lib-table"
    _table(nested, LIB_ROW.format("Device", "KiCad", "${KIPRJMOD}/first.kicad_sym"))
    outer = tmp_path / "outer" / "sym-lib-table"
    _table(outer, LIB_ROW.format("inner", "Table", nested.as_posix()))  # two levels: the walk goes on
    _own_config(tmp_path, monkeypatch, LIB_ROW.format("KiCad", "Table", outer.as_posix()))
    assert "first.kicad_sym" in _equals_a_real_export(_copy(tmp_path / "a"), tmp_path / "a.net")
    _equals_a_real_export(_copy(tmp_path / "b"), tmp_path / "b.net")
    assert fresh_memo["hits"] == 1
    _table(nested, LIB_ROW.format("Device", "KiCad", "${KIPRJMOD}/other.kicad_sym"))
    assert "other.kicad_sym" in _equals_a_real_export(_copy(tmp_path / "c"), tmp_path / "c.net")
    _table(nested, LIB_ROW.format("Device", "Database", "${KIPRJMOD}/parts.kicad_dbl"))
    assert memo.key_for(_copy(tmp_path / "e"), tmp_path / "e.net", "kicad_cli") is None  # a type not proven
    nested.unlink()
    assert memo.key_for(_copy(tmp_path / "d"), tmp_path / "d.net", "kicad_cli") is None  # a row that leads nowhere


def test_a_nested_project_table_is_followed(tmp_path, fresh_memo):
    """A row of type Table can name a table outside the folder, which the netlist then follows."""
    nested = LIB_ROW.format("more", "Table", "${KIPRJMOD}/../shared/sym-lib-table")
    for side in ("x", "y"):
        _table(tmp_path / side / "shared" / "sym-lib-table", LIB_ROW.format("Device", "KiCad", f"${{KIPRJMOD}}/{side}.kicad_sym"))
    assert "x.kicad_sym" in _equals_a_real_export(_project(tmp_path / "x" / "a", nested), tmp_path / "a.net")
    assert "y.kicad_sym" in _equals_a_real_export(_project(tmp_path / "y" / "a", nested), tmp_path / "b.net")
    assert fresh_memo["hits"] == 0


def test_a_config_folder_that_is_not_set_up_is_not_memoised(tmp_path, fresh_memo, monkeypatch):
    monkeypatch.setattr(memo, "_versions", {})  # the version is asked for in this test, whatever ran before
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path / "cfg"))
    assert memo.key_for(_copy(tmp_path / "a"), tmp_path / "a.net", "kicad_cli") is None
