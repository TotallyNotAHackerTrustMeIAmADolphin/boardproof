"""The test-side netlist memo (issue 451, item 3): a hit equals a real export apart from the date
line, and every input change, a sheet outside the root's folder and the kill switch miss."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest

from boardproof import kicad_cli
from boardproof import schematic_import as si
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
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path / "cfg"))
    assert memo.key_for(a, tmp_path / "a.net", "kicad_cli") != before


def test_a_time_limit_probe_is_not_memoised(tmp_path, fresh_memo, monkeypatch):
    kicad_cli.export_netlist(_copy(tmp_path / "a"), tmp_path / "a.net", timeout=300)
    monkeypatch.setattr(kicad_cli, "_TIMEOUT_SECONDS", 1)
    assert memo.key_for(_copy(tmp_path / "b"), tmp_path / "b.net", "kicad_cli") is None
    assert fresh_memo["bypassed"] == 1 and fresh_memo["hits"] == 0
