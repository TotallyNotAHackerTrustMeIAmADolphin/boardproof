"""Issue 401: a kicad-cli killed on a timeout leaves no project lock it created."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from boardproof import kicad_cli


def _project(tmp_path: Path) -> tuple[Path, Path]:
    fixtures = Path(__file__).parent / "fixtures"
    for ext in ("kicad_pro", "kicad_pcb"):
        shutil.copy(fixtures / f"simple_led.{ext}", tmp_path / f"simple_led.{ext}")
    return tmp_path / "simple_led.kicad_pcb", tmp_path / "~simple_led.kicad_pro.lck"


def _fake_cli(monkeypatch, *, creates: Path | None, times_out: bool, returncode: int = 0) -> None:
    monkeypatch.setattr(kicad_cli, "find_kicad_cli", lambda: Path("kicad-cli"))

    def run(cmd, **kwargs):
        if creates is not None:
            creates.write_text('{"hostname":"h","username":"u"}', encoding="utf-8")
        if times_out:
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        return subprocess.CompletedProcess(cmd, returncode, "", "")

    monkeypatch.setattr(kicad_cli.subprocess, "run", run)


def test_timeout_removes_project_lock_created_during_run(tmp_path, monkeypatch):
    pcb, lock = _project(tmp_path)
    _fake_cli(monkeypatch, creates=lock, times_out=True)
    with pytest.raises(kicad_cli.KicadCliError, match="timed out"):
        kicad_cli._run(["pcb", "drc", str(pcb)], timeout=1)
    assert not lock.exists()


def test_timeout_keeps_project_lock_that_existed_before(tmp_path, monkeypatch):
    pcb, lock = _project(tmp_path)
    lock.write_text('{"hostname":"gui","username":"human"}', encoding="utf-8")
    _fake_cli(monkeypatch, creates=None, times_out=True)
    with pytest.raises(kicad_cli.KicadCliError, match="timed out"):
        kicad_cli._run(["pcb", "drc", str(pcb)], timeout=1)
    assert lock.read_text(encoding="utf-8") == '{"hostname":"gui","username":"human"}'


def test_normal_exit_touches_no_lock(tmp_path, monkeypatch):
    pcb, lock = _project(tmp_path)
    _fake_cli(monkeypatch, creates=lock, times_out=False)
    kicad_cli._run(["pcb", "drc", str(pcb)], timeout=1)
    assert lock.exists()


def test_timeout_keeps_a_lock_it_cannot_delete(tmp_path, monkeypatch):
    pcb, lock = _project(tmp_path)
    _fake_cli(monkeypatch, creates=lock, times_out=True)

    def refuse(self, *args, **kwargs):
        raise OSError("in use")

    monkeypatch.setattr(Path, "unlink", refuse)
    with pytest.raises(kicad_cli.KicadCliError, match="timed out") as err:
        kicad_cli._run(["pcb", "drc", str(pcb)], timeout=1)
    assert lock.exists()
    assert lock.name not in str(err.value)


def test_failed_exit_touches_no_lock(tmp_path, monkeypatch):
    pcb, lock = _project(tmp_path)
    _fake_cli(monkeypatch, creates=lock, times_out=False, returncode=5)
    assert kicad_cli._run(["pcb", "drc", str(pcb)], timeout=1).returncode == 5
    assert lock.exists()
