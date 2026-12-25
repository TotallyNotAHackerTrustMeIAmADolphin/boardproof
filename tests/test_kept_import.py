"""``tests/_kept_import.py``: one build per key, a copy per call, and no stored folder for a test that patches (issue 678)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from boardproof import checkpoint, kicad_cli, schematic_import, write_layer
from tests import _kept_import, conftest


@pytest.fixture()
def build(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(_kept_import, "_store", {})
    runs: list[Path] = []

    def write(folder: Path) -> None:
        runs.append(folder)
        folder.mkdir()
        (folder / "a.txt").write_text(f"build {len(runs)}", encoding="utf-8")

    write.runs = runs
    return write


def test_one_build_serves_every_copy_and_a_changed_copy_does_not_reach_the_next(tmp_path: Path, build) -> None:
    _kept_import.copy_of("k", tmp_path / "one", build)
    (tmp_path / "one" / "a.txt").write_text("changed", encoding="utf-8")
    _kept_import.copy_of("k", tmp_path / "two", build)
    assert len(build.runs) == 1 and (tmp_path / "two" / "a.txt").read_text(encoding="utf-8") == "build 1"
    _kept_import.copy_of("other", tmp_path / "three", build)
    assert len(build.runs) == 2


@pytest.mark.parametrize("owner,name", [
    (schematic_import, "_silent_position_flag"), (kicad_cli, "run_drc"), (write_layer, "save"), (checkpoint, "mismatch"),
    (subprocess, "run"), (kicad_cli, "export_netlist"), (schematic_import, "_kicad_cli_export"),
], ids=lambda v: getattr(v, "__name__", v))
def test_a_patched_import_is_built_for_real_and_never_stored(tmp_path: Path, build, monkeypatch, owner, name) -> None:
    _kept_import.copy_of("k", tmp_path / "one", build)
    with monkeypatch.context() as patch:
        patch.setattr(owner, name, lambda *a, **k: None)
        _kept_import.copy_of("k", tmp_path / "two", build)
        _kept_import.copy_of("new", tmp_path / "three", build)
    assert build.runs[1:] == [tmp_path / "two", tmp_path / "three"]
    _kept_import.copy_of("new", tmp_path / "four", build)
    assert len(build.runs) == 4, "the build under the patch must not be stored"


def test_a_changed_kept_folder_fails_the_check_and_is_built_again(tmp_path: Path, build) -> None:
    _kept_import.copy_of("k", tmp_path / "one", build)
    _kept_import.check_handed_out()
    _kept_import.copy_of("k", tmp_path / "two", build)
    (build.runs[0] / "a.txt").write_text("changed", encoding="utf-8")
    with pytest.raises(AssertionError, match="changed a folder kept for other cases"):
        _kept_import.check_handed_out()
    _kept_import.copy_of("k", tmp_path / "three", build)
    assert len(build.runs) == 2 and (tmp_path / "three" / "a.txt").read_text(encoding="utf-8") == "build 2"


def test_every_case_runs_the_check_at_its_end(tmp_path: Path, build, request: pytest.FixtureRequest) -> None:
    """The autouse fixture of ``conftest.py`` is active here, and its end fails for a changed kept folder."""
    assert "_kept_folders_stay_as_built" in request.fixturenames
    fixture = conftest._kept_folders_stay_as_built.__wrapped__()
    next(fixture)
    _kept_import.copy_of("k", tmp_path / "one", build)
    (build.runs[0] / "a.txt").write_text("changed", encoding="utf-8")
    with pytest.raises(AssertionError, match="changed a folder kept for other cases"):
        next(fixture)


def test_another_kicad_cli_or_kicad_variable_is_another_build(tmp_path: Path, build, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, version in (("one", "10.0.8"), ("two", "10.0.9")):
        monkeypatch.setattr(_kept_import, "_kicad_cli", lambda version=version: ("kicad-cli", version))
        _kept_import.copy_of("k", tmp_path / name, build)
    monkeypatch.setenv("KICAD_KEPT_IMPORT_TEST", "x")
    _kept_import.copy_of("k", tmp_path / "three", build)
    assert len(build.runs) == 3


def test_the_digest_follows_a_changed_byte_and_a_new_name(tmp_path: Path) -> None:
    (tmp_path / "a").write_text("1", encoding="utf-8")
    seen = {_kept_import.digest(tmp_path)}
    (tmp_path / "a").write_text("2", encoding="utf-8")
    seen.add(_kept_import.digest(tmp_path))
    (tmp_path / "a").rename(tmp_path / "b")
    seen.add(_kept_import.digest(tmp_path))
    assert len(seen) == 3
