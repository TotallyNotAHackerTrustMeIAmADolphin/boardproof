"""propose_via_fill_moves / confirm_via_fill_moves (GitHub issue 411): a via outside its net's stored zone fill is
moved to the nearest legal point inside the fill (real kicad-cli refill)."""

from __future__ import annotations

from pathlib import Path

from boardproof import kicad_cli, via_fill_move as vm, write_layer
from tests.test_zone_islands import island_board

VIA = "00000000-0000-4000-8000-0000000004a1"


def _via(x: float, y: float, locked: bool = True) -> str:
    lock = "(locked yes) " if locked else ""
    return f'(via (at {x} {y}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") {lock}(net 3) (uuid "{VIA}"))'


def _zone(layer: str, n: int, x1: float, x2: float) -> str:
    return (
        f'(zone (net 3) (net_name "GND") (layer "{layer}") (uuid "00000000-0000-4000-8000-0000000000f{n}") (hatch edge 0.5) '
        "(connect_pads (clearance 0.5)) (min_thickness 0.25) (fill yes (thermal_gap 0.5) (thermal_bridge_width 0.5)) "
        f"(polygon (pts (xy {x1} 79) (xy {x2} 79) (xy {x2} 96) (xy {x1} 96))))"
    )


def _outside(tmp_path: Path, locked: bool = True) -> Path:
    """GND pours over 137..160 x 79..96 on both layers; the GND via sits above the pours at y 78.3."""
    return island_board(tmp_path, ring=None, extra=(_via(148, 78.3, locked),))


def _at(pcb: Path) -> list[float]:
    [via] = [n for n in write_layer.load(pcb).children if not n.is_atom and n.name == "via"]
    return [float(v) for v in via.find("at").values[:2]]


def test_a_locked_via_outside_the_fill_gets_a_proposal_and_is_moved_only_when_named(tmp_path: Path) -> None:
    pcb = _outside(tmp_path)
    before = pcb.read_bytes()
    proposal = vm.propose_via_fill_moves(pcb, output_dir=tmp_path / "out")
    assert proposal["status"] == "proposed", proposal
    [move] = proposal["moves"]
    assert move["uuid"] == VIA and move["net"] == "GND" and move["locked"] is True and move["at"] == [148.0, 78.3]
    x, y = move["to"]
    assert abs(x - 148) < 0.5 and 79 <= y < 81, move  # the pour outline starts at y 79
    assert pcb.read_bytes() == before and not (tmp_path / "out").exists()
    unnamed = vm.confirm_via_fill_moves(pcb, proposal["revision_token"])
    assert unnamed["status"] == "error" and "move_locked" in unnamed["reason"], unnamed
    done = vm.confirm_via_fill_moves(pcb, proposal["revision_token"], move_locked=[VIA])
    assert done["status"] == "moved", done
    assert pcb.read_bytes() == before
    out = Path(done["output_pcb"])
    assert _at(out) == [x, y]
    again = vm.propose_via_fill_moves(out, output_dir=tmp_path / "out2")
    assert again["status"] == "nothing_to_do" and again["moves"] == [], again
    assert "not a routing or done claim" in done["note"]


def test_a_via_with_no_legal_point_gets_none_with_its_reason(tmp_path: Path) -> None:
    """GND fill only left of x 146 on F.Cu and only right of x 151 on B.Cu: no point lies in both."""
    pcb = island_board(tmp_path, ring=None, front=False, extra=(_zone("F.Cu", 1, 137, 146), _zone("B.Cu", 2, 151, 160), _via(148.5, 88, False)))
    # island_board's own B.Cu pour covers the board: drop it so only the two half pours stay
    root = write_layer.load(pcb)
    root.children[:] = [c for c in root.children if c.is_atom or c.name != "zone" or "0000000000e2" not in write_layer.serialise(c, compact=True)]
    write_layer.save(root, pcb)
    kicad_cli.refill_and_save(pcb)
    result = vm.propose_via_fill_moves(pcb, output_dir=tmp_path / "out")
    assert result["status"] == "nothing_to_do" and result["revision_token"] is None, result
    [row] = result["no_point"]
    assert row["uuid"] == VIA and "no point" in row["reason"]


def test_no_stored_fill_is_incomplete_never_nothing_to_do(tmp_path: Path) -> None:
    pcb = island_board(tmp_path, ring=None, refill=False, extra=(_via(148, 78.3),))
    result = vm.propose_via_fill_moves(pcb, output_dir=tmp_path / "out")
    assert result["status"] == "incomplete" and result["revision_token"] is None, result
    assert "no stored fill" in result["incomplete"][0]["reason"]


def _refused(tmp_path: Path, pcb: Path, before: bytes, done: dict, reason: str) -> None:
    assert done["ok"] is False and done["code"] == "write_not_verified", done
    assert reason in done["reason"], done
    assert pcb.read_bytes() == before and not (tmp_path / "out").exists()


def _proposed(tmp_path: Path) -> tuple[Path, bytes, dict]:
    pcb = _outside(tmp_path, locked=False)
    proposal = vm.propose_via_fill_moves(pcb, output_dir=tmp_path / "out")
    assert proposal["status"] == "proposed", proposal
    return pcb, pcb.read_bytes(), proposal


def test_a_via_that_does_not_read_back_at_its_point_is_refused(tmp_path: Path, monkeypatch) -> None:
    pcb, before, proposal = _proposed(tmp_path)
    real = vm._write

    def shifted(src, moves, tmp, fill, drc):
        return real(src, [m | {"to": [m["to"][0] + 0.05, m["to"][1]]} for m in moves], tmp, fill, drc) | {"moves": moves}
    monkeypatch.setattr(vm, "_write", shifted)
    _refused(tmp_path, pcb, before, vm.confirm_via_fill_moves(pcb, proposal["revision_token"]), "position or fill")


def test_a_via_left_outside_the_fill_after_the_refill_is_refused(tmp_path: Path, monkeypatch) -> None:
    pcb, before, proposal = _proposed(tmp_path)
    calls = []
    real = kicad_cli.refill_and_save

    def fill(p, **kw):
        out = real(p, **kw)
        calls.append(p)
        if len(calls) == 2:  # after the move: drop the stored fill, so the via is in no fill
            root = write_layer.load(p)
            for zone in (n for n in root.children if not n.is_atom and n.name == "zone"):
                zone.children[:] = [c for c in zone.children if c.is_atom or c.name != "filled_polygon"]
            write_layer.save(root, p)
        return out
    monkeypatch.setattr(kicad_cli, "refill_and_save", fill)
    _refused(tmp_path, pcb, before, vm.confirm_via_fill_moves(pcb, proposal["revision_token"]), "position or fill")


def test_a_new_drc_error_after_the_move_is_refused(tmp_path: Path, monkeypatch) -> None:
    pcb, before, proposal = _proposed(tmp_path)
    calls = []
    real = kicad_cli.run_drc
    error = {"type": "clearance", "severity": "error", "description": "new", "items": [{"description": "via", "pos": {"x": 1, "y": 2}}]}

    def drc(p, **kw):
        out = real(p, **kw)
        calls.append(p)
        if len(calls) == 2:  # the check after the move
            out = out | {"violations": [*out.get("violations", []), error]}
        return out
    monkeypatch.setattr(kicad_cli, "run_drc", drc)
    _refused(tmp_path, pcb, before, vm.confirm_via_fill_moves(pcb, proposal["revision_token"]), "new error-level DRC")


def test_a_moved_via_still_dangling_after_the_move_is_refused(tmp_path: Path, monkeypatch) -> None:
    """The check matches DRC items by uuid. Checked once (2026-12-08) on a real kicad-cli pcb drc JSON report of the
    _outside board (one dangling GND via): the via_dangling item carries the via's own uuid (VIA)."""
    pcb, before, proposal = _proposed(tmp_path)
    calls = []
    real = kicad_cli.run_drc
    dangling = {"type": "via_dangling", "severity": "warning", "description": "Via is not connected or connected on only one layer",
                "items": [{"uuid": VIA, "description": "via", "pos": {"x": 1, "y": 2}}]}

    def drc(p, **kw):
        out = real(p, **kw)
        calls.append(p)
        if len(calls) == 2:  # the check after the move
            out = out | {"violations": [*out.get("violations", []), dangling]}
        return out
    monkeypatch.setattr(kicad_cli, "run_drc", drc)
    _refused(tmp_path, pcb, before, vm.confirm_via_fill_moves(pcb, proposal["revision_token"]), "dangling")


def test_a_track_ending_inside_the_via_radius_keeps_the_via_in_place(tmp_path: Path) -> None:
    seg = '(segment (start 148.2 78.3) (end 152 78.3) (width 0.25) (layer "B.Cu") (net 3) (uuid "00000000-0000-4000-8000-0000000004b1"))'
    pcb = island_board(tmp_path, ring=None, extra=(_via(148, 78.3, False), seg))
    result = vm.propose_via_fill_moves(pcb, output_dir=tmp_path / "out")
    assert result["moves"] == [], result
    [row] = result["no_point"]
    assert row["uuid"] == VIA and "track ends on it" in row["reason"]


def test_the_proposed_point_lies_in_the_real_fill_polygon(tmp_path: Path) -> None:
    from boardproof import edge_loops

    pcb = _outside(tmp_path)
    [move] = vm.propose_via_fill_moves(pcb, output_dir=tmp_path / "out")["moves"]
    root = write_layer.load(pcb)
    for layer in ("F.Cu", "B.Cu"):
        rings = [[(float(p.values[0]), float(p.values[1])) for p in f.find("pts").find_all("xy")]
                 for z in root.children if not z.is_atom and z.name == "zone" for f in z.find_all("filled_polygon")
                 if str(f.find("layer").values[0]) == layer]
        assert any(edge_loops.point_in_ring(tuple(move["to"]), r) for r in rings), (layer, move)


def test_a_rise_in_unconnected_items_is_refused(tmp_path: Path, monkeypatch) -> None:
    pcb, before, proposal = _proposed(tmp_path)
    calls = []
    real = kicad_cli.run_drc

    def drc(p, **kw):
        out = real(p, **kw)
        calls.append(p)
        if len(calls) == 2:  # the check after the move: three GND pairs more than any baseline here
            out = out | {"unconnected_items": [*out.get("unconnected_items", []), *[{"items": [{"uuid": VIA}]}] * 3]}
        return out
    monkeypatch.setattr(kicad_cli, "run_drc", drc)
    _refused(tmp_path, pcb, before, vm.confirm_via_fill_moves(pcb, proposal["revision_token"]), "unconnected")
