"""GitHub issue 347: a net rename on copper is applied through an explicit old -> new net map built
from the pads (KiCad's ``m_oldToNewNets``); a split, a merge and an island are refused.

The downstream case (two diodes replaced by one dual diode, so ``Net-(D503-A)`` becomes ``3V3``,
a net the board already has) is rebuilt on the rung-1 project: both ``LED_A`` labels become
``LED_CTL``, so every pad and the copper of ``/LED_A`` join ``/LED_CTL``."""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.schema import PCB

from boardproof import checkpoint, raw_geometry, write_layer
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
    def ring():
        return _node("pts", _node("xy", x - d, y - d), _node("xy", x + d, y - d),
                     _node("xy", x + d, y + d), _node("xy", x - d, y + d))
    fill = write_layer.SExp.list("fill", write_layer.symbol("yes"))  # KiCad connects a zone only when filled
    return _node("zone", _node("net", net_id), _node("net_name", net), _node("layer", "F.Cu"), uid,
                 write_layer.SExp.list("filled_areas_thickness", write_layer.symbol("no")), fill,  # read as stored (issue 600)
                 _node("polygon", ring()), _node("filled_polygon", _node("layer", "F.Cu"), ring()))


def _resave(scratch: Path) -> None:
    """A stub refill that saves the stored fill again: a save is the proof it ran (issue 436)."""
    write_layer.save(write_layer.load(scratch), scratch)


def _drop_fills(scratch: Path) -> None:
    """A stub refill (issue 390): the fresh fill of every zone is empty, so the stored fill is stale."""
    root = write_layer.load(scratch)
    for zone in root.find_all("zone"):
        for fp in zone.find_all("filled_polygon"):
            zone.remove(fp)
    write_layer.save(root, scratch)


def _zone_rename(rev: Path, tmp_path: Path, monkeypatch, refill) -> dict:
    calls: list[Path] = []
    monkeypatch.setattr(si, "_refill_board", lambda p: (calls.append(p), refill(p)))
    root = write_layer.load(rev)
    net_id = {v: k for k, v in raw_geometry.net_table(root).items()}["/LED_A"]
    root.append(_copper_at("zone", _pad_centre(rev, "/LED_A")[1], net_id, "/LED_A"))
    write_layer.save(root, rev)
    before = rev.read_bytes()
    _edit_sch(rev.parent, _relabel({"LED_A": "LED_CTL"}))
    result = si.propose_schematic_import(rev, output_dir=tmp_path / "out2")
    assert len(calls) == 1 and calls[0] != rev and rev.read_bytes() == before  # one refill, on a copy
    return result


def test_a_stale_stored_fill_that_anchors_the_zone_is_refused(rev: Path, tmp_path: Path, monkeypatch) -> None:
    # the stored fill reaches the old net's pad; a fresh refill would not
    result = _zone_rename(rev, tmp_path, monkeypatch, _drop_fills)
    assert result["status"] == "blocked", result
    assert "a refill did not confirm" in result["reason"] and "stale" in result["reason"], result
    assert "bbbbbbbb-0000-4000-8000-000000000347" in result["reason"], result
    assert "confirm_zone_refill" in result["reason"], result  # names the repair (issue 600)


def test_a_failed_refill_is_refused(rev: Path, tmp_path: Path, monkeypatch) -> None:
    def boom(p: Path) -> None:
        raise TimeoutError("kicad-cli timed out")

    result = _zone_rename(rev, tmp_path, monkeypatch, boom)
    assert result["status"] == "blocked", result
    assert "a refill did not confirm" in result["reason"] and "kicad-cli timed out" in result["reason"], result


def test_a_matching_fill_passes(rev: Path, tmp_path: Path, monkeypatch) -> None:
    result = _zone_rename(rev, tmp_path, monkeypatch, _resave)  # the refill keeps the stored fill
    assert result["status"] == "proposed", result


def test_a_rename_without_a_zone_runs_no_refill(rev: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(si, "_refill_board", lambda p: pytest.fail("refilled without a zone"))
    _stub(rev, "/LED_A")
    _edit_sch(rev.parent, _relabel({"LED_A": "LED_CTL"}))
    assert si.propose_schematic_import(rev, output_dir=tmp_path / "out2")["status"] == "proposed"


@pytest.mark.parametrize("kind", ["via", "arc", "zone"])
def test_a_via_an_arc_and_a_zone_are_renamed(rev: Path, tmp_path: Path, kind: str, monkeypatch) -> None:
    monkeypatch.setattr(si, "_refill_board", _resave)  # a 0.2 mm test zone: the fill comparison is not tested here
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
    holed = ('(zone (net 1) (net_name "N") (layer "F.Cu") (uuid "z") (fill yes)'
             ' (polygon (pts (xy -1 -1) (xy 20 -1) (xy 20 20) (xy -1 20)))'
             ' (polygon (pts (xy 5 5) (xy 15 5) (xy 15 15) (xy 5 15)))'
             f' {_FULL_FILL})'
             '(segment (start 8 8) (end 12 12) (width 0.1) (layer "F.Cu") (net 1) (uuid "s"))')
    assert _island_texts(holed) == ["segment s (N)"]
    arc = ('(zone (net 1) (net_name "N") (layer "F.Cu") (uuid "z")'
           ' (polygon (pts (xy -1 -1) (arc (start 1 -1) (mid 2 0) (end 1 1)) (xy -1 1))))')
    assert _island_texts(arc) == ["zone z (N)"]


_FULL_FILL = '(filled_polygon (layer "F.Cu") (pts (xy -1 -1) (xy 20 -1) (xy 20 20) (xy -1 20)))'
_ZONE = '(zone (net 1) (net_name "N") (layer "F.Cu") (uuid "z")%s (polygon (pts (xy -1 -1) (xy 20 -1) (xy 20 20) (xy -1 20))) %s)'
_SEG = '(segment (start 8 8) (end 12 12) (width 0.1) (layer "F.Cu") (net 1) (uuid "s"))'
# the fill covers the pad corner and leaves a gap at (8..12, 8..12) inside the outline
_GAP_FILL = '(filled_polygon (layer "F.Cu") (pts (xy -1 -1) (xy 5 -1) (xy 5 5) (xy -1 5)))'


def test_copper_in_a_gap_of_the_fill_is_an_island_though_inside_the_outline() -> None:
    # issue 367: KiCad connects through the filled_polygon, not the outline
    assert _island_texts(_ZONE % (" (fill yes)", _GAP_FILL) + _SEG) == ["segment s (N)"]
    assert _island_texts(_ZONE % (" (fill yes)", _FULL_FILL) + _SEG) == []


@pytest.mark.parametrize("fill_flag", ["", " (fill no)", " (fill)"])
def test_a_zone_without_fill_yes_anchors_nothing(fill_flag: str) -> None:
    # KiCad's IsFilled needs (fill yes); a stored ring under another flag is not copper
    assert _island_texts(_ZONE % (fill_flag, _FULL_FILL) + _SEG) == ["zone z (N)", "segment s (N)"]


def test_a_fill_outside_the_outline_or_on_another_layer_anchors_nothing() -> None:
    stale = '(filled_polygon (layer "F.Cu") (pts (xy 30 30) (xy 40 30) (xy 40 40) (xy 30 40)))'
    seg = '(segment (start 0 0) (end 35 35) (width 0.1) (layer "F.Cu") (net 1) (uuid "s"))'
    # the segment touches the pad, so it is anchored; the zone's leftover fill does not link it
    assert _island_texts(_ZONE % (" (fill yes)", stale) + seg) == ["zone z (N)"]
    other = _FULL_FILL.replace("F.Cu", "B.Cu")
    seg_b = _SEG.replace("F.Cu", "B.Cu")  # the stray B.Cu ring of an F.Cu zone must not link B.Cu copper
    pad_b = '(via (at 0 0) (size 0.3) (drill 0.1) (layers "F.Cu" "B.Cu") (net 1) (uuid "v"))'
    assert _island_texts(_ZONE % (" (fill yes)", other) + seg_b + pad_b) == ["zone z (N)", "segment s (N)"]


def test_a_fractured_fill_ring_with_a_hole_anchors() -> None:
    # KiCad stores a fill with a hole as one ring with a slit (not a valid simple polygon): it is copper
    ring = '(filled_polygon (layer "F.Cu") (pts (xy -1 -1) (xy 20 -1) (xy 20 20) (xy -1 20) (xy -1 10) (xy 5 10)' \
           ' (xy 5 15) (xy 15 15) (xy 15 5) (xy 5 5) (xy 5 10) (xy -1 10)))'
    near = '(segment (start 2 2) (end 2 3) (width 0.1) (layer "F.Cu") (net 1) (uuid "a"))'
    assert _island_texts(_ZONE % (" (fill yes)", ring) + near + _SEG) == ["segment s (N)"]


def test_a_zone_with_a_fill_on_one_layer_but_not_another_is_refused_by_name() -> None:
    zone = ('(zone (net 1) (net_name "N") (layers "F.Cu" "B.Cu") (uuid "z") (fill yes)'
            ' (polygon (pts (xy -1 -1) (xy 20 -1) (xy 20 20) (xy -1 20))) %s)' % _FULL_FILL)
    with pytest.raises(si._Blocked, match=r"zone z .*no stored fill on \['B.Cu'\]"):
        _island_texts(zone + _SEG)


def test_the_real_pic_programmer_gnd_pour_anchors(kicad_demo) -> None:
    from kicad_tools.sexp import parse_string

    pcb = kicad_demo("pic_programmer") / "pic_programmer.kicad_pcb"
    root = parse_string(pcb.read_text(encoding="utf-8"))
    table = raw_geometry.net_table(root)
    gnd = set()  # (reference, pad number) of every GND pad, from the raw (net ...) tokens
    for fp in root.find_all("footprint"):
        ref = next(str(p.values[1]) for p in fp.find_all("property") if str(p.values[0]) == "Reference")
        gnd |= {(ref, str(p.values[0])) for p in fp.find_all("pad")
                if p.find("net") is not None and raw_geometry.net_name(p, table) == "GND"}
    pads = [p for f in raw_geometry.read_footprints(root) for p in f.pads if (f.reference, p.number) in gnd]
    assert pads
    items = si._copper_items(root, {"GND"})
    assert any(n.name == "zone" for n, _ in items)
    assert si._islands(root, items, pads) == []


def _pad_zone_islands(pad: str, at: tuple[float, float], layer: str = "F.Cu") -> list[str]:
    """``_islands`` for one zone whose only fill is a 0.1 mm square at ``at`` and one pad of footprint
    rotation 20 (the pad's own stored angle is board-absolute)."""
    from kicad_tools.sexp import parse_string

    x, y, d = at[0], at[1], 0.05
    fill = (f'(filled_polygon (layer "{layer}") (pts (xy {x - d} {y - d}) (xy {x + d} {y - d})'
            f' (xy {x + d} {y + d}) (xy {x - d} {y + d})))')
    zone = (f'(zone (net 1) (net_name "N") (layer "{layer}") (uuid "z") (fill yes)'
            f' (polygon (pts (xy -9 -9) (xy 9 -9) (xy 9 9) (xy -9 9))) {fill})')
    fp = f'(footprint "x" (layer "F.Cu") (at 0 0 20) (property "Reference" "P1") {pad})'
    root = parse_string(_TREE % (fp + zone))
    pads = [p for f in raw_geometry.read_footprints(root) for p in f.pads]
    return si._islands(root, si._copper_items(root, {"N"}), pads)


_RECT = '(pad "1" smd rect (at 0 0 30) (size 4 1) (layers "F.Cu") (net 1 "N"))'
_OVAL = '(pad "1" smd oval (at 0 0 30) (size 4 1) (layers "F.Cu") (net 1 "N"))'


@pytest.mark.parametrize("pad", [_RECT, _OVAL])
def test_a_fill_anchors_on_the_pad_turned_by_its_angle_not_the_opposite(pad: str) -> None:
    real = raw_geometry.place((0.0, 0.0), 30.0, (2.04, 0.0))  # just past the pad's long end
    wrong = raw_geometry.place((0.0, 0.0), -30.0, (2.04, 0.0))  # where the wrong rotation sign puts it
    assert _pad_zone_islands(pad, real) == []
    assert _pad_zone_islands(pad, wrong) == ["zone z (N)"]


def test_a_fill_on_a_rect_pads_corner_anchors() -> None:
    corner = raw_geometry.place((0.0, 0.0), 30.0, (2.02, 0.52))  # outside the inscribed ellipse
    assert _pad_zone_islands(_RECT, corner) == []
    assert _pad_zone_islands(_OVAL, corner) == ["zone z (N)"]


def test_a_padstack_pad_is_measured_by_its_copper_on_the_fills_layer() -> None:
    pad = ('(pad "1" thru_hole rect (at 0 0 30) (size 4 1) (drill 0.3) (layers "*.Cu") (net 1 "N")'
           ' (padstack (mode front_inner_back) (layer "Inner" (shape rect) (size 4 1))'
           ' (layer "B.Cu" (shape rect) (size 1 1))))')
    tip = raw_geometry.place((0.0, 0.0), 30.0, (2.04, 0.0))
    assert _pad_zone_islands(pad, tip, "F.Cu") == []
    assert _pad_zone_islands(pad, tip, "B.Cu") == ["zone z (N)"]


def test_a_circle_pad_anchors_a_fill_only_inside_its_real_diameter() -> None:
    pad = '(pad "1" smd circle (at 0 0) (size 1 2) (layers "F.Cu") (net 1 "N"))'  # KiCad draws 1 mm, the size x
    assert _pad_zone_islands(pad, (0.0, 0.9)) == ["zone z (N)"]
    assert _pad_zone_islands(pad, (0.0, 0.4)) == []


def test_a_padstack_layer_anchors_a_fill_at_its_own_offset() -> None:
    pad = ('(pad "1" thru_hole rect (at 0 0) (size 1 1) (drill 0.3 (offset 2 0)) (layers "*.Cu") (net 1 "N")'
           ' (padstack (mode custom) (layer "B.Cu" (shape rect) (size 1 1))))')  # the drill offset moves the front copper only
    assert _pad_zone_islands(pad, (2.0, 0.0), "B.Cu") == ["zone z (N)"]
    assert _pad_zone_islands(pad, (0.2, 0.0), "B.Cu") == []
    assert _pad_zone_islands(pad, (2.0, 0.0), "F.Cu") == []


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
        return parse_string(f'(kicad_pcb (version 20241229) (layers (0 "F.Cu" signal) (2 "B.Cu" signal)) (net 0 "") (net 1 "{net}") (footprint "x" (at 0 0)'
                            f' (property "Reference" "U1") {pads}))')

    def report(n: int) -> dict:
        items = [{"items": [{"uuid": f"p{i}"}, {"uuid": f"p{i + 1}"}], "description": "u"} for i in range(1, n + 1)]
        return {"violations": [], "unconnected_items": items}

    reports = {"src": report(1), "new": report(2)}
    monkeypatch.setattr(si, "_parse", lambda path: board("/OLD"))
    monkeypatch.setattr(si.kicad_cli, "run_drc", lambda path, **_kw: reports[str(path)])
    problem, _ = si._drc_problem(Path("src"), Path("new"), board("/NEW"), set(), set(), {"/OLD": "/NEW"})
    assert problem is not None and problem[1] == "DRC unconnected /NEW", problem


def _judged(monkeypatch, before: dict, after: dict, **kw):
    """``_drc_problem`` of an import that changes nothing, on hand-made reports; pads p1 to p3 are stored, others are not."""
    from kicad_tools.sexp import parse_string

    pads = "".join(f'(pad "{i}" smd rect (at {i} 0) (size 1 1) (layers "F.Cu") (net 1 "N") (uuid "p{i}"))' for i in (1, 2, 3))
    root = parse_string(f'(kicad_pcb (version 20241229) (layers (0 "F.Cu" signal) (2 "B.Cu" signal)) (net 0 "") (net 1 "N") (footprint "x" (at 0 0) (property "Reference" "U1") {pads}))')
    reports = {"src": before, "new": after}
    monkeypatch.setattr(si, "_parse", lambda path: root)
    monkeypatch.setattr(si.kicad_cli, "run_drc", lambda path, **_kw: {"violations": [], "unconnected_items": [], "schematic_parity": []} | reports[str(path)])
    return si._drc_problem(Path("src"), Path("new"), root, set(), set(), {}, **kw)[0]


def _error(*pads: str, kind: str = "clearance", severity: str = "error") -> dict:
    return {"type": kind, "severity": severity, "description": "d", "items": [{"uuid": p, "description": p, "pos": {"x": 1, "y": 1}} for p in pads]}


@pytest.mark.parametrize("part", ["violations", "schematic_parity"])
def test_an_error_that_replaces_another_of_its_type_refuses_the_import(monkeypatch, part: str) -> None:
    old, new = {part: [_error("p1", "p2")]}, {part: [_error("p1", "p3")]}
    assert _judged(monkeypatch, old, new, parity=True)[1:] == ("DRC clearance", "absent", ["p1", "p3"])
    assert _judged(monkeypatch, old, old, parity=True) is None


@pytest.mark.parametrize("side", ["before", "after"])
@pytest.mark.parametrize("cut", [{"violations": [_error("p1", kind="annular_width")] * 199}, {"unconnected_items": [_error("p1", "p2")] * 499},
                                 {"schematic_parity": [_error("p1", kind="extra_footprint")] * 199}])
def test_a_drc_list_kicad_cut_refuses_the_import(monkeypatch, cut: dict, side: str) -> None:
    with pytest.raises(checkpoint.Failed, match=r"at (199|499)") as refused:
        _judged(monkeypatch, *((cut, {}) if side == "before" else ({}, cut)), parity=True)
    assert refused.value.status == "incomplete"


def test_an_error_without_items_is_known_by_its_words(monkeypatch) -> None:
    """KiCad writes missing_footprint with an empty list of items; a project may set it to error."""
    c1, c2 = ({"schematic_parity": [{"type": "missing_footprint", "severity": "error", "description": f"Missing footprint {r}", "items": []}]} for r in ("C1", "C2"))
    assert _judged(monkeypatch, c1, c1, parity=True) is None
    assert _judged(monkeypatch, c1, c2, parity=True)[1:] == ("DRC missing_footprint", "absent", [])
