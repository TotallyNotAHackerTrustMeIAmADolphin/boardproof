"""Build ticket 415: propose/confirm_reference_text_placement moves footprint reference texts to free slots.

Boards are the simple_led fixture (outline 136..161 x 77.5..97.5) with test footprints appended through the
write layer (tests.test_silk_overlap._board); every check below reads the saved revision's raw tokens.
"""

from __future__ import annotations

import math
import uuid
from collections import Counter
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from shapely.geometry import Polygon, box

from boardproof import checkpoint, drc_compare, kicad_cli, raw_geometry, silk_overlap, silk_text_proof, write_layer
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
    """What KiCad draws for a two-character 1 mm reference ("R9"), placed from the raw (at) tokens: the box pcbnew
    10.0.9 returns for the text (PCB_TEXT.GetEffectiveTextShape().BBox() without stroke), plus half the stroke."""
    fp, node = _ref_text(pcb, ref)
    x, y, a = raw_geometry.at_of(fp, ref)
    tx, ty, angle = raw_geometry.at_of(node, ref)
    anchor = raw_geometry.place((x, y), a, (tx, ty))
    corners = [(-0.849, -0.6), (0.849, -0.6), (0.849, 0.6), (-0.849, 0.6)]
    return Polygon([raw_geometry.place(anchor, angle, p) for p in corners]).buffer(0.075)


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


def _silk_hits(board: Path, *uuids: str) -> list[str]:
    """KiCad's silk findings that name one of ``uuids`` (every silk finding without any)."""
    codes = {"silk_over_copper", "silk_overlap", "silk_edge_clearance"}
    return sorted(v["type"] for v in kicad_cli.run_drc(board)["violations"]
                  if v["type"] in codes and (not uuids or any(i.get("uuid") in uuids for i in v["items"])))


def test_a_text_leaves_a_mask_opening_that_is_no_pad(tmp_path):
    """Issue 520: an fp_rect on F.Mask is an obstacle like a pad; before, it blocked every text of its side."""
    mask = ('(fp_rect (start -3 -3) (end 3 3) (stroke (width 0.1) (type solid)) (fill yes) (layer "F.Mask")'
            f' (uuid "{_uid("mask")}"))')
    pcb = _board(tmp_path, "m", [_fp("R9", (148, 90, 0))[:-1] + mask + ")"])
    assert _silk_hits(pcb, _uid("R9/ref"))
    _, done = _apply(pcb, ["R9"], tmp_path)
    out = Path(done["output_pcb"])
    assert _outline(out, "R9").distance(box(145, 87, 151, 93)) >= 0.15
    assert _silk_hits(out, _uid("R9/ref")) == []


def test_a_zone_on_both_masks_is_an_obstacle(tmp_path):
    """Kills: dropping the F&B.Mask name (a zone that opens both masks right above the part)."""
    zone = (f'(zone (net 0) (net_name "") (layers "F&B.Mask") (uuid "{_uid("zone")}") (hatch edge 0.5)'
            ' (connect_pads (clearance 0)) (min_thickness 0.25) (fill (thermal_gap 0.5) (thermal_bridge_width 0.5))'
            ' (polygon (pts (xy 144 86) (xy 152 86) (xy 152 91.2) (xy 144 91.2))))')
    pcb = _board(tmp_path, "z", [_fp("R9", (148, 92, 0)), zone])
    scene = rtp._Scene(write_layer.load(pcb))
    plan = rtp._Plan(scene, 0.15, {})
    assert plan.place(scene.texts[_uid("R9/ref")])
    assert plan.moved[_uid("R9/ref")][1].distance(box(144, 86, 152, 91.2)) >= 0.15


def test_kicad_drc_finds_no_silk_finding_on_the_moved_text(tmp_path):
    """Fail-open item 7: KiCad's own DRC agrees the moved text clears pads, silk and the edge."""
    pcb = _board(tmp_path, "k", [_fp("R9", (148, 92, 0)), _fp("R8", (148, 89.5, 0), text_at=(0, 2.5))])
    silk = {"silk_over_copper", "silk_overlap", "silk_edge_clearance"}
    text_uuid = _uid("R9/ref")

    def hits(board: Path) -> list:
        report = kicad_cli.run_drc(board)
        return [v for v in report["violations"] if v["type"] in silk and any(i.get("uuid") == text_uuid for i in v["items"])]

    assert hits(pcb), "the fixture must start with the text on its pads"
    _, done = _apply(pcb, ["R9"], tmp_path)
    assert hits(Path(done["output_pcb"])) == []


# --- issue 520: every silk text KiCad's DRC names, proved by the DRC before and after ------------------------------


def _text(kind: str, tag: str, content: str, at: tuple, more: str = "", layer: str = "F.SilkS") -> str:
    head = f'(property "{kind}" "{content}"' if kind[0].isupper() else f'(fp_text {kind} "{content}"'
    return (f'{head} (at {at[0]} {at[1]} {at[2] if len(at) > 2 else 0}) (layer "{layer}") {more} (uuid "{_uid(tag)}")'
            " (effects (font (size 1 1) (thickness 0.15))))")


def _with(fp: str, *extra: str) -> str:
    return fp[:-1] + "".join(extra) + ")"


def _board_text(tag: str, content: str, at: tuple) -> str:
    return (f'(gr_text "{content}" (at {at[0]} {at[1]} 0) (layer "F.SilkS") (uuid "{_uid(tag)}")'
            " (effects (font (size 1 1) (thickness 0.15))))")


def test_without_refs_every_named_text_moves_and_the_counts_are_kicads(tmp_path):
    """A Reference and a Value on pads and a board-level text beside them (which used to block
    the whole side); the counts equal two DRC runs made by this test, and the source stays as it was."""
    pcb = _board(tmp_path, "all", [
        _fp("R9", (148, 92, 0)),
        _with(_fp("R8", (142, 94.5, 0), text_at=(0, -2)), _text("Value", "R8/val", "10k", (0, 0))),
        _fp("R7", (155, 92, 0), text_at=(0, -2)),
        _board_text("note", "REV A", (148, 94.5)),
    ])
    source = pcb.read_bytes()
    before = _silk_hits(pcb)
    proposed = rtp.propose_reference_text_placement(pcb, output_dir=_out(tmp_path))
    assert proposed["status"] == "proposed", proposed
    assert {(m["reference"], m["text"]) for m in proposed["moved"]} == {("R9", "Reference"), ("R8", "Value")}
    done = rtp.confirm_reference_text_placement(pcb, proposed["revision_token"])
    assert done["status"] == "applied", done
    after = _silk_hits(Path(done["output_pcb"]))
    assert before and after == []
    for drc in (proposed["drc"], done["drc"]):
        assert sum(drc["before"].values()) == sum(drc["removed"].values()) == len(before)
        assert sum(drc["after"].values()) == drc["new"] == 0 and drc["cut_off_at_kicads_cap"] == []
    assert pcb.read_bytes() == source


def test_only_the_position_tokens_change(tmp_path):
    pcb = _board(tmp_path, "tok", [_fp("R9", (148, 92, 37))])
    _, done = _apply(pcb, ["R9"], tmp_path)
    old, new = write_layer.load(pcb), write_layer.load(Path(done["output_pcb"]))
    at = _ref_text(Path(done["output_pcb"]), "R9")[1].find_child("at").values
    node = next(c for f in old.children if f.name == "footprint" for c in f.children if raw_geometry.direct_uuid(c) == _uid("R9/ref"))
    assert at[:2] != node.find_child("at").values[:2] and at[2] == node.find_child("at").values[2]
    write_layer.set_number(node.find_child("at"), 0, at[0])
    write_layer.set_number(node.find_child("at"), 1, at[1])
    assert write_layer.serialise(old) == write_layer.serialise(new)


def test_a_turned_part_on_the_back_is_cleared_in_kicads_eyes(tmp_path):
    back = _fp("R9", (148, 87, 30)).replace("F.", "B.").replace("(thickness 0.15))", "(thickness 0.15)) (justify mirror)")
    pcb = _board(tmp_path, "back", [back])
    assert _silk_hits(pcb, _uid("R9/ref"))
    proposed = rtp.propose_reference_text_placement(pcb, output_dir=_out(tmp_path))
    assert proposed["moved"][0]["layer"] == "B.SilkS"
    done = rtp.confirm_reference_text_placement(pcb, proposed["revision_token"])
    assert _silk_hits(Path(done["output_pcb"])) == []


def test_free_text_is_nudged_or_reported_but_never_carried_away(tmp_path):
    """A pin label just over the edge of its pad moves less than 0.5 mm; one on the middle of a pad has no spot that near."""
    pcb = _board(tmp_path, "free", [_with(
        _fp("R9", (148, 90, 0), text_at=(0, -2)),
        _text("user", "near", "K", (1.75, 0)), _text("user", "deep", "A", (-1, 0)))])
    result = rtp.propose_reference_text_placement(pcb, output_dir=_out(tmp_path), clearance_mm=0.05)
    assert [m["uuid"] for m in result["moved"]] == [_uid("near")], result
    move = result["moved"][0]
    assert 0 < math.dist(move["before"], move["after"]) <= 0.5 + 1e-6
    assert [n["uuid"] for n in result["not_placed"]] == [_uid("deep")]
    assert "0.5 mm" in result["not_placed"][0]["reason"]


def test_hidden_absent_and_off_silk_references_are_reported(tmp_path):
    hidden = _fp("R1", (140, 90, 0)).replace('(layer "F.SilkS")', '(layer "F.SilkS") (hide yes)', 1)
    fab = _fp("R2", (146, 90, 0)).replace('(property "Reference" "R2" (at 0 0 0) (layer "F.SilkS")', '(property "Reference" "R2" (at 0 0 0) (layer "F.Fab")')
    pcb = _board(tmp_path, "rep", [hidden, fab, _fp("REF**", (154, 90, 0), text_at=(0, -2), size=0.5)])
    found = rtp._reference_report(write_layer.load(pcb))
    assert found["hidden"][-1:] == ["R1"] and "R2" in found["not_on_silk_layer"] and found["missing_or_unannotated"][-1:] == ["REF**"]
    result = rtp.propose_reference_text_placement(pcb, ["R1", "R2"], output_dir=_out(tmp_path))
    assert result["references"] == found and result["status"] == "nothing_to_do"
    assert [n["reason"] for n in result["not_placed"]] == ["the reference text is hidden", "the reference text is not on a silk layer"]


def test_a_locked_text_stays_and_does_not_lock_its_footprint(tmp_path):
    pcb = _board(tmp_path, "lock", [_with(_fp("R9", (148, 92, 0)), _text("user", "lt", "A", (-1, 0), more="(locked yes)"))])
    result = rtp.propose_reference_text_placement(pcb, output_dir=_out(tmp_path))
    assert [m["reference"] for m in result["moved"]] == ["R9"]
    assert [(n["uuid"], n["reason"]) for n in result["not_placed"]] == [(_uid("lt"), "the text is locked")]


def test_kicad_overrules_a_slot_this_module_thinks_free(tmp_path):
    """An item this module does not measure lies on the first slot; the DRC objects and the next one is taken."""
    pcb = _board(tmp_path, "over", [_fp("R9", (148, 90, 0)), (
        f'(gr_text_box "X" (start 144 86) (end 152 89.2) (margins 0.1 0.1 0.1 0.1) (layer "F.SilkS") (uuid "{_uid("tb")}")'
        ' (effects (font (size 1 1) (thickness 0.15))) (border yes) (stroke (width 0.15) (type solid)))')])
    judged = []
    real = rtp._judge

    def spy(*args):
        judged.append(real(*args))
        return judged[-1]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(rtp, "_judge", spy)
        patch.setattr(rtp.drawn_text, "needs_plot", lambda node: False)  # else KiCad's plot measures the text box
        result = rtp.propose_reference_text_placement(pcb, output_dir=_out(tmp_path))
    assert judged[0][1], "the first plan must meet an objection, else this test proves nothing"
    assert result["status"] == "proposed" and result["drc"]["new"] == 0 and result["drc"]["after"]["silk_overlap"] == 0
    assert [n["item"] for n in result["not_measured"]] == ["gr_text_box"]


def _lattice(ref: str, vertical: bool) -> str:
    lines = "".join(
        f'(fp_line (start {a} {b}) (end {c} {d}) (stroke (width 0.1) (type solid)) (layer "F.SilkS") (uuid "{_uid(f"{ref}{i}")}"))'
        for i in range(15) for a, b, c, d in [((i * 0.4, 0, i * 0.4, 6) if vertical else (0, i * 0.4, 6, i * 0.4))])
    return (f'(footprint "T:{ref}" (layer "F.Cu") (uuid "{_uid(ref)}") (at 138 79 0) {_text("Reference", ref + "/ref", ref, (0, 0), layer="F.Fab")}{lines})')


def test_the_removed_count_is_exact_above_kicads_cap(tmp_path):
    """225 crossings of two lattices fill KiCad's 199-entry list and push the overlap of R7's and R8's texts out of it;
    the tool finds, clears and counts it all the same. The expected counts come from the board without the lattices."""
    parts = [_fp("R9", (148, 92, 0)), _fp("R8", (155, 92, 0), text_at=(0, -2)), _fp("R7", (155, 95.5, 0), text_at=(0, -5.2))]
    texts = [_uid(f"R{n}/ref") for n in (7, 8, 9)]
    (tmp_path / "exact").mkdir()
    (tmp_path / "cap").mkdir()
    exact = Counter(_silk_hits(_board(tmp_path / "exact", "exact", parts), *texts))
    pcb = _board(tmp_path / "cap", "cap", [_lattice("L1", True), _lattice("L2", False), *parts])
    assert exact["silk_overlap"] == 1 and "silk_overlap" not in _silk_hits(pcb, *texts), "the cap must hide the overlap"
    result = rtp.propose_reference_text_placement(pcb, output_dir=_out(tmp_path))
    assert result["drc"]["cut_off_at_kicads_cap"] == ["silk_overlap"]
    assert result["drc"]["before"]["silk_overlap"] == result["drc"]["after"]["silk_overlap"] == 199
    assert +Counter(result["drc"]["removed"]) == exact and result["not_placed"] == []
    done = rtp.confirm_reference_text_placement(pcb, result["revision_token"])
    assert +Counter(done["drc"]["removed"]) == exact


def test_an_excluded_finding_does_not_make_its_text_a_target(tmp_path, monkeypatch):
    pcb = _board(tmp_path, "excl", [_fp("R9", (148, 92, 0))])
    real = silk_text_proof.run

    def excluded(*args):
        found = real(*args)
        return silk_text_proof.Findings(Counter({(c, "exclusion", i): n for (c, _, i), n in found.counts.items()}), found.capped, found.ignored, found.errors)

    monkeypatch.setattr(silk_text_proof, "run", excluded)
    result = rtp.propose_reference_text_placement(pcb, output_dir=_out(tmp_path))
    assert result["status"] == "nothing_to_do" and result["drc"]["before"]["silk_over_copper"] == 2


def test_a_switched_off_check_is_named(tmp_path):
    pcb = _board(tmp_path, "off", [_fp("R9", (148, 92, 0))])
    write_layer.save_project({"board": {"design_settings": {"rule_severities": {"silk_over_copper": "ignore"}}}, "meta": {"version": 3}},
                             pcb.with_suffix(".kicad_pro"))
    result = rtp.propose_reference_text_placement(pcb, output_dir=_out(tmp_path))
    assert result["status"] == "nothing_to_do" and result["drc"]["ignored_by_the_project"] == ["silk_over_copper"]


def test_no_drc_means_incomplete(tmp_path, monkeypatch):
    pcb = _board(tmp_path, "nodrc", [_fp("R9", (148, 92, 0))])

    def gone(*_args, **_kwargs):
        raise kicad_cli.KicadCliError("no kicad-cli")

    monkeypatch.setattr(silk_text_proof.kicad_cli, "run_drc", gone)
    result = rtp.propose_reference_text_placement(pcb, output_dir=_out(tmp_path))
    assert result["status"] == "incomplete" and "no kicad-cli" in result["reason"]


def test_the_self_check_fires_when_anything_else_moves(tmp_path, monkeypatch):
    """Kills: the token-by-token comparison (a pad shifted along with the text)."""
    pcb = _board(tmp_path, "pad", [_fp("R9", (148, 92, 0))])
    proposed = rtp.propose_reference_text_placement(pcb, ["R9"], output_dir=_out(tmp_path))
    real = rtp._apply

    def corrupt(root, moved):
        real(root, moved)
        pad = next(c for f in root.children if f.name == "footprint" for c in f.children if raw_geometry.direct_uuid(c) == _uid("R91"))
        write_layer.set_number(pad.find_child("at"), 0, -1.01)

    monkeypatch.setattr(rtp, "_apply", corrupt)
    done = rtp.confirm_reference_text_placement(pcb, proposed["revision_token"])
    assert done["ok"] is False and done["code"] == "write_not_verified" and "more than the moved texts" in done["reason"], done
    assert not _out(tmp_path).exists()


def _fake(counts: dict, capped: tuple = ()) -> silk_text_proof.Findings:
    listed = [{"type": kind, "severity": severity, "description": "", "items": [{"uuid": i, "description": i, "pos": {"x": 1, "y": 1}} for i in items]}
              for (kind, severity, items), n in counts.items() for _ in range(n) if kind != "unconnected_items"]
    errors = drc_compare.judged_run({"violations": listed}, Path("x.kicad_pcb"), parse_string("(kicad_pcb)"), exempt=capped)
    return silk_text_proof.Findings(Counter(counts), capped, (), errors)


def _judged(monkeypatch, before: dict, after: dict, capped: tuple = ()):
    monkeypatch.setattr(silk_text_proof, "run", lambda *_: _fake(after, capped))
    was = _fake(before)
    return rtp._judge(Path("x.kicad_pcb"), ["t"], was, silk_text_proof.naming(was, ["t"]), set())


def test_the_comparison_counts_per_type_what_names_no_moved_text(monkeypatch):
    """KiCad pairs unconnected items differently from run to run: the same number is no change, more refuses."""
    open_ab, open_ac = ("unconnected_items", "error", ("a", "b")), ("unconnected_items", "error", ("a", "c"))
    text = ("silk_overlap", "warning", ("s", "t"))
    drc, objections = _judged(monkeypatch, {open_ab: 1, text: 2}, {open_ac: 1})
    assert objections == {} and drc["removed"]["silk_overlap"] == 2 and drc["new"] == 0
    with pytest.raises(rtp._Refused, match="unconnected_items"):
        _judged(monkeypatch, {open_ab: 1}, {open_ab: 1, open_ac: 1})
    with pytest.raises(rtp._Refused, match="silk_overlap"):
        _judged(monkeypatch, {}, {("silk_overlap", "warning", ("p", "q")): 1})
    assert _judged(monkeypatch, {open_ab: 1}, {open_ab: 1, open_ac: 1}, ("unconnected_items",))[1] == {}


def test_an_error_that_replaces_another_of_its_type_and_names_no_moved_text_refuses(monkeypatch):
    old, new = ("clearance", "error", ("a", "b")), ("clearance", "error", ("a", "c"))
    with pytest.raises(rtp._Refused, match="1 error.*clearance"):
        _judged(monkeypatch, {old: 1}, {new: 1})
    assert _judged(monkeypatch, {old: 1, new: 1}, {new: 1})[1] == {}


def test_a_cut_list_of_errors_or_open_links_refuses_and_a_cut_silk_list_does_not(tmp_path, monkeypatch):
    pcb = _board(tmp_path, "cut", [_fp("R9", (148, 92, 0))])

    def listed(kind: str, count: int, severity: str = "error") -> list[dict]:
        return [{"type": kind, "severity": severity, "description": "", "items": [{"uuid": f"n{i}", "description": "", "pos": {"x": i, "y": 1}}]} for i in range(count)]

    report = {"violations": listed("silk_overlap", 199, "error"), "unconnected_items": []}
    monkeypatch.setattr(silk_text_proof.kicad_cli, "run_drc", lambda _p: report)
    assert silk_text_proof.run(pcb, set()).capped == ("silk_overlap",)
    for change, name in (({"violations": listed("clearance", 499)}, "clearance at 499"), ({"unconnected_items": listed("unconnected_items", 499)}, "unconnected_items at 499")):
        monkeypatch.setattr(silk_text_proof.kicad_cli, "run_drc", lambda _p, change=change: report | change)
        with pytest.raises(checkpoint.Failed, match=name):
            silk_text_proof.run(pcb, set())


def test_a_finding_of_any_kind_on_a_moved_text_is_an_objection(monkeypatch):
    old, other = ("silk_overlap", "warning", ("s", "t")), ("text_on_edge_cuts", "error", ("t",))
    assert _judged(monkeypatch, {old: 1}, {old: 1})[1] == {"t": ["silk_overlap"]}  # not new, but the move did not help
    assert _judged(monkeypatch, {}, {other: 1})[1] == {"t": ["text_on_edge_cuts"]}
    assert _judged(monkeypatch, {other: 1}, {other: 1})[1] == {}  # it was there before


def test_a_finding_the_user_excluded_moves_nothing():
    found = _fake({("silk_overlap", "exclusion", ("s", "t")): 1})
    assert silk_text_proof.naming(found, ["t"], excluded=False) == Counter() != silk_text_proof.naming(found, ["t"])


def test_one_text_at_the_cap_refuses(monkeypatch):
    full = _fake({("silk_overlap", "warning", ("s", "t")): 1}, ("silk_overlap",))
    asked = []
    monkeypatch.setattr(silk_text_proof, "_run_near", lambda _pcb, texts, _items: asked.append(texts) or full)
    with pytest.raises(silk_text_proof.Capped):
        silk_text_proof.of_texts(Path("x"), ["t", "u", "v"], full, None)
    assert asked == [["t", "u", "v"], ["t"]]


def test_a_part_under_the_new_spot_is_avoided_or_named(tmp_path):
    """A slot over another part's courtyard is taken only when no other is free, and the result names the part."""
    yard = '(fp_rect (start -{0} -{1}) (end {0} {1}) (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd") (uuid "{2}"))'
    bare = (f'(footprint "T:U1" (layer "F.Cu") (uuid "{_uid("U1")}") (at 148 87.5 0) '
            + _text("Reference", "U1/ref", "U1", (0, 0), layer="F.Fab"))
    small = _board(tmp_path, "yard", [_fp("R9", (148, 92, 0)), bare + yard.format(3, 3.5, _uid("y1")) + ")"])
    scene = rtp._Scene(write_layer.load(small))
    plan = rtp._Plan(scene, 0.15, {})
    assert plan.place(scene.texts[_uid("R9/ref")]) and plan.moved[_uid("R9/ref")][2] == []
    full = _board(tmp_path, "yard2", [_fp("R9", (148, 92, 0)), bare + yard.format(12, 12, _uid("y1")) + ")"])
    scene = rtp._Scene(write_layer.load(full))
    plan = rtp._Plan(scene, 0.15, {})
    assert plan.place(scene.texts[_uid("R9/ref")]) and plan.moved[_uid("R9/ref")][2] == ["U1"]


@pytest.mark.parametrize(("setup", "own", "blocked"), [
    ("(tenting (front yes) (back yes))", "", (0, 0)), ("(tenting front back)", "", (0, 0)), ("", "", (0, 0)),
    ("(tenting (front yes) (back yes))", "(tenting (front no) (back yes))", (1, 0)),
    ("(tenting (front yes) (back yes))", "(tenting (front none) (back none))", (0, 0)),
    ("", "(tenting none)", (0, 0)), ("", "(tenting front)", (0, 0)), ("(tenting none)", "(tenting front)", (0, 1)),  # issue 779
    ("(pcbplotparams (viasonmask yes))", "", (1, 1)),
])
def test_only_an_open_via_is_an_obstacle(tmp_path, setup, own, blocked):
    pcb = _board(tmp_path, "via", [])
    root = write_layer.load(pcb)
    old = root.find_child("setup")
    if old is not None:
        root.remove(old)
    root.append(parse_string(f"(setup {setup} (pad_to_mask_clearance 0))"))
    base = {layer: len(g) for layer, g in rtp._Scene(root).blocked.items()}
    root.append(parse_string(f'(via (at 150 85) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") {own} (net 0) (uuid "{_uid("v")}"))'))
    now = rtp._Scene(root).blocked
    assert tuple(len(now[layer]) - base[layer] for layer in ("F.SilkS", "B.SilkS")) == blocked


def test_a_via_whose_tenting_is_not_read_is_kept_away_from_and_named(tmp_path):
    root = write_layer.load(_board(tmp_path, "odd", []))
    base = {layer: len(g) for layer, g in rtp._Scene(root).blocked.items()}
    root.append(parse_string(f'(via (at 150 85) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (tenting (front maybe)) (net 0) (uuid "{_uid("v")}"))'))
    scene = rtp._Scene(root)
    assert [len(scene.blocked[layer]) - base[layer] for layer in ("F.SilkS", "B.SilkS")] == [1, 1]
    [first, second] = [n for n in scene.not_measured if n["item"] == "via"]
    assert [first["layer"], second["layer"]] == ["F.SilkS", "B.SilkS"] and first["uuid"] == _uid("v") and "counted as open" in first["reason"]


def test_the_stackups_silk_layer_is_not_a_silk_item(tmp_path):
    """Issue 520: silk_overlap took (setup (stackup (layer "F.SilkS" ...))) for board-level silk it cannot measure."""
    root = write_layer.load(_board(tmp_path, "stack", []))
    old = root.find_child("setup")
    if old is not None:
        root.remove(old)
    root.append(parse_string('(setup (stackup (layer "F.SilkS" (type "Top Silk Screen"))) (pad_to_mask_clearance 0))'))
    assert not [n for n in silk_overlap._read(root)[1] if n["kind"] == "setup"]


# --- issue 520, first review ---------------------------------------------------------------------------------------


def _propose(pcb: Path, tmp_path: Path, refs: list[str] | None = None, **more) -> dict:
    return rtp.propose_reference_text_placement(pcb, refs, output_dir=_out(tmp_path), **more)


@pytest.mark.parametrize("token", ["", '(tstamp "{0}")'])
def test_a_text_without_a_uuid_is_reported_never_dropped(tmp_path, token):
    """KiCad gives such a text a uuid of its own on load, so its findings cannot be matched to it by uuid."""
    uid = _uid("R9/ref")
    pcb = _board(tmp_path, "nouuid", [_fp("R9", (148, 92, 0)).replace(f'(uuid "{uid}")', token.format(uid))])
    for refs in (None, ["R9"]):
        result = _propose(pcb, tmp_path, refs)
        assert result["status"] == "nothing_to_do" and result["drc"]["before"]["silk_over_copper"] == 2
        assert [(n["reference"], n["text"]) for n in result["not_placed"]] == [("R9", "Reference")]
        assert "no uuid" in result["not_placed"][0]["reason"]
        assert sum(result["drc"]["without_footprint_text"].values()) == 0


def test_every_text_with_a_shared_uuid_is_reported(tmp_path):
    shared = _uid("R9/ref")
    pcb = _board(tmp_path, "dup", [_fp("R9", (148, 92, 0)), _fp("R8", (155, 92, 0)).replace(_uid("R8/ref"), shared)])
    result = _propose(pcb, tmp_path)
    assert result["moved"] == [] and [n["reference"] for n in result["not_placed"]] == ["R9", "R8"]
    assert all("same uuid" in n["reason"] for n in result["not_placed"])
    assert sum(result["drc"]["without_footprint_text"].values()) == 0


def _silk_rule(pcb: Path, value: str) -> None:
    pcb.with_suffix(".kicad_dru").write_text(
        f"""(version 1)\n(rule "wide" (condition "A.Type == 'Text' && B.Type == 'Graphic'") (constraint silk_clearance (min {value})))\n""",
        encoding="utf-8")


def test_the_reach_at_the_cap_follows_the_projects_silk_clearance(tmp_path):
    """The scratch copy that beats the cap keeps silk as far away as any silk clearance of the project reaches."""
    pcb = _board(tmp_path, "reach", [_lattice("L1", True), _lattice("L2", False), _fp("R9", (148, 92, 0))])
    assert silk_text_proof.reach_mm(pcb) == 2.0
    _silk_rule(pcb, "3mm")
    assert silk_text_proof.reach_mm(pcb) == 4.0
    _silk_rule(pcb, "150mil")
    assert silk_text_proof.reach_mm(pcb) == pytest.approx(4.81)
    _silk_rule(pcb, "wide")
    with pytest.raises(silk_text_proof.Capped, match="silk_clearance"):
        silk_text_proof.reach_mm(pcb)
    pcb.with_suffix(".kicad_dru").unlink()
    write_layer.save_project({"board": {"design_settings": {"rules": {"min_silk_clearance": 5.0}}}, "meta": {"version": 3}}, pcb.with_suffix(".kicad_pro"))
    assert silk_text_proof.reach_mm(pcb) == 6.0


def test_a_far_silk_line_is_seen_at_the_cap(tmp_path, monkeypatch):
    """Kills: a trimmed copy that ignores the reach. The line lies 2.5 mm below R9's text, inside a 3 mm rule."""
    line = f'(gr_line (start 145 95.3) (end 151 95.3) (stroke (width 0.1) (type solid)) (layer "F.SilkS") (uuid "{_uid("far")}"))'
    pcb = _board(tmp_path, "far", [_lattice("L1", True), _lattice("L2", False), _fp("R9", (148, 92, 0)), line])
    text = _uid("R9/ref")
    full = _fake({}, ("silk_overlap",))
    monkeypatch.setattr(silk_text_proof, "reach_mm", lambda _pcb: 4.0)
    kept = []
    monkeypatch.setattr(silk_text_proof, "run", lambda board, _stored: kept.append(silk_text_proof.stored_uuids(write_layer.load(board))) or _fake({}))
    silk_text_proof.of_texts(pcb, [text], full, rtp._silk_items)
    monkeypatch.setattr(silk_text_proof, "reach_mm", lambda _pcb: 2.0)
    silk_text_proof.of_texts(pcb, [text], full, rtp._silk_items)
    assert [_uid("far") in k for k in kept] == [True, False]
    assert all(_uid("L10") not in k for k in kept)


def _silk_box(at: tuple) -> str:
    return (f'(gr_text_box "X" (start {at[0]} {at[1]}) (end {at[2]} {at[3]}) (margins 0.1 0.1 0.1 0.1) (layer "F.SilkS") (uuid "{_uid("tb")}")'
            ' (effects (font (size 1 1) (thickness 0.15))) (border yes) (stroke (width 0.15) (type solid)))')


def test_a_text_kicad_names_is_not_called_clear(tmp_path, monkeypatch):
    """Kills: `solved` in _solve. The text box is not measured, so R9's text looks free where it stands."""
    monkeypatch.setattr(rtp.drawn_text, "needs_plot", lambda node: False)  # else KiCad's plot measures it
    pcb = _board(tmp_path, "named", [_fp("R9", (148, 92, 0), text_at=(0, -2.5)), _silk_box((146, 88.3, 150, 90.5))])
    assert _silk_hits(pcb, _uid("R9/ref"))
    result = _propose(pcb, tmp_path)
    assert result["already_clear"] == [] and [m["reference"] for m in result["moved"]] == ["R9"]


def test_a_named_text_that_cannot_be_measured_is_reported(tmp_path):
    turned = _text("user", "ftb", "K", (-1, 0)).replace("(font ", '(font (face "Arial") ')
    pcb = _board(tmp_path, "ftb", [_with(_fp("R9", (148, 92, 0), text_at=(0, -2.5)), turned)])
    assert _silk_hits(pcb, _uid("ftb"))
    result = _propose(pcb, tmp_path)
    assert _uid("ftb") in [n["uuid"] for n in result["not_placed"]], result
    assert sum(result["drc"]["without_footprint_text"].values()) == 0


def test_an_unmeasured_text_is_reported_when_kicads_list_is_cut_off(tmp_path, monkeypatch):
    face = _with(_fp("R9", (148, 92, 0), text_at=(0, -2.5)), _text("user", "tt", "K", (0, 5)).replace("(font ", '(font (face "Arial") '))
    pcb = _board(tmp_path, "tt", [face])
    monkeypatch.setattr(silk_text_proof, "run", lambda *_: _fake({}, ("silk_overlap",)))
    monkeypatch.setattr(silk_text_proof, "of_texts", lambda *_: Counter())
    result = _propose(pcb, tmp_path)
    assert [n["uuid"] for n in result["not_placed"]] == [_uid("tt")] and "cut off" in result["not_placed"][0]["reason"]


def test_findings_without_footprint_text_are_counted_apart(tmp_path):
    graphic = '(fp_line (start -1 0) (end -0.6 0) (stroke (width 0.12) (type solid)) (layer "F.SilkS") (uuid "{0}"))'.format(_uid("gl"))
    pcb = _board(tmp_path, "apart", [_with(_fp("R9", (148, 92, 0)), graphic)])
    result = _propose(pcb, tmp_path)
    only = len(_silk_hits(pcb)) - len(_silk_hits(pcb, _uid("R9/ref")))
    assert only >= 1 and sum(result["drc"]["without_footprint_text"].values()) == only


def test_a_knockout_text_is_reported(tmp_path):
    pcb = _board(tmp_path, "ko", [_fp("R9", (148, 92, 0)).replace('(layer "F.SilkS")', '(layer "F.SilkS" knockout)')])
    result = _propose(pcb, tmp_path)
    assert result["moved"] == [] and "knockout" in result["not_placed"][0]["reason"]


def test_the_result_names_the_part_a_text_now_lies_over(tmp_path):
    """Fields and free text alike: a neighbour's courtyard starts right of the label's pad, and one covers the board."""
    def yard(x0, x1):
        return (f'(footprint "T:U1" (layer "F.Cu") (uuid "{_uid("U1")}") (at 148 90 0) {_text("Reference", "U1/ref", "U1", (0, 0), layer="F.Fab")}'
                f' (fp_rect (start {x0} -12) (end {x1} 12) (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd") (uuid "{_uid("y")}")))')

    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    label = _board(tmp_path / "a", "label", [_with(_fp("R9", (148, 90, 0), text_at=(0, -2)), _text("user", "near", "K", (1.75, 0))), yard(2.6, 9)])
    result = _propose(label, tmp_path, clearance_mm=0.05)
    assert [(m["uuid"], m.get("over_courtyard_of")) for m in result["moved"]] == [(_uid("near"), ["U1"])]
    field = _board(tmp_path / "b", "field", [_fp("R9", (148, 90, 0)), yard(-12, 12)])
    assert [m.get("over_courtyard_of") for m in _propose(field, tmp_path)["moved"]] == [["U1"]]


def test_silk_on_both_sides_at_once_is_an_obstacle(tmp_path):
    """pcbnew writes "*.SilkS" for a zone on both silk layers."""
    zone = (f'(zone (net 0) (net_name "") (layers "*.SilkS") (uuid "{_uid("sz")}") (hatch edge 0.5)'
            ' (connect_pads (clearance 0)) (min_thickness 0.25) (fill (thermal_gap 0.5) (thermal_bridge_width 0.5))'
            ' (polygon (pts (xy 144 86) (xy 152 86) (xy 152 91.2) (xy 144 91.2))))')
    scene = rtp._Scene(write_layer.load(_board(tmp_path, "sz", [zone])))
    assert [(i["layer"], i["geom"].bounds) for i in scene.silk if i["uuid"] == _uid("sz")] == [
        ("F.SilkS", (144, 86, 152, 91.2)), ("B.SilkS", (144, 86, 152, 91.2))]


def test_mask_margin_drill_offset_and_opened_tracks_are_obstacles(tmp_path):
    offset = (f'(footprint "T:H1" (layer "F.Cu") (uuid "{_uid("H1")}") (at 140 94 0) {_text("Reference", "H1/ref", "H1", (0, 0), layer="F.Fab")}'
              f' (pad "1" thru_hole rect (at 0 0) (size 1 1) (drill 0.4 (offset 0.3 0)) (layers "*.Cu" "*.Mask") (solder_mask_margin 0.2) (uuid "{_uid("hp")}")))')
    track = f'(segment (start 146 94) (end 150 94) (width 0.4) (layers "F.Cu" "F.Mask") (net 0) (uuid "{_uid("seg")}"))'
    root = write_layer.load(_board(tmp_path, "obst", []))
    base = len(rtp._Scene(root).blocked["F.SilkS"])
    root.append(parse_string(track))
    root.append(parse_string(offset))
    added = [g.bounds for g in rtp._Scene(root).blocked["F.SilkS"][base - 6:] if g.bounds[1] > 93]
    assert sorted(tuple(round(v, 3) for v in b) for b in added) == [(139.6, 93.3, 141.0, 94.7), (145.8, 93.8, 150.2, 94.2)]


_FACE = '(font (face "Arial") '


@pytest.mark.parametrize("token", ["", '(tstamp "{0}")'])
def test_an_unmeasurable_text_without_a_uuid_is_reported_and_its_findings_are_its_own(tmp_path, token):
    uid = _uid("R9/ref")
    pcb = _board(tmp_path, "face", [_fp("R9", (148, 92, 0)).replace(f'(uuid "{uid}")', token.format(uid)).replace("(font ", _FACE)])
    result = _propose(pcb, tmp_path)
    assert result["status"] == "nothing_to_do" and result["drc"]["before"]["silk_over_copper"] == 2
    assert [(n["reference"], n["text"], n["uuid"]) for n in result["not_placed"]] == [("R9", "property", "")]
    assert "not measured" in result["not_placed"][0]["reason"] and "TrueType" in result["not_placed"][0]["reason"]
    assert sum(result["drc"]["without_footprint_text"].values()) == 0


def test_a_finding_at_a_texts_position_that_names_no_text_is_counted_apart(tmp_path):
    """The text's anchor is the centre of pad 1, and neither has a uuid: only the finding's own item tells them apart."""
    line = f'(fp_line (start -1.4 0.5) (end -0.6 0.5) (stroke (width 0.12) (type solid)) (layer "F.SilkS") (uuid "{_uid("across")}"))'
    fp = _with(_fp("R9", (148, 92, 0), text_at=(-1, 0)), line)
    for tag in ("R9/ref", "R91"):
        fp = fp.replace(f'(uuid "{_uid(tag)}")', "")
    pcb = _board(tmp_path, "samespot", [fp])
    result = _propose(pcb, tmp_path)
    assert _silk_hits(pcb, _uid("across")).count("silk_over_copper") == 1
    assert result["drc"]["without_footprint_text"]["silk_over_copper"] == 1
    assert [(n["reference"], n["uuid"]) for n in result["not_placed"]] == [("R9", "")]


@pytest.mark.parametrize("layers", ['"*.SilkS"', '"F.SilkS" "B.SilkS"', '"F&B.Mask"'])
def test_a_rule_area_is_no_silk_and_no_mask_opening(tmp_path, layers):
    """A rule area draws nothing: KiCad reports no silk finding on a text over it."""
    area = (f'(zone (net 0) (net_name "") (layers {layers}) (uuid "{_uid("area")}") (hatch edge 0.5) (connect_pads (clearance 0))'
            ' (min_thickness 0.25) (keepout (tracks not_allowed) (vias not_allowed) (pads allowed) (copperpour not_allowed) (footprints allowed))'
            ' (fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon (pts (xy 136.5 78) (xy 160.5 78) (xy 160.5 97) (xy 136.5 97))))')
    pcb = _board(tmp_path, "area", [_fp("R9", (148, 92, 0)), area])
    _, done = _apply(pcb, None, tmp_path)
    assert done["status"] == "applied" and [m["reference"] for m in done["moved"]] == ["R9"]
    assert _silk_hits(Path(done["output_pcb"]), _uid("R9/ref")) == []


def test_every_unmeasurable_text_with_a_shared_uuid_is_reported(tmp_path):
    shared = _uid("R9/ref")
    parts = [_fp("R9", (148, 92, 0)), _fp("R8", (155, 92, 0)).replace(_uid("R8/ref"), shared)]
    result = _propose(_board(tmp_path, "dupface", [p.replace("(font ", _FACE) for p in parts]), tmp_path)
    assert [(n["reference"], n["uuid"]) for n in result["not_placed"]] == [("R9", shared), ("R8", shared)]
    assert sum(result["drc"]["without_footprint_text"].values()) == 0


_ODD_UUIDS = [str.upper, lambda u: u.replace("-", ""), lambda u: "{" + u + "}", lambda _: "R9-ref", lambda _: "5A1B2C3D"]


@pytest.mark.parametrize("form", _ODD_UUIDS, ids=["upper", "undashed", "braces", "invalid", "timestamp"])
def test_a_text_whose_uuid_kicad_reads_differently_is_reported(tmp_path, form):
    """KiCad reports such a uuid in another form or makes up a new one, so no finding can be matched to the text by it."""
    own = form(_uid("R9/ref"))
    line = f'(fp_line (start -0.5 0) (end 0.5 0) (stroke (width 0.12) (type solid)) (layer "F.SilkS") (uuid "{_uid("thru")}"))'
    fp = _with(_fp("R9", (148, 92, 0)), line).replace(_uid("R9/ref"), own)
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    pcb = _board(tmp_path / "a", "odd", [fp, _silk_box((146, 88.3, 150, 90.5))])
    for refs in (None, ["R9"]):
        result = _propose(pcb, tmp_path, refs)
        assert result["status"] == "nothing_to_do" and result["already_clear"] == [], result
        assert [(n["reference"], n["uuid"]) for n in result["not_placed"]] == [("R9", own)]
        assert "form KiCad reports" in result["not_placed"][0]["reason"]
    total = len(_silk_hits(pcb))
    named = sum(any("Reference field" in i["description"] for i in v["items"]) for v in kicad_cli.run_drc(pcb)["violations"] if v["type"].startswith("silk_"))
    assert named >= 2 and sum(result["drc"]["without_footprint_text"].values()) == total - named
    face = _propose(_board(tmp_path / "b", "oddface", [_fp("R9", (148, 92, 0)).replace(_uid("R9/ref"), own).replace("(font ", _FACE)]), tmp_path)
    assert [(n["reference"], n["uuid"]) for n in face["not_placed"]] == [("R9", own)]
    assert sum(face["drc"]["without_footprint_text"].values()) == 0


_BOX = (146, 88.3, 150, 90.5)


@pytest.mark.parametrize("second", ['(tstamp "{0}")', '(uuid "{0}")', '(uuid "")', '(uuid "urn:uuid:{1}")', '(uuid "{{{1}")', '(uuid "{1}")'],
                         ids=["tstamp", "uuid", "empty", "urn", "brace", "same"])
def test_a_text_with_two_id_tokens_is_reported(tmp_path, second):
    """KiCad takes the last one, and makes up a new uuid when it cannot read that, so its findings need not name the first."""
    own = f'(uuid "{_uid("R9/ref")}")'
    both = own + second.format(_uid("second"), _uid("R9/ref"))
    line = f'(fp_line (start -0.5 0) (end 0.5 0) (stroke (width 0.12) (type solid)) (layer "F.SilkS") (uuid "{_uid("thru")}"))'
    boards = {"pads": [_fp("R9", (148, 92, 0))], "over": [_fp("R9", (148, 92, 0), text_at=(0, -2.5)), _silk_box(_BOX)],
              "line": [_with(_fp("R9", (148, 92, 0)), line), _silk_box(_BOX)]}
    for name, items in boards.items():
        (tmp_path / name).mkdir()
        result = _propose(_board(tmp_path / name, name, [i.replace(own, both) for i in items]), tmp_path, None if name == "pads" else ["R9"])
        assert result["status"] == "nothing_to_do" and result["already_clear"] == [], (name, result)
        assert [n["reference"] for n in result["not_placed"]] == ["R9"] and "not stored as one uuid" in result["not_placed"][0]["reason"]
        if name == "pads":
            assert sum(result["drc"]["without_footprint_text"].values()) == 0


def test_an_empty_uuid_before_the_real_one_is_not_called_missing(tmp_path):
    uid = _uid("R9/ref")
    result = _propose(_board(tmp_path, "empty", [_fp("R9", (148, 92, 0)).replace(f'(uuid "{uid}")', f'(uuid "") (uuid "{uid}")')]), tmp_path)
    assert result["moved"] == [] and ["not stored as one uuid" in n["reason"] for n in result["not_placed"]] == [True]


@pytest.mark.parametrize("form", ["urn:uuid:{0}", "{{{0}", "{0}}}", "{1}", "{2}"], ids=["urn", "open", "close", "dash", "underscore"])
def test_a_uuid_only_python_reads_is_none_to_kicad(tmp_path, form):
    """KiCad makes up a new uuid for such a text, so the text that stores the plain form shares it with nobody."""
    uid = _uid("R9/ref")
    odd = form.format(uid, uid.replace("-", "", 1), uid.replace("-", "_"))
    pcb = _board(tmp_path, "py", [_fp("R9", (148, 92, 0)), _fp("R8", (155, 92, 0)).replace(_uid("R8/ref"), odd)])
    named = {i["uuid"] for v in kicad_cli.run_drc(pcb)["violations"] for i in v["items"] if i["description"].startswith("Reference field of R8")}
    assert named and uid not in named
    result = _propose(pcb, tmp_path)
    assert [m["reference"] for m in result["moved"]] == ["R9"] and [n["reference"] for n in result["not_placed"]] == ["R8"]


@pytest.mark.parametrize(("token", "read"), [
    ('(uuid "{0}")', "{1}"), ('(tstamp "{0}")', "{1}"), ('(uuid "5A1B2C3D")', "00000000-0000-0000-0000-00005a1b2c3d"),
    ('(uuid "{{{0}}}")', "{1}"), ('(uuid "{2}")', "{1}"), ('(uuid "{{{2}}}")', "{1}"),
    ("(tstamp 5E102030)", "00000000-0000-0000-0000-00005e102030"), ('(tstamp "5A1B")', "00000000-0000-0000-0000-000000005a1b"), ('(uuid "x") (tstamp "{0}")', "{1}")])
def test_the_scratch_uuid_is_the_one_kicad_reads(tmp_path, token, read):
    uid = _uid("R9/ref")
    pcb = _board(tmp_path, "read", [_fp("R9", (148, 92, 0)).replace(f'(uuid "{uid}")', token.format(uid.upper(), uid, uid.replace("-", "")))])
    want = read.format("", uid)
    assert want in {i["uuid"] for v in kicad_cli.run_drc(pcb)["violations"] for i in v["items"]}
    assert silk_text_proof.give_uuids([_ref_text(pcb, "R9")[1]]) == {want}


@pytest.mark.parametrize(("node", "shared"), [('(uuid "{0}")', _uid("R9/ref")), ('(tstamp "{0}")', _uid("R9/ref")),
                                              ('(uuid "5A1B2C3D")', "00000000-0000-0000-0000-00005a1b2c3d"),
                                              ("(tstamp 5E102030)", "00000000-0000-0000-0000-00005e102030")])
def test_two_texts_kicad_gives_the_same_uuid_are_both_reported(tmp_path, node, shared):
    """The file spells the uuid in two ways; KiCad reads both as one, so a finding naming it names no single text."""
    other = _fp("R8", (155, 92, 0)).replace(f'(uuid "{_uid("R8/ref")}")', node.format(shared.upper()))
    result = _propose(_board(tmp_path, "spelt", [_fp("R9", (148, 92, 0)).replace(_uid("R9/ref"), shared), other]), tmp_path)
    reasons = {n["reference"]: n["reason"] for n in result["not_placed"]}
    assert result["moved"] == [] and sorted(reasons) == ["R8", "R9"] and "same uuid" in reasons["R9"]
    assert sum(result["drc"]["without_footprint_text"].values()) == 0


# --- issue 558: show_hidden, allow_rotate, relocation refinement --------------------------------


def _hidden_fp(ref: str, at: tuple, text_at: tuple = (0, 0), layer: str = "F.SilkS", hide: str = "(hide yes)") -> str:
    pads = "".join(
        f'(pad "{n}" smd rect (at {x} 0 {at[2]}) (size 1 1.3) (layers "F.Cu" "F.Paste" "F.Mask") (uuid "{_uid(ref + n)}"))'
        for n, x in (("1", -1), ("2", 1))
    )
    return (
        f'(footprint "T:{ref}" (layer "F.Cu") (uuid "{_uid(ref)}") (at {at[0]} {at[1]} {at[2]})'
        f' (property "Reference" "{ref}" (at {text_at[0]} {text_at[1]} {at[2]}) (layer "{layer}") {hide} (uuid "{_uid(ref + "/ref")}")'
        f' (effects (font (size 1.0 1.0) (thickness 0.15))))'
        f'{pads})'
    )


def test_show_hidden_default_leaves_hidden_reference_in_not_placed(tmp_path):
    pcb = _board(tmp_path, "h0", [_hidden_fp("R9", (148, 92, 0))])
    res = rtp.propose_reference_text_placement(pcb, ["R9"], output_dir=_out(tmp_path))
    assert res["status"] == "nothing_to_do"
    assert [n["reference"] for n in res["not_placed"]] == ["R9"]
    assert "hidden" in res["not_placed"][0]["reason"]


def test_show_hidden_unhides_and_places_hidden_silk_reference(tmp_path):
    pcb = _board(tmp_path, "h1", [_hidden_fp("R9", (148, 92, 0))])
    proposed = rtp.propose_reference_text_placement(pcb, ["R9"], output_dir=_out(tmp_path), show_hidden=True)
    assert proposed["status"] == "proposed", proposed
    assert proposed["moved"][0]["reference"] == "R9"
    assert proposed["moved"][0]["shown"] is True
    assert "R9" in proposed["references"]["hidden"]
    done = rtp.confirm_reference_text_placement(pcb, proposed["revision_token"])
    assert done["status"] == "applied", done
    out = Path(done["output_pcb"])
    assert not silk_overlap._hidden(_ref_text(out, "R9")[1])
    assert silk_overlap._hidden(_ref_text(pcb, "R9")[1])
    assert all(_outline(out, "R9").distance(p) >= 0.15 - 1e-9 for p in _pads(out))


def test_show_hidden_unhides_already_clear_reference(tmp_path):
    pcb = _board(tmp_path, "hclear", [_hidden_fp("R9", (148, 92, 0), text_at=(0, -3))])
    proposed = rtp.propose_reference_text_placement(pcb, ["R9"], output_dir=_out(tmp_path), show_hidden=True)
    assert proposed["status"] == "proposed", proposed
    assert proposed["moved"][0]["shown"] is True
    assert proposed["moved"][0]["before"] == proposed["moved"][0]["after"]
    done = rtp.confirm_reference_text_placement(pcb, proposed["revision_token"])
    assert done["status"] == "applied", done
    assert not silk_overlap._hidden(_ref_text(Path(done["output_pcb"]), "R9")[1])


def test_show_hidden_refuses_hidden_reference_on_fab_layer(tmp_path):
    pcb = _board(tmp_path, "hfab", [_hidden_fp("R9", (148, 92, 0), layer="F.Fab")])
    res = rtp.propose_reference_text_placement(pcb, ["R9"], output_dir=_out(tmp_path), show_hidden=True)
    assert res["status"] == "nothing_to_do"
    assert res["not_placed"][0]["reference"] == "R9"
    assert "not on a silk layer" in res["not_placed"][0]["reason"]


def test_self_check_fires_when_unhide_is_dropped(tmp_path, monkeypatch):
    pcb = _board(tmp_path, "hbad", [_hidden_fp("R9", (148, 92, 0))])
    proposed = rtp.propose_reference_text_placement(pcb, ["R9"], output_dir=_out(tmp_path), show_hidden=True)
    monkeypatch.setattr(rtp, "_unhide", lambda node: False)
    done = rtp.confirm_reference_text_placement(pcb, proposed["revision_token"])
    assert done["ok"] is False and done["code"] == "write_not_verified", done
    assert "still hidden" in done["reason"]


def test_allow_rotate_places_long_reference_at_90_degrees_and_verifies(tmp_path):
    # Two vertical silk walls leave a narrow vertical slot beside R1234 where horizontal text cannot fit.
    # At 0 deg, "R1234" is wider than ~4.5 mm; at 90 deg it is only ~1.4 mm wide.
    fp = _fp("R1234", (148, 87, 0))
    walls = [
        f'(gr_line (start {x} 78.5) (end {x} 96.5) (stroke (width 0.2) (type solid)) (layer "F.SilkS") (uuid "{_uid("wall" + str(x))}"))'
        for x in (145.6, 150.4)
    ]
    # Also block above/below outside the corridor near the footprint.
    caps = [
        f'(gr_line (start 145.6 {y}) (end 150.4 {y}) (stroke (width 0.2) (type solid)) (layer "F.SilkS") (uuid "{_uid("cap" + str(y))}"))'
        for y in (81.5, 92.5)
    ]
    pcb = _board(tmp_path, "rot", [fp, *walls, *caps])
    no_rot = rtp.propose_reference_text_placement(pcb, ["R1234"], output_dir=_out(tmp_path), allow_rotate=False)
    assert no_rot["status"] == "nothing_to_do", no_rot
    assert [n["reference"] for n in no_rot["not_placed"]] == ["R1234"]

    proposed = rtp.propose_reference_text_placement(pcb, ["R1234"], output_dir=_out(tmp_path), allow_rotate=True)
    assert proposed["status"] == "proposed", proposed
    move = proposed["moved"][0]
    assert move["angle_before"] == 0.0 and move["angle_after"] == 90.0
    done = rtp.confirm_reference_text_placement(pcb, proposed["revision_token"])
    assert done["status"] == "applied", done
    assert raw_geometry.at_of(_ref_text(Path(done["output_pcb"]), "R1234")[1], "R1234")[2] == 90.0


def test_self_check_fires_when_angle_change_is_dropped(tmp_path, monkeypatch):
    fp = _fp("R1234", (148, 87, 0))
    walls = [
        f'(gr_line (start {x} 78.5) (end {x} 96.5) (stroke (width 0.2) (type solid)) (layer "F.SilkS") (uuid "{_uid("w2" + str(x))}"))'
        for x in (145.6, 150.4)
    ]
    caps = [
        f'(gr_line (start 145.6 {y}) (end 150.4 {y}) (stroke (width 0.2) (type solid)) (layer "F.SilkS") (uuid "{_uid("c2" + str(y))}"))'
        for y in (81.5, 92.5)
    ]
    pcb = _board(tmp_path, "rotbad", [fp, *walls, *caps])
    proposed = rtp.propose_reference_text_placement(pcb, ["R1234"], output_dir=_out(tmp_path), allow_rotate=True)
    assert proposed["status"] == "proposed", proposed
    monkeypatch.setattr(rtp, "_set_angle", lambda node, angle: None)
    done = rtp.confirm_reference_text_placement(pcb, proposed["revision_token"])
    assert done["ok"] is False and done["code"] == "write_not_verified", done
    assert "angle" in done["reason"]


def test_invalid_boolean_flags_return_error(tmp_path):
    pcb = _board(tmp_path, "badbool", [_fp("R9", (148, 92, 0))])
    assert rtp.propose_reference_text_placement(pcb, ["R9"], show_hidden="yes")["status"] == "error"
    assert rtp.propose_reference_text_placement(pcb, ["R9"], allow_rotate=1)["status"] == "error"


def test_solve_relocation_refinement_is_order_independent():
    """When A's first slot is B's only free slot (and A has a backup slot), both A and B are placed in either order."""
    from types import SimpleNamespace

    from shapely.geometry import box as sbox

    board = sbox(0, 0, 20, 20)
    shared = (5.0, 5.0)
    backup = (15.0, 5.0)

    def mk_text(uid: str, ref: str, slots: list[tuple[float, float]]):
        t = SimpleNamespace(
            uid=uid, ref=ref, layer="F.SilkS", field=True, index=0 if ref == "A" else 1,
            pose=(0.0, 0.0, 0.0), at=(0.0, 0.0), angle=0.0, was_hidden=False,
            placed=lambda anchor, angle=None: sbox(anchor[0] - 0.5, anchor[1] - 0.5, anchor[0] + 0.5, anchor[1] + 0.5),
            geom=sbox(-0.5, -0.5, 0.5, 0.5),
            _slots=slots,
        )
        return t

    a = mk_text("uA", "A", [shared, backup])
    b = mk_text("uB", "B", [shared])

    class _FakePlan(rtp._Plan):
        def _slots(self, text, angle=None):
            yield from text._slots

    from shapely import STRtree

    for order in (["uA", "uB"], ["uB", "uA"]):
        scene = SimpleNamespace(
            board=board,
            fixed={"F.SilkS": STRtree([])},
            moving={"F.SilkS": (STRtree([]), [])},
            courtyards={"F.SilkS": []},
            texts={"uA": a, "uB": b},
        )
        plan = _FakePlan(scene, 0.15, {})
        rest = rtp._solve(plan, order, {"uA": [{"uB"}], "uB": [{"uA"}]})
        assert rest == [], f"order={order} failed to place all: moved={list(plan.moved)}"
        assert set(plan.moved) == {"uA", "uB"}



# --- audit 761 ----------------------------------------------------------------------------------


@pytest.mark.parametrize("refs", [["R9"], None])
def test_show_hidden_names_a_hidden_reference_it_cannot_measure(tmp_path, refs):
    fp = _hidden_fp("R9", (148, 92, 0)).replace("(size 1.0 1.0) ", "")
    pcb = _board(tmp_path, "hunm", [fp, _fp("R8", (148, 100, 0))])
    res = rtp.propose_reference_text_placement(pcb, refs, output_dir=_out(tmp_path), show_hidden=True)
    reasons = {n["reference"]: n["reason"] for n in res["not_placed"]}
    assert reasons.get("R9", "").startswith("not measured"), res


def test_an_objected_angle_stays_barred_across_a_rounding_difference():
    from types import SimpleNamespace

    plan = SimpleNamespace(barred={"u": [(0.0, 0.0, 0.0)]})
    text = SimpleNamespace(uid="u", field=True)
    assert rtp._Plan._is_barred(plan, text, (0.0, 0.0), 1e-9)


def _fake_solve(slots: dict, order: list[str], angles: list[float] | None = None):
    """``_solve`` over unit squares; ``slots`` maps a text uid to {angle: [anchor, ...]}."""
    from types import SimpleNamespace

    from shapely import STRtree
    from shapely.geometry import box as sbox

    def square(anchor, angle=None):
        return sbox(anchor[0] - 0.5, anchor[1] - 0.5, anchor[0] + 0.5, anchor[1] + 0.5)

    texts = {
        uid: SimpleNamespace(uid=uid, ref=uid, layer="F.SilkS", field=True, index=i, pose=(0.0, 0.0, 0.0), at=(0.0, 0.0),
                             angle=0.0, was_hidden=False, placed=square, geom=square((0.0, 0.0)))
        for i, uid in enumerate(slots)
    }

    class _FakePlan(rtp._Plan):
        def _angles(self, text):
            return angles or [0.0]

        def _slots(self, text, angle=None):
            yield from slots[text.uid].get(angle, [])

    scene = SimpleNamespace(board=sbox(-1, -1, 30, 30), fixed={"F.SilkS": STRtree([])}, moving={"F.SilkS": (STRtree([]), [])},
                            courtyards={"F.SilkS": []}, texts=texts)
    plan = _FakePlan(scene, 0.15, {})
    return plan, rtp._solve(plan, order, {uid: [{"nobody"}] for uid in texts})


def test_relocation_puts_back_a_blocker_that_has_no_other_slot():
    plan, rest = _fake_solve({"uA": {0.0: [(5.0, 5.0)]}, "uB": {0.0: [(5.0, 5.0)]}}, ["uA", "uB"])
    assert rest == ["uB"] and set(plan.moved) == {"uA"} and plan.moved["uA"][0] == (5.0, 5.0)


def test_relocation_slot_budget_is_per_angle():
    off_board = [(100.0 + i, 100.0) for i in range(60)]
    plan, rest = _fake_solve(
        {"uA": {0.0: [(5.0, 5.0), (15.0, 5.0)]}, "uB": {0.0: off_board, 90.0: [(5.0, 5.0)]}}, ["uA", "uB"], [0.0, 90.0])
    assert rest == [] and set(plan.moved) == {"uA", "uB"}


def test_the_mcp_tool_forwards_show_hidden_and_allow_rotate(monkeypatch):
    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets import placement

    mcp = MCPServer("test")
    placement.build(mcp)
    seen = {}

    def fake(pcb_path, refs, output_dir, clearance_mm, **kw):
        seen.update(kw)
        return {"status": "nothing_to_do"}

    monkeypatch.setattr(rtp, "propose_reference_text_placement", fake)
    tools = {t.name: t for t in mcp._tool_manager.list_tools()}
    tools["propose_reference_text_placement"].fn(pcb_path="a.kicad_pcb", show_hidden=True, allow_rotate=True)
    assert seen == {"show_hidden": True, "allow_rotate": True}
