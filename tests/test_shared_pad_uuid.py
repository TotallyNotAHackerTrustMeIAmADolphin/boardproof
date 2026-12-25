"""Pads and other copper items that share a uuid are separate items (issue 575), as in the KiCad demos CM5_MINIMA_3 and
RoyalBlue54L-Feather. No item is judged, or moved, in place of the other one with its uuid."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import board_groups, changed_copper, kicad_cli, measured_clearance, raw_geometry, track_widening, verify_board, write_layer
from boardproof import pad_stitching_vias as psv
from boardproof import testpoint_placement as tpp
from tests import test_shared_item_uuid as shared
from tests import test_testpoint_placement as tps

ONE = "abcdef00-0000-4000-8000-0000000000a1"
XS = (139.0, 142.0, 145.0, 148.0)  # four pads in a row, 3 mm apart


def _pads(ids, *, ref: str = "J9", net: str = "OTHER", y: float = 94.0, xs=XS, uid: str | None = None, layers: str = '"F.Cu" "F.Mask"') -> str:
    pads = " ".join(f'(pad "1" smd rect (at {x - xs[0]} 0) (size 1 1) (layers {layers}) (net {tps.NETS[net]} "{net}") {own})'
                    for x, own in zip(xs, (i if i.startswith("(") else f'(uuid "{i}")' for i in ids), strict=True))
    return (f'(footprint "x:shield" (layer "F.Cu") (uuid "{uid or tps.uid(ref)}") (at {xs[0]} {y}) '
            f'(property "Reference" "{ref}" (at 0 -2 0) (layer "F.Fab") (uuid "{tps.uid(ref + "/r")}")) {pads})')


def _beside(x: float, net: str = "SIG", y: float = 94.0) -> tuple[str, str]:
    """A short track 0.05 mm beside the pad at ``x``, and its uuid."""
    [text] = tps.seg(net, (x + 0.65, y - 0.4), (x + 0.65, y + 0.4), width=0.2)
    return text, tps.uid(f"{net}{(x + 0.65, y - 0.4)}{(x + 0.65, y + 0.4)}F.Cu")


def _hits(out: dict) -> list[dict]:
    assert out["status"] == "complete", out
    return out["violations"]


# --- check_changed_copper --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("near", range(4))
def test_each_pad_with_the_named_uuid_is_checked(tmp_path: Path, near: int) -> None:
    text, track = _beside(XS[near])
    pcb = tps.board(tmp_path, _pads([ONE] * 4), text)
    [hit] = _hits(out := changed_copper.check_changed_copper(pcb, uuids=[ONE]))
    assert out["summary"]["changed_items"] == 4 and hit["other"]["uuid"] == track and hit["distance_mm"] == 0.05
    assert hit["changed"] == {"uuid": ONE, "kind": "pad", "net": "OTHER", "owner": "J9 pad 1", "at_mm": [XS[near], 94.0], "items_with_uuid": 4}
    assert "at_mm" not in hit["other"]
    assert any(ONE in n and "4 items" in n for n in out["notes"]), out["notes"]
    [back] = _hits(changed_copper.check_changed_copper(pcb, uuids=[track]))  # and from the other side
    assert back["other"] == hit["changed"]
    [same] = _hits(changed_copper.check_changed_copper(pcb, uuids=[tps.uid("J9")]))  # and through the footprint
    assert same["changed"] == hit["changed"]
    kicad = [v for v in kicad_cli.run_drc(pcb)["violations"] if v["type"] == "clearance"]
    assert len(kicad) == 1 and {i["uuid"] for i in kicad[0]["items"]} == {ONE, track}


def test_a_track_too_near_to_two_pads_of_one_uuid_gives_two_rows(tmp_path: Path) -> None:
    [text] = tps.seg("SIG", (XS[0], 94.65), (XS[1], 94.65), width=0.2)
    pcb = tps.board(tmp_path, _pads([ONE] * 4), text)
    assert sorted(v["changed"]["at_mm"][0] for v in _hits(changed_copper.check_changed_copper(pcb, uuids=[ONE]))) == [XS[0], XS[1]]


@pytest.mark.parametrize("ids", [
    (f'(uuid "{ONE}")', f'(uuid "{ONE.upper()}")'),
    (f'(uuid "{ONE}")', f'(tstamp "{ONE}")'),
    (f'(uuid "{ONE}")', f'(uuid "{tps.uid("else")}") (uuid "{ONE}")'),  # KiCad takes the last one
    (f'(uuid "{ONE}")', f'(uuid "{ONE}") (uuid "{tps.uid("else")}")'),
], ids=["capitals", "tstamp", "last-of-two", "first-of-two"])
@pytest.mark.parametrize("name", [ONE, ONE.upper()], ids=["small", "large"])
@pytest.mark.parametrize("near", [0, 1])
def test_a_named_uuid_finds_the_item_in_every_form_kicad_reads(tmp_path: Path, ids: tuple, name: str, near: int) -> None:
    text, _track = _beside(XS[near])
    pcb = tps.board(tmp_path, _pads(ids, xs=XS[:2]), text)
    out = changed_copper.check_changed_copper(pcb, uuids=[name])
    assert len(_hits(out)) == 1 and out["summary"]["changed_items"] == 2, out


def test_items_of_two_kinds_with_one_uuid_are_both_checked(tmp_path: Path) -> None:
    text, _track = _beside(XS[1])
    pcb = tps.board(tmp_path, _pads([tps.uid("a"), tps.uid("b")], xs=XS[:2]), text.replace(_track, ONE), tps.seg("GND", (150, 94), (152, 94))[0].replace(
        tps.uid("GND(150, 94)(152, 94)F.Cu"), ONE), _beside(XS[0])[0])
    out = changed_copper.check_changed_copper(pcb, uuids=[ONE])
    assert out["summary"]["changed_items"] == 2 and [v["other"]["uuid"] for v in _hits(out)] == [tps.uid("b")], out


@pytest.mark.parametrize("order", [1, -1])
def test_unquoted_uuids_that_read_as_one_number_stay_two_items(tmp_path: Path, order: int) -> None:
    """The parser reads both as an infinite number; KiCad loads them as two uuids."""
    ids = ["(uuid 5E1234)", "(uuid 6E2345)"][::order]
    text, track = _beside(XS[0])
    pcb = tps.board(tmp_path, _pads(ids, xs=XS[:2]), text)
    [hit] = _hits(changed_copper.check_changed_copper(pcb, uuids=[track]))
    assert hit["other"]["uuid"] == ids[0][6:-1] and hit["other"]["owner"] == "J9 pad 1", hit
    kicad = [v for v in kicad_cli.run_drc(pcb)["violations"] if v["type"] == "clearance"]
    assert len(kicad) == 1 and any(i["uuid"].endswith(ids[0][6:-1].lower()) for i in kicad[0]["items"]), kicad


def test_a_uuid_equal_to_the_name_made_up_for_an_item_without_one_is_refused(tmp_path: Path) -> None:
    """Two items under one key would be one item, and the violation of the first would go unseen."""
    text, track = _beside(XS[0])
    n = sum(c.name == "pad" for fp in write_layer.load(tps.board(tmp_path / "count")).children if fp.name == "footprint" for c in fp.children if not c.is_atom)
    pcb = tps.board(tmp_path, _pads(["(locked no)", f'(uuid "no-uuid-{n}")'], xs=XS[:2]), text)
    out = changed_copper.check_changed_copper(pcb, uuids=[track])
    assert out["status"] == "error" and "read as one" in out["reason"], out


def _pieces(boxes) -> str:
    return " ".join(f'(filled_polygon (layer "F.Cu") (pts (xy {a} {b}) (xy {c} {b}) (xy {c} {d}) (xy {a} {d})))' for a, b, c, d in boxes)


@pytest.mark.parametrize("turn", [1, -1])
def test_a_zone_is_judged_by_its_nearest_piece_of_fill(tmp_path: Path, turn: int) -> None:
    """Several stored pieces on one layer: the nearest one decides, wherever it stands in the file."""
    text, _track = _beside(XS[0])  # from x 139.55 to 139.75
    pcb = tps.board(tmp_path, text)
    root = write_layer.load(pcb)
    near, clear, far = (139.8, 93, 141, 95), (138, 93, 139.3, 95), (138, 95.0, 141, 95.4)
    root.append(parse_string(tps.pour("GND", "F.Cu", (137, 92, 142, 96))[:-1] + " " + _pieces([clear, near, far][::turn]) + ")"))
    write_layer.save(root, pcb)
    [hit] = _hits(changed_copper.check_changed_copper(pcb, uuids=[_track]))
    assert hit["distance_mm"] == 0.05
    kicad = [v for v in kicad_cli.run_drc(pcb, refill_zones=False)["violations"] if v["type"] == "clearance"]
    assert any({i["uuid"] for i in v["items"]} == {_track, tps.uid("zoneGNDF.Cu")} for v in kicad), kicad


@pytest.mark.parametrize(("demo", "file", "uid", "count"), [
    ("cm5_minima", "CM5_MINIMA_3", "a03bb02b-a47c-4d4c-b5e2-9bc62d891ced", 4),
    ("royalblue54L_feather", "RoyalBlue54L-Feather", "fe1a72c2-8d8d-4f75-b151-f851f05a1cfa", 2),
])
def test_the_demos_with_shared_pad_uuids_are_read(kicad_demos_dir: Path, demo: str, file: str, uid: str, count: int) -> None:
    pcb = kicad_demos_dir / demo / f"{file}.kicad_pcb"
    out = changed_copper.check_changed_copper(pcb, uuids=[uid])
    assert out["status"] in ("complete", "incomplete") and out["summary"]["changed_items"] == count, out
    assert out["summary"]["pairs_checked"] > 0


# --- test points -----------------------------------------------------------------------------------------------------


def test_a_test_point_keeps_clear_of_every_pad_with_a_shared_uuid(tmp_path: Path) -> None:
    """The four pads sit beside the track of the net, so each hides a stretch of it."""
    pcb = tps.board(tmp_path, tps.seg("SIG", (138, 94), (149.6, 94)), _pads([ONE] * 4, y=95.2), tps.tp("TP1", "SIG"))
    found = tps.propose(pcb, tmp_path)
    assert found["status"] == "proposed", found
    x, _y = found["moves"][0]["to"]
    assert min(abs(x - p) for p in XS) > 1.0, found["moves"]
    done = tpp.confirm_testpoint_placement(pcb, found["revision_token"])
    assert done["status"] == "placed", done
    out = Path(done["output_pcb"])
    assert list(tps.at(out, "TP1")) == found["moves"][0]["to"]
    assert tps.at(out, "J9") == (XS[0], 95.2)


def _only_refused(found: dict, why: str) -> None:
    assert found["status"] == "nothing_to_do" and len(found["refused"]) == 1 and why in found["refused"][0]["reason"], found


@pytest.mark.parametrize("own", [f'(uuid "{tps.uid("TP1")}")', f'(uuid "{tps.uid("TP1").upper()}")', f'(uuid "{tps.uid("z")}") (uuid "{tps.uid("TP1")}")'],
                         ids=["same", "capitals", "second-token"])
def test_a_test_point_that_shares_its_uuid_with_a_footprint_without_pads_is_refused(tmp_path: Path, own: str) -> None:
    """The other footprint has neither pad nor courtyard, and the write goes by the uuid."""
    logo = f'(footprint "x:logo" (layer "F.Cu") {own} (at 140 95) (property "Reference" "LOGO1" (at 0 0 0) (layer "F.Fab") (uuid "{tps.uid("logo/r")}")))'
    pcb = tps.board(tmp_path, tps.SIGNAL, tps.tp("TP1", "SIG"), logo)
    _only_refused(tps.propose(pcb, tmp_path), "2 footprints share its uuid")


def test_a_test_point_that_shares_its_footprint_uuid_with_a_track_is_refused(tmp_path: Path) -> None:
    [track] = tps.seg("OTHER", (150, 94), (152, 94))
    pcb = tps.board(tmp_path, tps.SIGNAL, tps.tp("TP1", "SIG"), track.replace(tps.uid("OTHER(150, 94)(152, 94)F.Cu"), tps.uid("TP1").upper()))
    _only_refused(tps.propose(pcb, tmp_path), "it shares its uuid with another item of the board")


def test_a_test_point_whose_pad_shares_its_uuid_is_refused(tmp_path: Path) -> None:
    pcb = tps.board(tmp_path, tps.SIGNAL, tps.tp("TP1", "SIG"), _pads([tps.uid("TP1/p").upper()], xs=XS[:1]))
    _only_refused(tps.propose(pcb, tmp_path), "its pad shares its uuid with another item")


@pytest.mark.parametrize("order", [1, -1])
def test_a_zone_that_joins_no_pads_is_not_taken_for_the_one_with_its_uuid(tmp_path: Path, order: int) -> None:
    """Only the fill of the zone that connects pads is a place for the test point."""
    joins = tps.pour("GND", "F.Cu", (137, 79, 145, 84))
    none = tps.pour("GND", "F.Cu", (150, 79, 159, 84)).replace("(connect_pads (clearance", "(connect_pads no (clearance")
    pcb = tps.board(tmp_path, *[joins, none][::order], tps.tp("TP1", "GND"))
    [move] = tps.propose(pcb, tmp_path)["moves"]
    assert move["to"][0] < 145, move


@pytest.mark.parametrize(("demo", "file"), [("cm5_minima", "CM5_MINIMA_3"), ("royalblue54L_feather", "RoyalBlue54L-Feather")])
def test_the_demos_get_an_answer_for_their_test_points(kicad_demos_dir: Path, tmp_path: Path, demo: str, file: str) -> None:
    found = tpp.propose_testpoint_placement(kicad_demos_dir / demo / f"{file}.kicad_pcb", output_dir=tmp_path / "out")
    assert "uuid" not in str(found.get("reason")) and found["status"] in ("proposed", "nothing_to_do", "incomplete"), found


# --- tools that go by a uuid ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("pads", [None, ["J8.1"]], ids=["the-net", "the-pad"])
def test_pad_stitching_is_not_stopped_by_pads_it_was_not_asked_for(tmp_path: Path, pads: list | None) -> None:
    alone = tps.uid("alone")
    pcb = tps.board(tmp_path, _pads([ONE] * 4, net="GND" if pads else "OTHER"), _pads([alone], ref="J8", net="GND", y=82.0, xs=XS[:1]),
                    tps.pour("GND", "F.Cu"), tps.pour("GND", "B.Cu"))
    found = psv.propose_pad_stitching_vias(pcb, nets=["GND"], pads=pads, max_path_mm=3, output_dir=tmp_path / "out")
    assert [v["pad_uuid"] for v in found["vias"]].count(alone) == 1 and alone not in str(found["without_via"]), found
    if pads:
        assert found["without_via"] == [], found


@pytest.mark.parametrize("order", [1, -1])
def test_pad_stitching_tells_vias_with_one_uuid_apart(tmp_path: Path, order: int) -> None:
    """The via beside J8 has no ring on F.Cu, so it is no layer change for the pad; the one beside J9 is."""
    def via(x: float, more: str) -> str:
        return f'(via (at {x} 82) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") {more} (net {tps.NETS["GND"]}) (uuid "{ONE}"))'
    vias = [via(140.2, "(remove_unused_layers yes) (keep_end_layers no)"), via(149.2, "")][::order]
    pcb = tps.board(tmp_path, *[_pads([tps.uid(ref)], ref=ref, net="GND", y=82.0, xs=[x]) for ref, x in (("J8", 139.0), ("J9", 148.0))], *vias,
                    tps.pour("GND", "F.Cu"), tps.pour("GND", "B.Cu"))
    copper = psv._Copper(pcb, write_layer.load(pcb))
    near = {p.name: psv._measure(copper, p, 1.5)[0][2] is not None for p in copper.smd if p.reference in ("J8", "J9")}
    assert near == {"J8.1": False, "J9.1": True}


def test_pad_stitching_leaves_out_only_the_pads_that_share_a_uuid(tmp_path: Path) -> None:
    alone = tps.uid("alone")
    pcb = tps.board(tmp_path, _pads([ONE] * 4, net="GND"), _pads([alone], ref="J8", net="GND", y=82.0, xs=XS[:1]), tps.pour("GND", "F.Cu"), tps.pour("GND", "B.Cu"))
    found = psv.propose_pad_stitching_vias(pcb, nets=["GND"], pads=["J8", "J9"], max_path_mm=3, output_dir=tmp_path / "out")
    assert found["status"] == "proposed" and [v["pad_uuid"] for v in found["vias"]] == [alone], found
    assert [(r["uuid"], r["at"][0]) for r in found["without_via"]] == [(ONE, x) for x in XS], found
    assert all("shares its uuid" in r["reason"] for r in found["without_via"])
    done = psv.confirm_pad_stitching_vias(pcb, found["revision_token"])
    assert done["status"] == "stitched", done


@pytest.mark.parametrize("other", ["segment", "pad"])
def test_a_segment_that_shares_its_uuid_is_not_widened(tmp_path: Path, other: str) -> None:
    [first], [second] = tps.seg("SIG", (138, 80), (150, 80)), tps.seg("SIG", (138, 82), (150, 82))
    own, beside = tps.uid("SIG(138, 80)(150, 80)F.Cu"), tps.uid("SIG(138, 82)(150, 82)F.Cu")
    extra = [second.replace(beside, own)] if other == "segment" else [second, _pads([own], xs=XS[:1])]
    pcb = tps.board(tmp_path, first, *extra)
    found = track_widening.propose_track_widening(pcb, ["SIG"], 0.5, output_dir=tmp_path / "out")
    assert own not in [w["uuid"] for w in found["widened"]], found
    assert [k["reason"] for k in found["kept"] if k["uuid"] == own] == ["shares its uuid with another item"] * (2 if other == "segment" else 1), found
    assert [w["uuid"] for w in found["widened"]] == ([] if other == "segment" else [beside]), found


def test_a_measured_clearance_claims_no_place_for_an_item_with_a_shared_uuid(tmp_path: Path) -> None:
    text, track = _beside(XS[1])
    pcb = tps.board(tmp_path, _pads([ONE, ONE.upper(), ONE, ONE]), text)
    index = measured_clearance._item_index(pcb)
    [hit] = [v for v in kicad_cli.run_drc(pcb)["violations"] if v["type"] == "clearance"]
    rows = {r["uuid"]: r for r in (measured_clearance._item(i, index) for i in hit["items"])}
    shared = rows.pop(next(u for u in rows if u != track))
    assert shared["uuid_shared"] is True and [shared[k] for k in ("kind", "owner", "layer", "layers", "position_mm")] == [None, None, None, [], None], shared
    assert rows[track]["layer"] == "F.Cu" and rows[track]["position_mm"] == [XS[1] + 0.65, 93.6] and "uuid_shared" not in rows[track], rows


def test_the_group_list_names_a_member_uuid_that_two_footprints_share(tmp_path: Path) -> None:
    first, second = _pads([tps.uid("p1")], ref="J8", xs=XS[:1]), _pads([tps.uid("p2")], ref="J9", xs=XS[1:2], uid=tps.uid("J8").upper())
    group = f'(group "G" (uuid "{tps.uid("g")}") (members "{tps.uid("J8")}"))'
    pcb = tps.board(tmp_path, first, second, group)
    [row] = board_groups.list_groups(pcb)["groups"]
    assert row["shared_member_uuids"] == [{"uuid": tps.uid("J8"), "items": ["footprint J8", "footprint J9"]}], row
    plain = tps.board(tmp_path / "plain", first, group)
    assert "shared_member_uuids" not in board_groups.list_groups(plain)["groups"][0]


def test_reading_keeps_every_item_and_gives_a_shared_uuid_to_none(tmp_path: Path) -> None:
    pcb = tps.board(tmp_path, _pads([ONE] * 4))
    items, named, _layers = changed_copper._read_items(write_layer.load(pcb), [])
    assert ONE not in items and len({id(items[k]) for k in named[ONE.replace("-", "")]}) == 4
    assert raw_geometry.direct_uuid(items[named[ONE.replace("-", "")][0]].node) == ONE


# --- the acceptance gate ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("nets", [("TA", "TB"), ("TA", "TA")], ids=["two-nets", "one-net"])
def test_the_gate_says_when_the_net_of_an_open_link_is_not_certain(tmp_path: Path, nets: tuple[str, str]) -> None:
    """Two footprints with the same pad uuids, one open link each: KiCad prints the net of one of them for both links,
    so the gate names no net (issue 605)."""
    ids = [tps.uid(n) for n in ("q1", "q2", "pad1", "pad2", "r1", "r2", "r3")]
    pcb = shared._pass_board(tmp_path)
    root = write_layer.load(pcb)
    for ref, own, x, net in (("Q1", ids[0], 139.7, nets[0]), ("Q2", ids[1], 143.2, nets[1])):
        root.append(parse_string(shared._pair(ref, own, x, *ids[2:4]).replace('"TN"', f'"{net}"')))
    root.append(parse_string(shared._pair("Q3", ids[4], 139.7, *ids[5:]).replace('"TN"', '"TC"').replace("93.5", "95.5")))
    write_layer.save(root, pcb)
    result = shared._verdict(pcb)
    assert result["verdict"] == "FAIL"
    rows = [(u["net"], u.get("net_uncertain", False)) for u in result["unconnected"]]
    assert ("TC", False) in rows, rows
    rows.remove(("TC", False))
    if nets == ("TA", "TA"):
        assert rows == [("TA", False)] * 3 and not any("not certain" in n for n in result["notes"]), rows
    else:
        assert rows == [(None, True)] * 2 and any("2 unconnected item(s)" in n and "not certain" in n for n in result["notes"]), result


def test_the_gate_says_when_it_could_not_check_the_nets_of_open_links(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = shared._pass_board(tmp_path)
    root = write_layer.load(pcb)
    root.append(parse_string(shared._pair("Q1", tps.uid("q1"), 139.7, tps.uid("a"), tps.uid("b"))))
    write_layer.save(root, pcb)

    def broken(*_a) -> None:
        raise raw_geometry.RawGeometryError("no net form")
    monkeypatch.setattr(verify_board, "_unclear_uuids", broken)
    result = shared._verdict(pcb)
    assert result["verdict"] == "FAIL" and [u["net_uncertain"] for u in result["unconnected"]] == [True], result["unconnected"]
    assert any("no net form" in n for n in result["notes"]), result["notes"]


@pytest.mark.parametrize("twin", ["pad", "text", "footprint"])
@pytest.mark.parametrize("order", [1, -1])
def test_the_gate_marks_a_link_whose_uuid_an_item_without_a_net_has_too(tmp_path: Path, twin: str, order: int) -> None:
    ids = [tps.uid(n) for n in ("q1", "q2", "pad1", "pad2")]
    first = shared._pair("Q1", ids[0], 139.7, *ids[2:])
    second = {"pad": shared._pair("Q2", ids[1], 143.2, *ids[2:]).replace('(net "TN") ', ""),
              "text": f'(gr_text "hello" (at 145 94) (layer "F.SilkS") (uuid "{ids[2]}") (effects (font (size 1 1) (thickness 0.15))))',
              "footprint": shared._pair("Q2", ids[2], 143.2, tps.uid("x1"), tps.uid("x2")).replace('(net "TN") ', "")}[twin]
    pcb = shared._pass_board(tmp_path)
    root = write_layer.load(pcb)
    for text in [first, second][::order]:
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    result = shared._verdict(pcb)
    assert result["verdict"] == "FAIL" and [u.get("net_uncertain") for u in result["unconnected"]] == [True], result["unconnected"]


# --- the package -----------------------------------------------------------------------------------------------------


def test_every_module_can_be_imported_first() -> None:
    """An import cycle shows only for the module that is imported first, so a test file that imports another one before hides it."""
    code = """
import importlib, pkgutil, sys
import boardproof
names = [m.name for m in pkgutil.walk_packages(boardproof.__path__, "boardproof.") if not m.name.endswith("__main__")]
bad = []
for name in names:
    for loaded in [m for m in sys.modules if m.split(".")[0] == "boardproof"]:  # the package too: it holds its modules as attributes
        del sys.modules[loaded]
    try:
        importlib.import_module(name)
    except Exception as exc:
        bad.append(f"{name}: {type(exc).__name__}: {exc}")
assert "boardproof.server" in names and len(names) > 100, len(names)
print("\\n".join(bad))
sys.exit(bool(bad))
"""
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stdout + done.stderr
