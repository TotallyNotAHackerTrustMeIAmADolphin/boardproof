"""Issue 244 review: the tool-level paths of the net readers. An unreadable net form ends a tool call
as ``incomplete`` (a tool) or ``KicadSpecctraError`` (routing), never as a raw exception."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from boardproof import raw_geometry, write_layer
from boardproof.toolsets import routing

FIXTURES = Path(__file__).parent / "fixtures"
KICAD10 = FIXTURES / "zone_obstacle" / "zone_obstacle.kicad_pcb"


# The next test stubs raw_copper_delta, so it proves the conversion to KicadSpecctraError in isolation.
def test_import_ses_with_an_unreadable_net_is_a_specctra_error(monkeypatch, tmp_path) -> None:
    snap = tmp_path / "snap.kicad_pcb"
    shutil.copy(KICAD10, snap)
    monkeypatch.setattr(routing, "run_kicad_specctra", lambda *_a, **_k: {"ok": True})
    monkeypatch.setattr(routing, "_board_digest", lambda _p: "x")
    monkeypatch.setattr(routing.krt_backend, "route_delta", lambda *_a, **_k: {"trace_specs": [], "via_specs": []})

    def boom(*_a):
        raise raw_geometry.RawGeometryError("net node of an unknown form")

    monkeypatch.setattr(routing, "raw_copper_delta", boom)
    snapshot = {"source_pcb": str(snap), "snapshot_pcb": str(snap), "source_sha256": "x"}
    with pytest.raises(routing.KicadSpecctraError):
        routing.import_ses_with_kicad(snapshot, tmp_path / "a.ses", tmp_path / "work")


def test_apply_specs_with_an_unreadable_net_is_not_verified(monkeypatch, tmp_path) -> None:
    board = tmp_path / "board.kicad_pcb"
    shutil.copy(FIXTURES / "simple_led.kicad_pcb", board)

    def boom(*_a):
        raise raw_geometry.RawGeometryError("net node of an unknown form")

    monkeypatch.setattr(routing, "raw_copper_delta", boom)
    with pytest.raises(write_layer.WriteLayerError) as caught:
        routing._apply_specs(board, [], [], expected_copper=[])
    assert routing.WRITE_NOT_VERIFIED in str(caught.value), caught.value
