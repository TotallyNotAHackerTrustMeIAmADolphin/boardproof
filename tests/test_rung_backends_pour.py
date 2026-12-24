"""Ticket 23: the pour-first flow is measurable. The preflight guard reads the raw file: a
zone with only an outline (no stored ``filled_polygon``) is allowed, a zone with stored fill
stays refused (P4-06), keepouts never count. Evidence for the policy was measured with the
real router and the real gate (see the ticket report)."""

from __future__ import annotations

from pathlib import Path

from boardproof import write_layer
from boardproof import rung_backends

from tests._fixture_copy import copy_fixture

FIXTURES = Path(__file__).parent / "fixtures"


def _zone_board(tmp_path: Path, name: str, strip_fill: bool) -> Path:
    from kicad_tools.schema import PCB

    project = tmp_path / name
    copy_fixture(FIXTURES / "zone_obstacle", project)
    board = project / "zone_obstacle.kicad_pcb"
    if strip_fill:
        pcb = PCB.load(board)
        for zone in [c for c in pcb._sexp.children if c.name == "zone"]:
            for fill in zone.find_all("filled_polygon"):
                zone.remove(fill)
        write_layer.save_pcb(pcb, board)
    return board


def test_a_zone_with_stored_fill_stays_refused(tmp_path):
    board = _zone_board(tmp_path, "filled", strip_fill=False)
    assert "filled_polygon" in board.read_text()
    reason = rung_backends.input_refusal(board)
    assert reason and "stored fill" in reason and "P4-06" in reason


def test_a_keepout_never_counts_as_a_pour(tmp_path):
    from kicad_tools.sexp import parse_string
    from kicad_tools.schema import PCB

    board = _zone_board(tmp_path, "keepout", strip_fill=True)
    pcb = PCB.load(board)
    for zone in [c for c in pcb._sexp.children if c.name == "zone"]:
        pcb._sexp.remove(zone)
    pcb._sexp.append(parse_string(
        '(zone (net 0) (net_name "") (layer "F.Cu") (keepout (tracks not_allowed) (vias not_allowed)) '
        '(polygon (pts (xy 1 1) (xy 5 1) (xy 5 5))))'))
    write_layer.save_pcb(pcb, board)
    assert rung_backends.input_refusal(board) is None
    assert rung_backends.pour_zones(board) == []
