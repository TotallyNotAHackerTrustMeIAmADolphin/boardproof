"""A routed result with segments closer than 1 um to each other or to copper already there is applied whole (issue 895), on the ecc83 demo.

``kicad_tools`` treats two segments that agree to 1 um as one and skips the second; the check then found a routed track missing and the
whole result was thrown away."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from boardproof import write_layer
from boardproof.toolsets import routing
from tests._self_check_helpers import corrupt_writes, sexp_edit

BOARD = "ecc83-pp.kicad_pcb"


def _segments(pcb: Path) -> Counter:
    return Counter({k: n for k, n in routing.raw_copper(write_layer.load(pcb)).items() if k[0] == "segment"})


def _spec(net: str, y: float, end_x: float = 30.0) -> dict:
    return {"start": [20.0, y], "end": [end_x, y], "width_mm": 0.8, "layer": "F.Cu", "net": net}


def _imported(pcb: Path, tmp_path: Path, monkeypatch, routed_specs: list[dict]) -> dict:
    """``import_ses_with_kicad`` with an importer that adds ``routed_specs`` to the routed copy (no Freerouting, no pcbnew)."""

    def importer(_action, routed, _ses):
        board = write_layer.load_pcb(routed)
        for spec in routed_specs:
            if "x" in spec:
                board.add_via(spec["x"], spec["y"], net=spec["net"], dedupe=False)
                continue
            board.add_trace(tuple(spec["start"]), tuple(spec["end"]), width=spec["width_mm"], layer=spec["layer"], net=spec["net"], dedupe=False)
        write_layer.save_pcb(board, routed)
        return {"ok": True}

    monkeypatch.setattr(routing, "run_kicad_specctra", importer)
    snapshot = routing.snapshot_board(pcb, tmp_path / "snapshot")
    return routing.import_ses_with_kicad(snapshot, tmp_path / "board.ses", tmp_path / "import")


def test_two_routed_segments_closer_than_1um_are_both_written(kicad_demo, tmp_path: Path, monkeypatch) -> None:
    pcb = kicad_demo("ecc83") / BOARD
    before = _segments(pcb)
    imported = _imported(pcb, tmp_path, monkeypatch, [_spec("GND", 20.0), _spec("GND", 20.0001), _spec("GND", 25.0), _spec("GND", 25.0)])
    routing._apply_specs(pcb, imported["trace_specs"], imported["via_specs"], expected_copper=imported["expected_copper"])
    added = _segments(pcb) - before
    assert sum(added.values()) == 4 and len(added) == 3, added


def test_a_routed_segment_close_to_copper_already_there_is_written(kicad_demo, tmp_path: Path, monkeypatch) -> None:
    pcb = kicad_demo("ecc83") / BOARD
    routing._apply_specs(pcb, [_spec("GND", 20.0)], [])
    before = _segments(pcb)
    imported = _imported(pcb, tmp_path, monkeypatch, [_spec("GND", 20.00001)])
    routing._apply_specs(pcb, imported["trace_specs"], imported["via_specs"], expected_copper=imported["expected_copper"])
    assert sum((_segments(pcb) - before).values()) == 1


def test_two_routed_vias_closer_than_1um_are_both_written(kicad_demo, tmp_path: Path, monkeypatch) -> None:
    pcb = kicad_demo("ecc83") / BOARD
    imported = _imported(pcb, tmp_path, monkeypatch, [{"x": 20.0, "y": 20.0, "net": "GND"}, {"x": 20.0001, "y": 20.0, "net": "GND"}])
    routing._apply_specs(pcb, imported["trace_specs"], imported["via_specs"], expected_copper=imported["expected_copper"])
    assert sum(n for k, n in routing.raw_copper(write_layer.load(pcb)).items() if k[0] == "via") == 2


@pytest.mark.parametrize("twin", [20.0, 20.0001], ids=["identical", "within-1um"])
def test_one_of_two_near_twins_that_is_really_missing_is_still_found(kicad_demo, tmp_path: Path, monkeypatch, twin: float) -> None:
    pcb = kicad_demo("ecc83") / BOARD
    imported = _imported(pcb, tmp_path, monkeypatch, [_spec("GND", 20.0), _spec("GND", twin)])

    def drop_the_last_segment(root) -> None:
        root.remove([n for n in root.children if not n.is_atom and n.name == "segment"][-1])

    handle = corrupt_writes(monkeypatch, write_layer, "parse_check", sexp_edit(drop_the_last_segment), path_of=lambda args, kwargs: Path(args[0]))
    before = pcb.read_bytes()
    with pytest.raises(write_layer.WriteLayerError) as failed:
        routing._apply_specs(pcb, imported["trace_specs"], imported["via_specs"], expected_copper=imported["expected_copper"])
    assert failed.value.code == routing.WRITE_NOT_VERIFIED and handle.hits
    assert "1 routed items missing" in " ".join(failed.value.details["mismatches"]), failed.value.details
    assert pcb.read_bytes() == before
