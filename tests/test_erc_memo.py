"""The test-side ERC memo (part of issue 650): a hit equals a real ``run_erc`` apart from the date
line, callers cannot mutate the cached report, and every input change, escaping sheet, kill switch,
marker, or patched seam misses or bypasses."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from boardproof import kicad_cli, write_layer
from tests import _erc_memo as memo

FIXTURE = Path(__file__).parent / "fixtures" / "simple_led.kicad_sch"


def _copy(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    return Path(shutil.copy(FIXTURE, folder / FIXTURE.name))


def _no_date(report: dict) -> dict:
    return {k: v for k, v in report.items() if k != "date"}


@pytest.fixture
def fresh_memo(monkeypatch):
    monkeypatch.setattr(memo, "_cache", {})
    monkeypatch.setattr(memo, "stats", {"hits": 0, "misses": 0, "bypassed": 0})
    monkeypatch.delenv(memo.ENV_OFF, raising=False)
    return memo.stats


def test_the_erc_memo_is_installed():
    assert kicad_cli.run_erc is memo.run_erc


def test_a_hit_equals_a_real_erc_but_for_the_date(tmp_path, fresh_memo):
    first = kicad_cli.run_erc(_copy(tmp_path / "a"))
    second_path = _copy(tmp_path / "b")
    hit = kicad_cli.run_erc(second_path)
    assert fresh_memo == {"hits": 1, "misses": 1, "bypassed": 0}
    real = memo._REAL_RUN_ERC(second_path)
    assert _no_date(hit) == _no_date(real)
    assert _no_date(first) == _no_date(real)


def test_mutating_returned_report_does_not_corrupt_cache(tmp_path, fresh_memo):
    first = kicad_cli.run_erc(_copy(tmp_path / "a"))
    first["sheets"].clear()
    first["source"] = "corrupted"
    second = kicad_cli.run_erc(_copy(tmp_path / "b"))
    assert fresh_memo["hits"] == 1
    assert second["source"] == FIXTURE.name
    assert len(second["sheets"]) == 1


def test_a_changed_sheet_byte_misses(tmp_path, fresh_memo):
    kicad_cli.run_erc(_copy(tmp_path / "a"))
    other = _copy(tmp_path / "b")
    other.write_bytes(other.read_bytes() + b"\n")
    kicad_cli.run_erc(other)
    assert fresh_memo == {"hits": 0, "misses": 2, "bypassed": 0}


def test_another_file_in_the_folder_misses(tmp_path, fresh_memo):
    kicad_cli.run_erc(_copy(tmp_path / "a"))
    other = _copy(tmp_path / "b")
    (other.parent / "notes.txt").write_text("any file under the root's folder counts", encoding="utf-8")
    kicad_cli.run_erc(other)
    assert fresh_memo["hits"] == 0 and fresh_memo["misses"] == 2


def test_different_severity_all_or_filename_misses(tmp_path, fresh_memo):
    a = _copy(tmp_path / "a")
    assert memo.key_for(a, severity_all=True) != memo.key_for(a, severity_all=False)
    renamed = tmp_path / "b" / "other_name.kicad_sch"
    renamed.parent.mkdir()
    shutil.copy(FIXTURE, renamed)
    assert memo.key_for(renamed) != memo.key_for(a)


def test_a_sheet_outside_the_root_folder_is_not_memoised(kicad_demo, tmp_path, fresh_memo):
    root = kicad_demo("complex_hierarchy") / "complex_hierarchy.kicad_sch"
    assert memo.key_for(root) is not None
    tree = write_layer.load(root)
    sheet = next(n for n in tree.iter_all() if n.name == "sheet")
    prop = next(p for p in sheet.find_all("property") if p.get_string(0) == "Sheetfile")
    shutil.copy(root.parent / prop.get_string(1), root.parent.parent / "outside.kicad_sch")
    write_layer.set_string(prop, 1, "../outside.kicad_sch")
    write_layer.save(tree, root)
    assert memo.key_for(root) is None


def test_the_kill_switch_turns_it_off(tmp_path, fresh_memo, monkeypatch):
    monkeypatch.setenv(memo.ENV_OFF, "1")
    kicad_cli.run_erc(_copy(tmp_path / "a"))
    kicad_cli.run_erc(_copy(tmp_path / "b"))
    assert fresh_memo == {"hits": 0, "misses": 0, "bypassed": 2}


@pytest.mark.no_erc_memo
def test_the_marker_turns_it_off(tmp_path, fresh_memo):
    assert memo.key_for(_copy(tmp_path / "a")) is None


def test_a_patched_seam_below_turns_it_off(tmp_path, fresh_memo, monkeypatch):
    a = _copy(tmp_path / "a")
    assert memo.key_for(a) is not None
    monkeypatch.setattr(kicad_cli, "_run_report", lambda *args, **kwargs: None)
    assert memo.key_for(a) is None


def test_a_patched_cli_finder_turns_it_off(tmp_path, fresh_memo, monkeypatch):
    calls = []
    monkeypatch.setattr(kicad_cli, "find_kicad_cli", lambda: calls.append(1) or Path("fake-kicad-cli"))
    assert memo.key_for(_copy(tmp_path / "a")) is None
    assert calls == []


def test_a_patched_reduced_tables_seam_turns_it_off(tmp_path, fresh_memo, monkeypatch):
    from boardproof import reduced_tables

    a = _copy(tmp_path / "a")
    assert memo.key_for(a) is not None
    monkeypatch.setattr(reduced_tables, "prepare", lambda *args, **kwargs: None)
    assert memo.key_for(a) is None


def test_a_patched_subprocess_run_turns_it_off(tmp_path, fresh_memo, monkeypatch):
    import subprocess

    a = _copy(tmp_path / "a")
    assert memo.key_for(a) is not None
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: None)
    assert memo.key_for(a) is None


def test_exceptions_are_not_cached(tmp_path, fresh_memo, monkeypatch):
    calls = []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise kicad_cli.KicadCliError("boom")
        return {"source": FIXTURE.name, "sheets": []}

    monkeypatch.setattr(memo, "_REAL_RUN_ERC", flaky)
    a = _copy(tmp_path / "a")
    with pytest.raises(kicad_cli.KicadCliError, match="boom"):
        kicad_cli.run_erc(a)
    assert kicad_cli.run_erc(a)["source"] == FIXTURE.name
    assert len(calls) == 2


def test_mutating_cache_hit_does_not_corrupt_subsequent_hits(tmp_path, fresh_memo):
    kicad_cli.run_erc(_copy(tmp_path / "a"))
    hit1 = kicad_cli.run_erc(_copy(tmp_path / "b"))
    hit1["sheets"].clear()
    hit1["source"] = "corrupted"
    hit2 = kicad_cli.run_erc(_copy(tmp_path / "c"))
    assert fresh_memo["hits"] == 2
    assert hit2["source"] == FIXTURE.name
    assert len(hit2["sheets"]) == 1


def test_sheetfile_with_path_variable_is_not_memoised(tmp_path, fresh_memo):
    sch = _copy(tmp_path / "a")
    sch.write_text(
        sch.read_text(encoding="utf-8") + '\n(property "Sheetfile" "${KIPRJMOD}/../outside.kicad_sch")\n',
        encoding="utf-8",
    )
    assert memo.key_for(sch) is None


def test_config_home_env_changes_the_key(tmp_path, fresh_memo, monkeypatch):
    a = _copy(tmp_path / "a")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg1"))
    k1 = memo.key_for(a)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg2"))
    k2 = memo.key_for(a)
    assert k1 is not None and k2 is not None and k1 != k2
