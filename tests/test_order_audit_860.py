"""Audit 860: the Gerber package holds only what this export wrote, and the fab's limits are those of the board's class."""

from __future__ import annotations

import zipfile
from pathlib import Path

from kicad_tools.export.gerber import GerberExporter

from boardproof.toolsets import manufacturing as mf
from tests.test_fab_export import _project

FOREIGN = {"old-board-PTH.drl": "M48\n", "old-board-In1_Cu.g2": "%FSLAX46Y46*%\n", "notes.txt": "keep me\n"}


def test_files_already_in_the_gerber_folder_are_neither_zipped_nor_deleted(tmp_path):
    pcb = _project(tmp_path)
    folder = tmp_path / "out" / "gerbers"
    folder.mkdir(parents=True)
    for name, text in FOREIGN.items():
        (folder / name).write_text(text)
    result = mf.export_manufacturing_package(pcb, tmp_path / "out")
    assert result["status"] == "ok", result
    assert not set(FOREIGN) & set(zipfile.ZipFile(result["gerbers"]).namelist())
    assert {name: (folder / name).read_text() for name in FOREIGN} == FOREIGN
    assert sorted(p.name for p in folder.iterdir()) == sorted([*FOREIGN, "gerbers.zip"])
    [warning] = [w for w in result["warnings"] if "not part of this package" in w]
    assert all(name in warning for name in FOREIGN)


def test_a_failed_gerber_export_leaves_no_earlier_package_behind(tmp_path, monkeypatch):
    pcb = _project(tmp_path)
    first = mf.export_manufacturing_package(pcb, tmp_path / "out")
    assert Path(first["gerbers"]).is_file()

    def broken(*args, **kwargs):
        raise RuntimeError("no drill file")

    monkeypatch.setattr(GerberExporter, "export", broken)
    result = mf.export_manufacturing_package(pcb, tmp_path / "out")
    assert result["status"] == "partial" and result["gerbers"] is None
    assert not Path(first["gerbers"]).exists()
    assert list((tmp_path / "out" / "gerbers").iterdir()) == []
