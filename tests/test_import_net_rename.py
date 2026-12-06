"""GitHub issue 347: a net rename on copper is applied through an explicit old -> new net map built
from the pads (KiCad's ``m_oldToNewNets``); a split, a merge and an island are refused.

The downstream case (two diodes replaced by one dual diode, so ``Net-(D503-A)`` becomes ``3V3``,
a net the board already has) is rebuilt on the rung-1 project: both ``LED_A`` labels become
``LED_CTL``, so every pad and the copper of ``/LED_A`` join ``/LED_CTL``."""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.schema import PCB

from boardproof import raw_geometry, write_layer
from boardproof import schematic_import as si
from tests._fixture_copy import copy_fixture
from tests.test_schematic_import import (
    _LABELS, NAME, RUNG1, _edit_sch, _first_revision, _kicad_cli_available, _node, _relabel,
    _save_in_kicad10_form, _value, _walk,
)

pytestmark = pytest.mark.skipif(not _kicad_cli_available(), reason="kicad-cli not installed")


def _pad_centre(rev: Path, net: str) -> tuple[str, tuple[float, float]]:
    """``(label, page centre)`` of the first pad on ``net``, from raw tokens."""
    pads = si._pad_nets(write_layer.load(rev))
    for fp in raw_geometry.read_footprints(rev):
        for p in fp.pads:
            if pads.get((fp.reference, p.number)) == {net}:
                return f"{fp.reference}.{p.number}", raw_geometry.place(p.at_mm, p.angle_deg, p.offset_mm)
    raise AssertionError(f"no pad on {net}")


def _add_segment(rev: Path, start: tuple[float, float], end: tuple[float, float], net: str) -> None:
    """Test setup through the write layer; the raw (start) is cross-checked (hard rule 2)."""
    board = PCB.load(rev)
    ox, oy = board._board_origin
    board.add_trace((start[0] - ox, start[1] - oy), (end[0] - ox, end[1] - oy), width=0.2, layer="F.Cu", net=net)
    write_layer.save_pcb(board, rev)
    segs = [n for n, _ in si._copper_items(write_layer.load(rev), {net}) if n.name == "segment"]
    got = [float(v) for v in segs[-1].find("start").values[:2]]
    assert abs(got[0] - start[0]) < 1e-3 and abs(got[1] - start[1]) < 1e-3, (got, start)


def _stub(rev: Path, net: str) -> None:
    _, (x, y) = _pad_centre(rev, net)
    _add_segment(rev, (x, y), (x + 0.1, y), net)


def _relabel_first(old: str, new: str):
    def edit(root) -> None:
        label = next(n for n in _walk(root) if n.name in _LABELS and _value(n) == old)
        write_layer.set_string(label, 0, new)

    return edit


@pytest.fixture()
def rev(tmp_path: Path) -> Path:
    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    pcb = tmp_path / "proj" / f"{NAME}.kicad_pcb"
    return _first_revision(pcb, tmp_path) / pcb.name


def test_downstream_rename_moves_the_copper_to_the_joined_net(rev: Path, tmp_path: Path) -> None:
    _stub(rev, "/LED_A")
    _edit_sch(rev.parent, _relabel({"LED_A": "LED_CTL"}))
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "out2")
    assert proposal["status"] == "proposed", proposal
    result = si.confirm_schematic_import(rev, proposal["revision_token"])
    assert result["status"] == "imported", result
    out = write_layer.load(tmp_path / "out2" / rev.name)
    assert si._copper_on_nets(out, {"/LED_A"}) == []
    assert [n.name for n, _ in si._copper_items(out, {"/LED_CTL"})] == ["segment"]
    assert "/LED_A" not in set().union(*si._pad_nets(out).values())
    assert "/LED_A" not in raw_geometry.net_table(out).values()


def test_rename_to_a_new_net_without_copper_is_applied(rev: Path, tmp_path: Path) -> None:
    _edit_sch(rev.parent, _relabel({"UPDI": "UPDI_NEW"}))
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "out2")
    assert proposal["status"] == "proposed", proposal
    assert si.confirm_schematic_import(rev, proposal["revision_token"])["status"] == "imported"


def test_rename_to_a_new_net_with_copper_is_applied(rev: Path, tmp_path: Path) -> None:
    _stub(rev, "/UPDI")
    _edit_sch(rev.parent, _relabel({"UPDI": "UPDI_NEW"}))
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "out2")
    assert proposal["status"] == "proposed", proposal
    assert si.confirm_schematic_import(rev, proposal["revision_token"])["status"] == "imported"
    out = write_layer.load(tmp_path / "out2" / rev.name)
    assert [name for _, name in si._copper_items(out, {"/UPDI", "/UPDI_NEW"})] == ["/UPDI_NEW"]


def test_a_split_is_refused_naming_both_sides(rev: Path, tmp_path: Path) -> None:
    _stub(rev, "/LED_A")
    _edit_sch(rev.parent, _relabel_first("LED_A", "LED_X"))
    result = si.propose_schematic_import(rev, output_dir=tmp_path / "out2")
    assert result["status"] == "blocked" and result["revision_token"] is None, result
    assert "split: /LED_A" in result["reason"] and "/LED_X" in result["reason"], result
    assert not (tmp_path / "out2").exists()


def test_a_merge_is_refused_naming_both_sides(rev: Path, tmp_path: Path) -> None:
    _stub(rev, "/LED_A")
    _stub(rev, "/UPDI")
    _edit_sch(rev.parent, _relabel({"LED_A": "JOINED", "UPDI": "JOINED"}))
    result = si.propose_schematic_import(rev, output_dir=tmp_path / "out2")
    assert result["status"] == "blocked", result
    assert "merge: /LED_A, /UPDI -> /JOINED" in result["reason"], result


def test_an_island_on_the_old_net_is_refused(rev: Path, tmp_path: Path) -> None:
    _stub(rev, "/LED_A")
    _add_segment(rev, (10.0, 10.0), (20.0, 10.0), "/LED_A")
    _edit_sch(rev.parent, _relabel({"LED_A": "LED_CTL"}))
    result = si.propose_schematic_import(rev, output_dir=tmp_path / "out2")
    assert result["status"] == "blocked", result
    assert "touches none of its pads" in result["reason"] and result["reason"].count("segment") == 1, result


def test_the_confirm_refuses_when_the_rename_is_not_written(rev: Path, tmp_path: Path, monkeypatch) -> None:
    _stub(rev, "/LED_A")
    _edit_sch(rev.parent, _relabel({"LED_A": "LED_CTL"}))
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "out2")
    monkeypatch.setattr(si, "_rename_copper", lambda root, net_map: None)
    result = si.confirm_schematic_import(rev, proposal["revision_token"])
    assert result["status"] != "imported" and not (tmp_path / "out2" / rev.name).exists(), result


def _copper_at(kind: str, centre: tuple[float, float], net_id: int, net: str):
    """One copper item of ``kind`` on the pad at ``centre`` (test setup, appended through the write layer)."""
    x, y = centre
    uid = _node("uuid", "bbbbbbbb-0000-4000-8000-000000000347")
    if kind == "via":
        return _node("via", _node("at", x, y), _node("size", 0.3), _node("drill", 0.15),
                     _node("layers", "F.Cu", "B.Cu"), _node("net", net_id), uid)
    if kind == "arc":
        return _node("arc", _node("start", x, y), _node("mid", x + 0.05, y + 0.05), _node("end", x + 0.1, y),
                     _node("width", 0.1), _node("layer", "F.Cu"), _node("net", net_id), uid)
    d = 0.1
    return _node("zone", _node("net", net_id), _node("net_name", net), _node("layer", "F.Cu"), uid,
                 _node("polygon", _node("pts", _node("xy", x - d, y - d), _node("xy", x + d, y - d),
                                    _node("xy", x + d, y + d), _node("xy", x - d, y + d))))


@pytest.mark.parametrize("kind", ["via", "arc", "zone"])
def test_a_via_an_arc_and_a_zone_are_renamed(rev: Path, tmp_path: Path, kind: str) -> None:
    root = write_layer.load(rev)
    net_id = {v: k for k, v in raw_geometry.net_table(root).items()}["/LED_A"]
    root.append(_copper_at(kind, _pad_centre(rev, "/LED_A")[1], net_id, "/LED_A"))
    write_layer.save(root, rev)
    _edit_sch(rev.parent, _relabel({"LED_A": "LED_CTL"}))
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "out2")
    assert proposal["status"] == "proposed", proposal
    result = si.confirm_schematic_import(rev, proposal["revision_token"])
    assert result["status"] == "imported", result
    out = write_layer.load(tmp_path / "out2" / rev.name)
    assert [(n.name, nm) for n, nm in si._copper_items(out, {"/LED_A", "/LED_CTL"})] == [(kind, "/LED_CTL")]
    if kind == "zone":
        assert out.find_all("zone")[0].find("net_name").values[0] == "/LED_CTL"


def test_the_kicad10_name_form_is_renamed(rev: Path, tmp_path: Path) -> None:
    _stub(rev, "/LED_A")
    _save_in_kicad10_form(rev)
    _edit_sch(rev.parent, _relabel({"LED_A": "LED_CTL"}))
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "out2")
    assert proposal["status"] == "proposed", proposal
    assert si.confirm_schematic_import(rev, proposal["revision_token"])["status"] == "imported"
    out = write_layer.load(tmp_path / "out2" / rev.name)
    seg = [n for n in out.children if n.name == "segment"]
    assert [n.find("net").values for n in seg] == [["/LED_CTL"]]


def test_only_the_raw_rename_check_catches_copper_left_on_the_old_net(rev: Path, tmp_path: Path, monkeypatch) -> None:
    # kicad-cli DRC does not show a track left on the old net (issue 347 measurement): the raw check must
    _stub(rev, "/LED_A")
    _edit_sch(rev.parent, _relabel({"LED_A": "LED_CTL"}))
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "out2")
    monkeypatch.setattr(si, "_rename_copper", lambda root, net_map: None)
    monkeypatch.setattr(si, "_verify", lambda *a: None)  # the plan-level checks would refuse first
    monkeypatch.setattr(si, "_remove_stale_nets", lambda root, plan: None)  # keep the old declaration readable
    result = si.confirm_schematic_import(rev, proposal["revision_token"])
    assert result["status"] != "imported", result
    assert "copper still on a renamed net: segment" in result["reason"] and "(/LED_A)" in result["reason"], result


_TREE = """(kicad_pcb (version 20241229)
 (layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal))
 (net 0 "") (net 1 "N")
 %s)"""


def _island_texts(body: str) -> list[str]:
    """``_islands`` on an in-memory tree (nothing is written) with one 1 mm F.Cu pad at the origin."""
    from kicad_tools.sexp import parse_string

    fp = ('(footprint "x" (layer "F.Cu") (at 0 0) (property "Reference" "P1")'
          ' (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "N")))')
    root = parse_string(_TREE % (fp + body))
    pads = [p for f in raw_geometry.read_footprints(root) for p in f.pads]
    return si._islands(root, si._copper_items(root, {"N"}), pads)


def test_a_blind_via_links_only_the_layers_it_spans() -> None:
    via = '(via blind (at 0 0) (size 0.3) (drill 0.1) (layers "F.Cu" "In1.Cu") (net 1) (uuid "v"))'
    on_in1 = '(segment (start 0 0) (end 0 3) (width 0.1) (layer "In1.Cu") (net 1) (uuid "s1"))'
    on_in2 = '(segment (start 0 0) (end 3 0) (width 0.1) (layer "In2.Cu") (net 1) (uuid "s2"))'
    assert _island_texts(via + on_in1 + on_in2) == ["segment s2 (N)"]


def test_a_zone_hole_is_not_copper_and_an_arc_outline_fails_closed() -> None:
    # KiCad reads the first (polygon ...) of a zone as its outline and every later one as a hole
    holed = ('(zone (net 1) (net_name "N") (layer "F.Cu") (uuid "z")'
             ' (polygon (pts (xy -1 -1) (xy 20 -1) (xy 20 20) (xy -1 20)))'
             ' (polygon (pts (xy 5 5) (xy 15 5) (xy 15 15) (xy 5 15))))'
             '(segment (start 8 8) (end 12 12) (width 0.1) (layer "F.Cu") (net 1) (uuid "s"))')
    assert _island_texts(holed) == ["segment s (N)"]
    arc = ('(zone (net 1) (net_name "N") (layer "F.Cu") (uuid "z")'
           ' (polygon (pts (xy -1 -1) (arc (start 1 -1) (mid 2 0) (end 1 1)) (xy -1 1))))')
    assert _island_texts(arc) == ["zone z (N)"]


def test_a_swap_with_copper_is_refused_at_propose_naming_both_nets(rev: Path, tmp_path: Path) -> None:
    _stub(rev, "/UPDI")
    _edit_sch(rev.parent, _relabel({"UPDI": "LED_CTL", "LED_CTL": "UPDI"}))
    result = si.propose_schematic_import(rev, output_dir=tmp_path / "out2")
    assert result["status"] == "blocked" and result["revision_token"] is None, result
    assert "swap: /UPDI" in result["reason"] and "-> /LED_CTL while /LED_CTL -> /UPDI" in result["reason"], result


def test_a_zone_whose_net_differs_from_its_net_name_still_counts_as_a_use(rev: Path, tmp_path: Path) -> None:
    root = write_layer.load(rev)
    ids = {v: k for k, v in raw_geometry.net_table(root).items()}
    root.append(_copper_at("zone", (300.0, 300.0), ids["/LED_CTL"], "/LED_A"))  # (net) /LED_CTL, (net_name) /LED_A
    write_layer.save(root, rev)
    _edit_sch(rev.parent, _relabel({"LED_A": "LED_NEW"}))
    result = si.propose_schematic_import(rev, output_dir=tmp_path / "out2")
    assert result["status"] == "blocked" and "zone (net_name)" in result["reason"], result


def test_a_rename_to_a_new_net_gets_no_unconnected_allowance(monkeypatch) -> None:
    from kicad_tools.sexp import parse_string

    def board(net: str) -> object:
        pads = "".join(f'(pad "{i}" smd rect (at {i} 0) (size 1 1) (layers "F.Cu") (net 1 "{net}") (uuid "p{i}"))'
                       for i in (1, 2, 3))
        return parse_string(f'(kicad_pcb (version 20241229) (net 0 "") (net 1 "{net}") (footprint "x" (at 0 0)'
                            f' (property "Reference" "U1") {pads}))')

    def report(n: int) -> dict:
        items = [{"items": [{"uuid": f"p{i}"}, {"uuid": f"p{i + 1}"}], "description": "u"} for i in range(1, n + 1)]
        return {"violations": [], "unconnected_items": items}

    reports = {"src": report(1), "new": report(2)}
    monkeypatch.setattr(si, "_parse", lambda path: board("/OLD"))
    monkeypatch.setattr(si.kicad_cli, "run_drc", lambda path: reports[str(path)])
    problem, _ = si._drc_problem(Path("src"), Path("new"), board("/NEW"), set(), set(), {"/OLD": "/NEW"})
    assert problem is not None and problem[1] == "DRC unconnected /NEW", problem
