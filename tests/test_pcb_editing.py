"""The graphics fixture (tests/fixtures/graphics_removal_board.kicad_pcb, built through kicad_tools' own
object model, see tests/fixtures/README.md), which the board readers use, and that a broken board file
fails loudly."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from tests import _kicad_faults as faults

FIXTURES = Path(__file__).parent / "fixtures"
GRAPHICS_FIXTURE = FIXTURES / "graphics_removal_board.kicad_pcb"


def _graphic_tag_counts(pcb_path: str) -> dict[str, int]:
    from kicad_tools.schema import PCB

    board = PCB.load(pcb_path)
    counts: dict[str, int] = {}
    for child in board._sexp.children:
        if child.is_atom:
            continue
        counts[child.tag] = counts.get(child.tag or "", 0) + 1
    return counts


def test_fixture_has_expected_starting_shape():
    counts = _graphic_tag_counts(str(GRAPHICS_FIXTURE))
    assert counts["gr_rect"] == 2
    assert counts["gr_poly"] == 1
    # 4 Edge.Cuts outline segments (from PCB.create) + 1 deliberately added.
    assert counts["gr_line"] == 5
    assert counts["gr_circle"] == 1
    assert counts["gr_arc"] == 1


def test_malformed_pcb_file_fails_to_parse_not_silently_accepted(tmp_path):
    """Explicit negative-path test for the 'malformed S-expression' failure
    mode archived backlog P3-10 calls out: if a .kicad_pcb file is genuinely
    broken (simulated here purely as test setup, not via this project's own
    tool -- the tool itself only ever removes whole, balanced sexp nodes,
    which structurally cannot unbalance parens), kicad_tools.PCB.load must
    raise rather than silently return a half-parsed board, and pcb_run_drc's
    underlying kicad_cli.run_drc must fail loudly rather than pretending
    the board is clean."""
    from kicad_tools.schema import PCB

    broken = tmp_path / "broken.kicad_pcb"
    shutil.copyfile(GRAPHICS_FIXTURE, broken)
    # Truncate mid-file to simulate a corrupted write (unbalanced parens) --
    # this file is never touched by our tool; it's a synthetic corruption
    # used only to prove that kicad-cli's DRC path does not rubber-stamp it.
    faults.rewrite_bytes(broken, lambda data: data[: len(data) // 2])

    with pytest.raises(Exception):
        PCB.load(broken)

    from boardproof import kicad_cli

    with pytest.raises(Exception):
        kicad_cli.run_drc(broken, severity_all=True)
