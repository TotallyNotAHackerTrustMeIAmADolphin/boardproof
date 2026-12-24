"""propose_stitching_vias / confirm_stitching_vias (GitHub issue 296) on the island board of test_zone_islands (real kicad-cli)."""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import kicad_cli, stitching_vias as sv, write_layer
from tests.test_zone_islands import island_board

pytestmark = pytest.mark.usefixtures("empty_kicad_config")  # issue 623

ZONE_B = "00000000-0000-4000-8000-0000000000e2"


def _propose(tmp_path: Path) -> tuple[Path, dict, bytes]:
    pcb = island_board(tmp_path)
    proposal = sv.propose_stitching_vias(pcb, ["GND"], output_dir=tmp_path / "out")
    assert proposal["status"] == "proposed", proposal
    return pcb, proposal, pcb.read_bytes()


def _second(hook):
    """A seam wrapper that calls ``hook`` on the copy after the second real call (the one after the vias)."""
    calls = []

    def run(pcb, real):
        out = real(pcb)
        calls.append(pcb)
        if len(calls) == 2:
            out = hook(pcb, out)
        return out
    return calls, run


def _refused(tmp_path: Path, pcb: Path, before: bytes, done: dict, reason: str) -> None:
    assert done["ok"] is False and done["code"] == "write_not_verified", done
    assert reason in done["reason"], done
    assert pcb.read_bytes() == before
    assert not (tmp_path / "out").exists()


def test_a_via_that_does_not_read_back_exactly_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb, proposal, before = _propose(tmp_path)
    real = sv._via_node
    monkeypatch.setattr(sv, "_via_node", lambda v, net, uid: real(v | {"x": v["x"] + 0.01}, net, uid))
    _refused(tmp_path, pcb, before, sv.confirm_stitching_vias(pcb, proposal["revision_token"]), "do not read back")


@pytest.mark.parametrize("field", ["size", "drill", "layers"])
def test_each_via_token_is_compared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    pcb, proposal, before = _propose(tmp_path)
    real_read = sv._read_via
    wrong = {"size": 0.7, "drill": 0.2, "layers": ["B.Cu", "F.Cu"], "net": "VCC"}[field]
    monkeypatch.setattr(sv, "_read_via", lambda node, table: real_read(node, table) | {field: wrong})
    _refused(tmp_path, pcb, before, sv.confirm_stitching_vias(pcb, proposal["revision_token"]), "do not read back")


def _drc_with(hook):
    _calls, run = _second(hook)
    return lambda p: run(p, kicad_cli.run_drc)


def test_more_unconnected_items_on_a_net_are_refused(tmp_path: Path) -> None:
    pcb, proposal, before = _propose(tmp_path)
    pair = {"type": "unconnected_items", "severity": "error", "description": "u",
            "items": [{"uuid": ZONE_B, "description": "zone", "pos": {"x": 1, "y": 1}}, {"uuid": ZONE_B, "description": "zone", "pos": {"x": 2, "y": 2}}]}
    drc = _drc_with(lambda copy, r: r | {"unconnected_items": [*r.get("unconnected_items", []), pair]})
    _refused(tmp_path, pcb, before, sv.confirm_stitching_vias(pcb, proposal["revision_token"], drc=drc), "unconnected items rose")


def test_fill_area_is_per_zone_and_layer() -> None:
    root = parse_string(
        '(kicad_pcb (zone (uuid "z") (filled_polygon (layer "F.Cu") (pts (xy 0 0) (xy 2 0) (xy 2 3) (xy 0 3)))'
        ' (filled_polygon (layer "F.Cu") (pts (xy 0 0) (xy 1 0) (xy 1 1))) (filled_polygon (layer "B.Cu") (pts (xy 0 0) (xy 1 0) (xy 1 1) (xy 0 1)))))')
    assert sv._fill_areas(root) == {"z F.Cu": 6.5, "z B.Cu": 1.0}


def test_tools_are_registered_without_a_seam() -> None:
    import inspect

    from boardproof.toolsets import verification

    src = inspect.getsource(verification)
    assert "def confirm_stitching_vias(pcb_path: str, revision_token: str)" in src
    assert "fill=" not in src.split("def confirm_stitching_vias")[1].split("mcp.add_tool")[0]


def test_a_list_kicad_cut_is_refused_before_and_after(tmp_path: Path) -> None:
    pcb, proposal, before = _propose(tmp_path)
    many = [{"type": "drill_out_of_range", "severity": "error", "description": "d", "items": [{"description": f"via {i}", "pos": {"x": i, "y": 2}}]} for i in range(199)]
    for drc in (lambda p: kicad_cli.run_drc(p) | {"violations": many}, _drc_with(lambda copy, r: r | {"violations": many})):
        done = sv.confirm_stitching_vias(pcb, proposal["revision_token"], drc=drc)
        assert done["status"] == "incomplete" and "drill_out_of_range at 199" in done["reason"], done
        assert pcb.read_bytes() == before and not (tmp_path / "out").exists()


def test_a_board_with_a_net_table_gets_the_numbered_net_token(tmp_path: Path) -> None:
    """_write on the unrefilled fixture, which is in the KiCad 9 form (a top-level (net N "name") table), so the via
    gets (net N); the refill stub does nothing, so kicad-cli does not convert it to the KiCad 10 form."""
    pcb = island_board(tmp_path, refill=False)
    assert '(net 3 "GND")' in pcb.read_text(encoding="utf-8")
    vias = [{"x": 149.0, "y": 86.0, "size": 0.6, "drill": 0.3, "layers": ["F.Cu", "B.Cu"], "net": "GND"}]
    stub = {"violations": [], "unconnected_items": []}
    state = sv._write(pcb, {"vias": vias}, tmp_path / "copy", lambda p: None, lambda p: stub)
    [via] = [n for n in write_layer.load(state["pcb"]).children if not n.is_atom and n.name == "via"]
    assert write_layer.serialise(via.find("net"), compact=True) == "(net 3)"
