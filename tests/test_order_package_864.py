"""The order package (ticket 864): Eurocircuits tables, artwork without a reference, tables of an earlier export."""

from __future__ import annotations

import csv
from pathlib import Path

from kicad_tools.sexp import SExp

from boardproof import write_layer
from boardproof.toolsets import manufacturing as mf
from tests.test_fab_export import _project


def _footprint(pcb: Path, *children: SExp) -> None:
    root = write_layer.load(pcb)
    root.append(SExp.list("footprint", "test:x", SExp.list("layer", "F.Cu"), SExp.list("at", 110.0, 110.0), *children))
    write_layer.save(root, pcb)


def test_eurocircuits_gets_a_parts_list_and_a_placement_file_in_plain_columns(tmp_path: Path) -> None:
    got = mf.export_manufacturing_package(_project(tmp_path), tmp_path / "out", manufacturer="eurocircuits")
    assert got["status"] == "ok", got.get("errors")
    for key, name in (("bom", "Reference"), ("placement", "Ref")):
        with open(got[key], newline="", encoding="utf-8") as fh:
            rows = list(csv.reader(fh))
        assert name in rows[0] and len(rows) > 1
    assert any("eurocircuits" in w and "plain columns" in w for w in got["warnings"])


def test_artwork_without_a_reference_is_left_out_and_a_part_without_one_is_named(tmp_path: Path) -> None:
    pcb = _project(tmp_path)
    _footprint(pcb, SExp.list("fp_circle", SExp.list("center", 0.0, 0.0), SExp.list("end", 1.0, 0.0),
                              SExp.list("layer", "F.SilkS")))
    got = mf.export_manufacturing_package(pcb, tmp_path / "out")
    assert got["status"] == "ok", got.get("errors")
    assert any(e["reason"].startswith("drawing only") for e in got["not_in_cpl"])
    _footprint(pcb, SExp.list("pad", "1", "smd", "rect", SExp.list("at", 0.0, 0.0), SExp.list("size", 1.0, 1.0),
                              SExp.list("layers", "F.Cu")))
    got = mf.export_manufacturing_package(pcb, tmp_path / "out2")
    assert got["status"] == "partial" and any("(none)" in e for e in got["errors"])


def test_tables_of_an_earlier_export_are_named(tmp_path: Path) -> None:
    pcb = _project(tmp_path)
    mf.export_manufacturing_package(pcb, tmp_path / "out", manufacturer="pcbway")
    got = mf.export_manufacturing_package(pcb, tmp_path / "out")
    [warning] = [w for w in got["warnings"] if "earlier export" in w]
    assert "bom_pcbway.csv" in warning and "cpl_pcbway.csv" in warning
    assert (tmp_path / "out" / "bom_pcbway.csv").is_file()
