"""Build ticket 415: propose/confirm_reference_text_placement moves footprint reference texts to free slots.

Boards are the simple_led fixture (outline 136..161 x 77.5..97.5) with test footprints appended through the
write layer (tests.test_silk_overlap._board); every check below reads the saved revision's raw tokens.
"""

from __future__ import annotations

import uuid
from pathlib import Path

from shapely.geometry import Polygon, box

from boardproof import raw_geometry, silk_overlap, write_layer
from boardproof import reference_text_placement as rtp
from tests.test_silk_overlap import _board


def _uid(tag: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"issue-415/{tag}"))


def _fp(ref: str, at: tuple, text_at: tuple = (0, 0), size: float = 1.0, locked: bool = False) -> str:
    """A two-pad 0805-like footprint whose silk Reference sits on top of its pads (at its origin) by default."""
    pads = "".join(
        f'(pad "{n}" smd rect (at {x} 0 {at[2]}) (size 1 1.3) (layers "F.Cu" "F.Paste" "F.Mask") (uuid "{_uid(ref + n)}"))'
        for n, x in (("1", -1), ("2", 1))
    )
    return (
        f'(footprint "T:{ref}" {"(locked yes) " if locked else ""}(layer "F.Cu") (uuid "{_uid(ref)}") (at {at[0]} {at[1]} {at[2]})'
        f' (property "Reference" "{ref}" (at {text_at[0]} {text_at[1]} {at[2]}) (layer "F.SilkS") (uuid "{_uid(ref + "/ref")}")'
        f" (effects (font (size {size} {size}) (thickness 0.15))))"
        f"{pads})"
    )


def _ref_text(pcb: Path, ref: str):
    root = write_layer.load(pcb)
    for fp in (c for c in root.children if not c.is_atom and c.name == "footprint"):
        if raw_geometry.reference_of(fp) == ref:
            node = next(c for c in fp.children if not c.is_atom and c.name == "property" and str(c.values[0]) == "Reference")
            return fp, node
    raise AssertionError(ref)


def _outline(pcb: Path, ref: str) -> Polygon:
    """The moved text's box from silk_overlap's text reader, placed from the raw (at) tokens."""
    fp, node = _ref_text(pcb, ref)
    x, y, a = raw_geometry.at_of(fp, ref)
    tx, ty, _ = raw_geometry.at_of(node, ref)
    local, angle, half = silk_overlap._text_outline(node, ref)
    anchor = raw_geometry.place((x, y), a, (tx, ty))
    return Polygon([raw_geometry.place(anchor, angle, p) for p in local]).buffer(half)


def _pads(pcb: Path) -> list[Polygon]:
    out = []
    for fp in raw_geometry.read_footprints(write_layer.load(pcb)):
        for pad in fp.pads:
            w, h = pad.size_mm
            out.append(Polygon([raw_geometry.place(pad.at_mm, pad.angle_deg, c) for c in
                                ((-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2))]))
    return out


def _out(tmp_path: Path) -> Path:
    return tmp_path.parent / f"{tmp_path.name}_out"


def _apply(pcb: Path, refs: list[str], tmp_path: Path) -> tuple[dict, dict]:
    proposed = rtp.propose_reference_text_placement(pcb, refs, output_dir=_out(tmp_path))
    assert proposed["status"] == "proposed", proposed
    return proposed, rtp.confirm_reference_text_placement(pcb, proposed["revision_token"])


def test_text_on_its_pads_moves_clear_of_pads_and_silk_inside_the_edge(tmp_path):
    pcb = _board(tmp_path, "b", [_fp("R9", (148, 92, 0)), _fp("R8", (148, 89.5, 0), text_at=(0, 2.5))])
    proposed, done = _apply(pcb, ["R9"], tmp_path)
    assert done["status"] == "applied", done
    assert [m["reference"] for m in proposed["moved"]] == ["R9"]
    out = Path(done["output_pcb"])
    text = _outline(out, "R9")
    assert all(text.distance(p) >= 0.15 - 1e-9 for p in _pads(out))
    assert text.distance(_outline(out, "R8")) >= 0.15 - 1e-9
    assert box(136, 77.5, 161, 97.5).contains(text)
    assert raw_geometry.at_of(_ref_text(pcb, "R9")[1], "R9")[:2] == (0.0, 0.0)


def test_rotated_footprint_keeps_text_angle_and_clears_pads(tmp_path):
    pcb = _board(tmp_path, "r", [_fp("R9", (148, 87, 90))])
    _, done = _apply(pcb, ["R9"], tmp_path)
    out = Path(done["output_pcb"])
    assert raw_geometry.at_of(_ref_text(out, "R9")[1], "R9")[2] == 90.0
    assert all(_outline(out, "R9").distance(p) >= 0.15 - 1e-9 for p in _pads(out))


def test_text_with_no_free_position_is_reported_not_moved(tmp_path):
    pcb = _board(tmp_path, "n", [_fp("R9", (148, 87, 0), size=12)])
    before = pcb.read_bytes()
    result = rtp.propose_reference_text_placement(pcb, ["R9"], output_dir=_out(tmp_path))
    assert result["status"] == "nothing_to_do" and result["revision_token"] is None
    assert [u["reference"] for u in result["not_placed"]] == ["R9"]
    assert "no free position" in result["not_placed"][0]["reason"]
    assert pcb.read_bytes() == before


def test_locked_unknown_and_already_clear_texts_are_not_moved(tmp_path):
    pcb = _board(tmp_path, "l", [_fp("R9", (148, 87, 0), locked=True), _fp("R7", (148, 92, 0), text_at=(0, -2))])
    result = rtp.propose_reference_text_placement(pcb, ["R9", "R7", "X1"], output_dir=_out(tmp_path))
    reasons = {u["reference"]: u["reason"] for u in result["not_placed"]}
    assert "locked" in reasons["R9"] and "not found" in reasons["X1"]
    assert result["already_clear"] == ["R7"] and result["revision_token"] is None


def test_the_self_check_fires_on_a_corrupted_write(tmp_path, monkeypatch):
    pcb = _board(tmp_path, "c", [_fp("R9", (148, 92, 0))])
    proposed = rtp.propose_reference_text_placement(pcb, ["R9"], output_dir=_out(tmp_path))
    real = rtp._set_at
    monkeypatch.setattr(rtp, "_set_at", lambda node, x, y: real(node, x + 5, y))
    done = rtp.confirm_reference_text_placement(pcb, proposed["revision_token"])
    assert done["ok"] is False and done["code"] == "write_not_verified", done
    assert not (_out(tmp_path)).exists()


def test_the_self_check_fires_when_the_written_slot_is_not_clear(tmp_path, monkeypatch):
    """Kills: the confirm's re-plan guard (a slot written exactly as planned but not free)."""
    pcb = _board(tmp_path, "g", [_fp("R9", (148, 92, 0))])
    proposed = rtp.propose_reference_text_placement(pcb, ["R9"], output_dir=_out(tmp_path))
    monkeypatch.setitem(rtp._PENDING._entries[proposed["revision_token"]].payload["moved"][0], "after", [0.0, 0.0])
    done = rtp.confirm_reference_text_placement(pcb, proposed["revision_token"])
    assert done["ok"] is False and done["code"] == "write_not_verified", done
    assert "not clear" in done["reason"]


def test_the_self_check_fires_when_a_top_level_node_is_added(tmp_path, monkeypatch):
    """Kills: the node-count guard in _verify (review of a0f174f)."""
    from kicad_tools.sexp import parse_string

    pcb = _board(tmp_path, "n2", [_fp("R9", (148, 92, 0))])
    proposed = rtp.propose_reference_text_placement(pcb, ["R9"], output_dir=_out(tmp_path))
    real = write_layer.save

    def corrupt(root, path):
        root.append(parse_string('(gr_line (start 140 80) (end 141 80) (stroke (width 0.1) (type solid)) (layer "F.Fab"))'))
        return real(root, path)

    monkeypatch.setattr(rtp.write_layer, "save", corrupt)
    done = rtp.confirm_reference_text_placement(pcb, proposed["revision_token"])
    assert done["ok"] is False and done["code"] == "write_not_verified", done
    assert "node counts" in done["reason"]


def test_non_pad_mask_shapes_block_their_side(tmp_path):
    """A mask opening that is no pad (an fp_rect on F.Mask) is not measured, so no front text is placed."""
    mask = ('(fp_rect (start -3 -3) (end 3 3) (stroke (width 0.1) (type solid)) (fill yes) (layer "F.Mask")'
            f' (uuid "{_uid("mask")}"))')
    pcb = _board(tmp_path, "m", [_fp("R9", (148, 92, 0))[:-1] + mask + ")"])
    result = rtp.propose_reference_text_placement(pcb, ["R9"], output_dir=_out(tmp_path))
    assert result["revision_token"] is None
    assert "F.Mask" in result["not_placed"][0]["reason"], result


def test_a_zone_on_both_masks_blocks_the_front_text(tmp_path):
    """Kills: dropping the F&B.Mask branch of _mask_item (delta review of ce7f9f1)."""
    zone = (f'(zone (net 0) (net_name "") (layers "F&B.Mask") (uuid "{_uid("zone")}") (hatch edge 0.5)'
            ' (connect_pads (clearance 0)) (min_thickness 0.25) (fill (thermal_gap 0.5) (thermal_bridge_width 0.5))'
            ' (polygon (pts (xy 137 78) (xy 139 78) (xy 139 80) (xy 137 80))))')
    pcb = _board(tmp_path, "z", [_fp("R9", (148, 92, 0)), zone])
    result = rtp.propose_reference_text_placement(pcb, ["R9"], output_dir=_out(tmp_path))
    assert result["revision_token"] is None
    assert "F.Mask" in result["not_placed"][0]["reason"], result


def test_kicad_drc_finds_no_silk_finding_on_the_moved_text(tmp_path):
    """Fail-open item 7: KiCad's own DRC agrees the moved text clears pads, silk and the edge."""
    from boardproof import kicad_cli

    pcb = _board(tmp_path, "k", [_fp("R9", (148, 92, 0)), _fp("R8", (148, 89.5, 0), text_at=(0, 2.5))])
    silk = {"silk_over_copper", "silk_overlap", "silk_edge_clearance"}
    text_uuid = _uid("R9/ref")

    def hits(board: Path) -> list:
        report = kicad_cli.run_drc(board)
        return [v for v in report["violations"] if v["type"] in silk and any(i.get("uuid") == text_uuid for i in v["items"])]

    assert hits(pcb), "the fixture must start with the text on its pads"
    _, done = _apply(pcb, ["R9"], tmp_path)
    assert hits(Path(done["output_pcb"])) == []
