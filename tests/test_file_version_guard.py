"""Fail closed on KiCad file versions this project has not measured (GitHub issue 208).

A KiCad 11 nightly writes ``(version 20261031)`` boards in which a footprint's placement is no
longer ``(at x y a)``; the raw readers then returned wrong positions without an error
(docs/research-kicad11-nightly.md). The write layer and the raw readers now refuse a ``.kicad_pcb``
or ``.kicad_sch`` newer than ``write_layer.NEWEST_MEASURED_VERSION``, or without a readable version.

Test inputs: the committed rung-1 board and schematic are loaded through the write layer, their
``(version ...)`` token is changed with the typed setters, and ``faults.write_unchecked`` writes the
result (the layer's own ``save`` would refuse it: kicad-cli 10.0.7 cannot load a newer file). No
KiCad 11 file is vendored; the files are KiCad 10 files with only the version token changed.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import raw_geometry, write_layer
from tests._table import pick
from tests import _kicad_faults as faults

ROOT = Path(__file__).resolve().parents[1]
RUNG1 = ROOT / "evals" / "rung1" / "layout_run" / "07_poured"
BOARD = RUNG1 / "rung1_usbc_attiny1616.kicad_pcb"
SHEET = RUNG1 / "rung1_usbc_attiny1616.kicad_sch"

NEWEST = write_layer.NEWEST_MEASURED_VERSION
READERS = (
    raw_geometry.read_footprints,
    raw_geometry.read_zones,
    raw_geometry.read_board_outline,
    raw_geometry.read_origins,
)


def top_version(root):
    return next(c for c in root.children if not c.is_atom and c.name == "version")


def with_version(source: Path, dest: Path, version: int | None) -> Path:
    root = write_layer.load(source)
    node = top_version(root)
    if version is None:
        root.remove(node)
    else:
        write_layer.set_number(node, 0, version)
    return faults.write_unchecked(root, dest)


def test_the_newest_measured_versions_are_what_kicad_10_0_7_writes() -> None:
    assert NEWEST == {"kicad_pcb": 20260206, "kicad_sch": 20260306}


@pytest.mark.parametrize("reader", pick(READERS, 3))
def test_every_raw_reader_still_reads_the_committed_board(reader) -> None:
    reader(BOARD)


def test_library_files_are_not_version_checked(tmp_path: Path) -> None:
    root = write_layer.parse_string('(footprint "X" (version 29990101) (generator "t"))')
    write_layer.check_file_version(root)  # footprints and symbol libraries are out of scope


def test_a_second_version_token_is_refused() -> None:
    """KiCad writes one (version); a second token must not let an older first one hide a newer one."""
    root = write_layer.parse_string("(kicad_pcb (version 20260101) (version 20990101))")
    with pytest.raises(write_layer.UnsupportedFileVersionError) as err:
        write_layer.check_file_version(root)
    assert err.value.code == "unsupported_file_version"
    write_layer.check_file_version(write_layer.parse_string("(kicad_pcb (version 20260101))"))
