"""Move a part and redraw its tracks in one step (issue 933). The boards are built here; U1 has four pads, each joined to
a pad of its own. Places are board-local = page - ORIGIN, worked out by hand."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, part_move, write_layer
from boardproof.toolsets import routing
from tests import test_courtyard_pad_forms as forms
from tests.test_orphan_footprints import _cli
from tests.test_pin_tracks_925 import PROJECT

needs_kicad = pytest.mark.skipif(not _cli(), reason="kicad-cli not installed")
ORIGIN = (100.0, 50.0)
U1 = (20.0, 15.0)
PADS = {1: (-2, -1), 2: (-2, 1), 3: (2, -1), 4: (2, 1)}  # of U1, round its place
FAR = {1: (-8, -1), 2: (-8, 1), 3: (8, -1), 4: (8, 1)}  # the pad of the other part on the same net


def _uuid(n: int) -> str:
    return f"00000000-0000-4000-8000-000000000{n:03d}"


def _page(p, base=(0.0, 0.0)):
    return (ORIGIN[0] + base[0] + p[0], ORIGIN[1] + base[1] + p[1])


def _footprint(ref, at, angle, *pads):
    return ["footprint", "'L:F", ["layer", "'F.Cu"], ["uuid", f"'{_uuid(900 + (0 if ref == 'U1' else int(ref[1:])))}"], ["at", *at, angle],
            ["property", "'Reference", f"'{ref}", ["at", 0, 0], ["layer", "'F.SilkS"], ["hide", "yes"]], ["attr", "through_hole"], *pads]


def _pad(number, at, net, uid, angle=0):
    return ["pad", f"'{number}", "thru_hole", "circle", ["at", *at, angle], ["size", 1.0, 1.0], ["drill", 0.5],
            ["layers", "'*.Cu", "'*.Mask"], ["net", f"'{net}"], ["uuid", f"'{_uuid(uid)}"]]


def _seg(n, a, b, net="N1", layer="F.Cu", more=None):
    return ["segment", ["start", *_page(a)], ["end", *_page(b)], ["width", 0.25], *([more] if more else []),
            ["layer", f"'{layer}"], ["net", f"'{net}"], ["uuid", f"'{_uuid(n)}"]]


def _via(n, at, net="N1"):
    return ["via", ["at", *_page(at)], ["size", 0.8], ["drill", 0.4], ["layers", "'F.Cu", "'B.Cu"], ["net", f"'{net}"], ["uuid", f"'{_uuid(n)}"]]


def _zone(layer, net="N1", corners=((-12, -8), (12, -8), (12, 8), (-12, 8)), filled=True):
    ring = ["pts", *[["xy", *_page(p, U1)] for p in corners]]
    return ["zone", ["net", f"'{net}"], ["layer", f"'{layer}"], ["uuid", f"'{_uuid(800 + len(layer) + ord(layer[0]))}"],
            ["connect_pads", ["clearance", 0.2]], ["min_thickness", 0.2], ["fill", "yes"], ["polygon", ring],
            *([["filled_polygon", ["layer", f"'{layer}"], ring]] if filled else [])]


def _build(path: Path, *copper, angle=0, at=U1) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    chip = _footprint("U1", _page(at), angle, *[_pad(k, p, f"N{k}", 600 + k, angle) for k, p in PADS.items()])
    others = [_footprint(f"R{k}", _page(p, U1), 0, _pad(1, (0, 0), f"N{k}", 700 + k)) for k, p in FAR.items()]
    layers = ["layers", ["0", "'F.Cu", "signal"], ["2", "'B.Cu", "signal"], ["25", "'Edge.Cuts", "user"]]
    rect = ["gr_rect", ["start", *ORIGIN], ["end", ORIGIN[0] + 40, ORIGIN[1] + 30], ["stroke", ["width", 0.05], ["type", "solid"]],
            ["fill", "no"], ["layer", "'Edge.Cuts"]]
    write_layer.save(forms._node(["kicad_pcb", ["version", 20241229], ["generator", "'pcbnew"], layers, chip, *others, *copper, rect]), path)
    write_layer.save_project(json.loads(PROJECT.read_text(encoding="utf-8")), path.with_suffix(".kicad_pro"))
    return path


def _local(x, y):  # of U1's pad or the far pad, as a point of _seg
    return (U1[0] + x, U1[1] + y)


PAD1 = _local(*PADS[1])


def _removal(tmp_path, *copper, extra=()):
    """What goes when U1 moves 3 mm down."""
    before = write_layer.load(_build(tmp_path / "a.kicad_pcb", *copper))
    after = write_layer.load(_build(tmp_path / "b.kicad_pcb", at=(U1[0], U1[1] + 3)))
    plan = part_move.removal(before, after, {"U1"}, list(extra))
    uid = {k: plan["items"].items[k].uuid for k in plan["items"].items}
    return ({uid[k] for k in plan["gone"]}, {uid[k]: v for k, v in plan["cut"].items()}, {uid[k]: v for k, v in plan["kept"].items()})


def test_the_chain_to_the_next_pad_goes_and_a_track_that_passes_by_stays(tmp_path):
    chain = [_seg(1, PAD1, (15, 14)), _seg(2, (15, 14), _local(*FAR[1]))]
    passing = _seg(3, (16, 13.6), (20, 13.6), "N1")  # crosses pad 1 of its own net and ends on nothing of the part
    gone, cut, kept = _removal(tmp_path, *chain, passing)
    assert gone == {_uuid(1), _uuid(2)} and not cut


def test_a_t_junction_on_the_way_back_stops_the_walk(tmp_path):
    copper = [_seg(1, PAD1, (15, 14)), _seg(2, (15, 14), _local(*FAR[1])), _seg(3, (15, 14), (15, 8))]
    gone, cut, _kept = _removal(tmp_path, *copper)
    assert gone == {_uuid(1)} and not cut


def test_a_junction_on_the_middle_of_a_track_cuts_it_back_to_there(tmp_path):
    copper = [_seg(1, PAD1, (13, 14)), _seg(3, (15, 14), (15, 8))]
    gone, cut, _kept = _removal(tmp_path, *copper)
    assert gone == set() and cut == {_uuid(1): {"start": (ORIGIN[0] + 15, ORIGIN[1] + 14)}}


def test_segments_that_meet_inside_the_moved_pad_all_go(tmp_path):
    short = _seg(1, PAD1, (17.7, 14))
    assert _removal(tmp_path, short, _seg(2, (17.7, 14), _local(*FAR[1])))[0] == {_uuid(1), _uuid(2)}


def test_a_via_that_other_copper_uses_stays_and_an_unused_one_goes(tmp_path):
    shared = [_seg(1, PAD1, (15, 14)), _via(2, (15, 14)), _seg(3, (15, 14), (15, 8)), _seg(4, (15, 14), (12, 8), layer="B.Cu")]
    gone, _cut, kept = _removal(tmp_path, *shared)
    assert gone == {_uuid(1)} and _uuid(2) in kept
    alone = [_seg(1, PAD1, (15, 14)), _via(2, (15, 14)), _seg(4, (15, 14), _local(*FAR[1]), layer="B.Cu")]
    gone, _cut, _kept = _removal(tmp_path, *alone)
    assert gone == {_uuid(1), _uuid(2), _uuid(4)}


def test_a_via_into_the_fill_of_one_layer_goes_and_of_two_layers_stays(tmp_path):
    copper = [_seg(1, PAD1, (15, 14)), _via(2, (15, 14))]
    assert _removal(tmp_path, *copper, _zone("B.Cu"))[0] == {_uuid(1), _uuid(2)}
    assert _removal(tmp_path, *copper, _zone("B.Cu"), _zone("F.Cu"))[0] == {_uuid(1)}


def test_a_pad_that_only_a_zone_connects_takes_nothing_with_it(tmp_path):
    assert _removal(tmp_path, _zone("F.Cu")) == (set(), {}, {})


def test_an_arc_goes_like_a_track(tmp_path):
    arc = ["arc", ["start", *_page(PAD1)], ["mid", *_page((16, 12.5))], ["end", *_page((15, 14))], ["width", 0.25],
           ["layer", "'F.Cu"], ["net", "'N1"], ["uuid", f"'{_uuid(5)}"]]
    assert _removal(tmp_path, arc, _seg(2, (15, 14), _local(*FAR[1])))[0] == {_uuid(5), _uuid(2)}


def test_a_locked_track_that_would_go_refuses_by_name(tmp_path):
    with pytest.raises(part_move._Refused, match=f"track {_uuid(1)} of net 'N1' is locked"):
        _removal(tmp_path, _seg(1, PAD1, (15, 14), more=["locked", "yes"]))
    with pytest.raises(part_move._Refused, match="no track, arc or via"):
        _removal(tmp_path, extra=[_uuid(77)])


def test_a_part_that_does_not_move_takes_nothing(tmp_path):
    pcb = write_layer.load(_build(tmp_path / "a.kicad_pcb", _seg(1, PAD1, (15, 14))))
    assert part_move.removal(pcb, pcb, {"U1"}, [])["gone"] == set()


# --- the pair of tools ------------------------------------------------------------------------------------------


def routing_tools():
    mcp = MCPServer("test")
    routing.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture(scope="module")
def tools():
    return routing_tools()


def _straight(n, k, layer):
    return _seg(n, _local(*PADS[k]), _local(*FAR[k]), f"N{k}", layer)


OLD = [_straight(1, 1, "F.Cu"), _straight(2, 2, "B.Cu"), _straight(3, 3, "F.Cu"), _straight(4, 4, "B.Cu")]


def _trace(k, layer, *steps):
    return {"from": f"U1.{k}", "to": f"R{k}.1", "layer": layer, "width_mm": 0.25, "bend": "direct", "via": [list(_local(*p)) for p in steps]}


# turned by 180 degrees pad 1 lies where pad 4 was, and pad 2 where pad 3 was
REDRAWN = [_trace(1, "F.Cu", (2, 4), (-6, 4), (-6, -1)), _trace(4, "F.Cu", (-2, -4), (6, -4), (6, 1)),
           _trace(2, "B.Cu", (2, -3), (-5, -3), (-5, 1)), _trace(3, "B.Cu", (-2, 3), (5, 3), (5, -1))]
TURN = [{"reference": "U1", "x": U1[0], "y": U1[1], "rotation": 180}]


def _errors(pcb):
    report = kicad_cli.run_drc(pcb, refill_zones=False)
    return sorted((v["type"], v["severity"]) for v in report["violations"]), report["unconnected_items"]


@needs_kicad
def test_a_turned_part_gets_its_tracks_again_in_one_propose_and_one_confirm(tools, tmp_path):
    pcb = _build(tmp_path / "p" / "b.kicad_pcb", *OLD)
    before = pcb.read_bytes()
    proposal = tools["propose_part_move"](str(pcb), TURN, REDRAWN, output_dir=str(tmp_path / "out"))
    assert proposal["revision_token"] and pcb.read_bytes() == before and not (tmp_path / "out" / "b.kicad_pcb").exists(), proposal
    assert {net: [r["uuid"] for r in rows] for net, rows in proposal["removed"].items()} == {f"N{k}": [_uuid(k)] for k in range(1, 5)}
    assert proposal["status"] == "proposed", proposal["reason"]
    assert (proposal["moved"][0]["from"]["rotation"], proposal["moved"][0]["to"]["rotation"]) == (0.0, 180.0)
    assert proposal["drc"]["new_errors"] == [] and proposal["drc"]["open_links"]["after"] == {} and not any(proposal["copper_counts"].values())
    assert proposal["nets"]["N1"]["before"]["length_mm"] == 6.0 and proposal["nets"]["N1"]["after"]["length_mm"] > 12
    assert Path(proposal["picture"]["png"]).is_file()
    done = tools["confirm_part_move"](str(pcb), proposal["revision_token"])
    assert done["status"] == "applied" and pcb.read_bytes() == before, done
    out = Path(done["output_pcb"])
    uuids = {str(n.find("uuid").values[0]) for n in write_layer.load(out).children if not n.is_atom and n.name == "segment"}
    assert uuids and not uuids & {_uuid(k) for k in range(1, 5)}
    errors, unconnected = _errors(out)
    assert unconnected == [] and errors == _errors(pcb)[0]


@needs_kicad
def test_one_refused_spec_refuses_the_whole_call(tools, tmp_path):
    pcb = _build(tmp_path / "p" / "b.kicad_pcb", *OLD)
    refused = tools["propose_part_move"](str(pcb), TURN, [REDRAWN[0], {"from": "U1.9", "to": "R1.1"}], output_dir=str(tmp_path / "out"))
    assert (refused["status"], refused["stage"], refused["revision_token"]) == ("refused", "traces", None)
    assert "specs[1]" in refused["reason"] and "U1.9" in refused["reason"] and not (tmp_path / "out").exists()
    unknown = tools["propose_part_move"](str(pcb), [*TURN, {"reference": "U9", "x": 1, "y": 1}])
    assert unknown["stage"] == "moves" and "moves[1]: 'U9'" in unknown["reason"]
    locked = _build(tmp_path / "l" / "l.kicad_pcb", _seg(1, PAD1, _local(*FAR[1]), more=["locked", "yes"]))
    assert "is locked" in tools["propose_part_move"](str(locked), TURN)["reason"]


@needs_kicad
def test_a_move_without_new_tracks_says_what_opens_and_is_not_clean(tools, tmp_path):
    pcb = _build(tmp_path / "p" / "b.kicad_pcb", *OLD)
    answer = tools["propose_part_move"](str(pcb), TURN, output_dir=str(tmp_path / "out"))
    assert answer["status"] == "incomplete" and set(answer["drc"]["open_links"]["after"]) == {"N1", "N2", "N3", "N4"}
    assert {o["net"] for o in answer["drc"]["opened"]} == {"N1", "N2", "N3", "N4"}


@needs_kicad
def test_the_self_check_fires_on_a_corrupted_write(tools, tmp_path, monkeypatch):
    pcb = _build(tmp_path / "p" / "b.kicad_pcb", *OLD)
    write = part_move._write

    def corrupted(*args):
        out = write(*args)
        root = write_layer.load(out)
        segment = next(n for n in root.children if not n.is_atom and n.name == "segment")
        write_layer.set_number(segment.find("start"), 0, ORIGIN[0] + 1)
        write_layer.save(root, out)
        return out

    proposal = tools["propose_part_move"](str(pcb), TURN, REDRAWN, output_dir=str(tmp_path / "out"))
    monkeypatch.setattr(part_move, "_write", corrupted)
    done = tools["confirm_part_move"](str(pcb), proposal["revision_token"])
    assert done["code"] == "write_not_verified" and not (tmp_path / "out").exists(), done
    # a net KiCad gives that the source did not have refuses too
    monkeypatch.setattr(part_move, "_write", write)
    monkeypatch.setattr(part_move.net_propagation, "check_written", lambda *_a: {"ok": False, "reason": "r", "net_differences": [
        {"uuid": "u", "written_net": "N1", "kicad_net": "N2"}]})
    monkeypatch.setattr(part_move.net_propagation, "source_differences", lambda *_a: [])
    done = tools["confirm_part_move"](str(pcb), proposal["revision_token"])
    assert done["code"] == "write_not_verified" and not (tmp_path / "out").exists(), done


def test_a_new_finding_of_a_copper_check_is_never_clean_whatever_its_severity():
    for kind, severity, decides in (("clearance", "warning", True), ("track_dangling", "warning", True),
                                    ("silk_overlap", "warning", False), ("silk_overlap", "error", True)):
        assert part_move._decides({"type": kind, "severity": severity}) is decides, (kind, severity)


# --- review round 1 ---------------------------------------------------------------------------------------------


def test_a_track_cut_back_to_a_branch_that_goes_later_goes_too(tmp_path):
    loop = [_seg(1, PAD1, (13, 14)), _seg(2, (15, 14), (15, 12)), _seg(3, (15, 12), PAD1)]
    gone, cut, kept = _removal(tmp_path, *loop)
    assert (gone, cut, kept) == ({_uuid(1), _uuid(2), _uuid(3)}, {}, {})


def test_a_track_kept_whole_and_then_removed_is_not_listed_as_kept(tmp_path):
    copper = [_seg(1, PAD1, (13, 14)), _seg(3, (15, 14.08), (15, 12)), _seg(4, (15, 12), PAD1)]
    assert _removal(tmp_path, *copper) == ({_uuid(1), _uuid(3), _uuid(4)}, {}, {})


def test_a_track_kept_whole_and_then_cut_is_not_listed_as_kept(tmp_path):
    copper = [_seg(1, PAD1, (13, 14)), _seg(3, (16, 14.08), (16, 12)), _seg(4, (16, 12), PAD1), _seg(5, (14, 14), (14, 8))]
    gone, cut, kept = _removal(tmp_path, *copper)
    assert (gone, set(cut), kept) == ({_uuid(3), _uuid(4)}, {_uuid(1)}, {})


@needs_kicad
def test_a_cut_track_loses_no_connection_in_the_answer(tools, tmp_path):
    pcb = _build(tmp_path / "p" / "b.kicad_pcb", _seg(1, PAD1, (13, 14)), _seg(3, (15, 14), (15, 8)))
    answer = tools["propose_part_move"](str(pcb), [{"reference": "U1", "x": U1[0], "y": U1[1] + 3}])
    assert answer["removed"]["N1"][0]["cut_back"] and answer["lost_connections_count"] == 0, answer


def test_a_pour_is_no_stop_for_a_track(tmp_path):
    ring = ((-6, -3), (-3, -3), (-3, 1), (-6, 1))  # round (15, 14)
    copper = [_seg(1, PAD1, (15, 14)), _seg(2, (15, 14), _local(*FAR[1])), _zone("F.Cu", corners=ring)]
    assert _removal(tmp_path, *copper)[0] == {_uuid(1), _uuid(2)}


def test_a_via_beside_a_zone_without_fill_stays(tmp_path):
    copper = [_seg(1, PAD1, (15, 14)), _via(2, (15, 14))]
    assert _removal(tmp_path, *copper, _zone("B.Cu", filled=False))[0] == {_uuid(1)}


def test_a_group_member_that_would_go_refuses(tmp_path):
    group = ["group", "'g", ["uuid", f"'{_uuid(990)}"], ["members", f"'{_uuid(1)}"]]
    with pytest.raises(part_move._Refused, match="a group member"):
        _removal(tmp_path, _seg(1, PAD1, (15, 14)), group)


@pytest.mark.parametrize("copper", [
    # a branch that ends beside the centre line
    [_seg(1, PAD1, (13, 14)), _seg(3, (15, 14.08), (15, 8))],
    # a pad of the net that the side of the track runs past: R1.1 at (12, 14)
    [_seg(2, PAD1, (15, 14.55)), _seg(1, (15, 14.55), (9, 14.55))],
    # an arc is not cut
    [["arc", ["start", *_page(PAD1)], ["mid", *_page((16, 12.5))], ["end", *_page((14, 14))], ["width", 0.25],
      ["layer", "'F.Cu"], ["net", "'N1"], ["uuid", f"'{_uuid(1)}"]], _seg(3, (16, 12.5), (16, 8))],
], ids=["beside", "pad_side", "arc"])
def test_a_track_without_a_proven_point_to_cut_to_stays_whole(tmp_path, copper):
    gone, cut, kept = _removal(tmp_path, *copper)
    assert _uuid(1) in kept and _uuid(1) not in gone and not cut


def test_a_pad_known_only_as_a_box_refuses(tmp_path, monkeypatch):
    read = part_move.changed_copper._read_items

    def boxed(root, notes):
        out = read(root, notes)
        for item in out[0].values():
            if item.kind == "pad":
                item.boxed = {"F.Cu", "B.Cu"}
        return out

    monkeypatch.setattr(part_move.changed_copper, "_read_items", boxed)
    with pytest.raises(part_move._Refused, match="box round it"):
        _removal(tmp_path, _seg(1, PAD1, (15, 14)))


def test_each_reason_keeps_an_answer_from_being_clean():
    drc = {"new_errors": [], "opened": []}
    whole = {"copper_check": {"status": "complete"}, "copper_counts": {"shorts": 0}}
    assert part_move._not_clean(drc, whole) == []
    assert part_move._not_clean(drc, whole | {"copper_counts": {"shorts": 1}})
    assert part_move._not_clean(drc, whole | {"copper_check": {"status": "incomplete"}})


@needs_kicad
def test_what_cannot_be_proven_gives_no_token(tools, tmp_path, monkeypatch):
    pcb = _build(tmp_path / "p" / "b.kicad_pcb", *OLD)
    propose = tools["propose_part_move"]
    # the net KiCad gives a new track differs
    monkeypatch.setattr(part_move.net_propagation, "check_written",
                        lambda *_a, **_k: {"ok": False, "reason": "other net", "net_differences": [{"uuid": "u"}]})
    refused = propose(str(pcb), TURN, REDRAWN)
    assert (refused["status"], refused["stage"]) == ("refused", "traces") and "other net" in refused["reason"]
    monkeypatch.undo()
    # a placement that reports fewer moves than asked
    place = routing._placement_tool("place_footprints")
    monkeypatch.setattr(routing, "_placement_tool", lambda _name: lambda *a, **k: place(*a, **k) | {"moved_count": 0})
    assert propose(str(pcb), TURN)["stage"] == "moves"
    monkeypatch.undo()
    # a traces answer of a save that failed
    draw = part_move.propose_part_move
    failed = draw(str(pcb), TURN, REDRAWN, place=place, draw=lambda *_a, **_k: {"status": "incomplete", "added": 4, "reason": "save failed"},
                  picture=None, picture_dir=str(tmp_path))
    assert (failed["status"], failed["stage"]) == ("refused", "traces")
    monkeypatch.setattr(part_move.zone_refill, "_teardrop_reason", lambda _root: "teardrops")
    assert propose(str(pcb), TURN) == propose(str(pcb), TURN) and propose(str(pcb), TURN)["reason"].startswith("teardrops")
    monkeypatch.undo()
    pcb.with_suffix(".kicad_dru").write_text('(version 1)\n(rule "quiet" (severity ignore) (constraint clearance (min 0.2mm)))\n', encoding="utf-8")
    assert "severity ignore" in propose(str(pcb), TURN)["reason"]


@needs_kicad
def test_the_confirm_refills_the_zones_and_says_a_net_difference(tools, tmp_path, monkeypatch):
    stale = _zone("F.Cu", "G")
    pcb = _build(tmp_path / "p" / "b.kicad_pcb", *OLD, stale)
    proposal = tools["propose_part_move"](str(pcb), TURN, REDRAWN, output_dir=str(tmp_path / "out"))
    monkeypatch.setattr(part_move.net_propagation, "check_written", lambda *_a, **_k: {"ok": False, "reason": "r", "net_differences": [
        {"uuid": "u", "written_net": "N1", "kicad_net": "N2"}]})
    monkeypatch.setattr(part_move.net_propagation, "source_differences",
                        lambda *_a: [{"uuid": "u", "written_net": "N1", "kicad_net": "N2"}])
    done = part_move.confirm_part_move(pcb, proposal["revision_token"])  # the tool's wrapper would say it over this one
    assert done["status"] == "incomplete" and done["net_differences"] and "another net" in done["reason"], done
    zone = next(n for n in write_layer.load(Path(done["output_pcb"])).children if not n.is_atom and n.name == "zone")
    assert sum(len(f.find("pts").children) for f in zone.find_all("filled_polygon")) > 4  # the stale fill is a rectangle


def test_a_cut_track_is_compared_as_cut(tmp_path):
    pcb = _build(tmp_path / "a.kicad_pcb", _seg(1, PAD1, (13, 14)), _seg(3, (15, 14), (15, 8)))
    after = write_layer.load(_build(tmp_path / "b.kicad_pcb", at=(U1[0], U1[1] + 3)))
    root = write_layer.load(pcb)
    part_move._without(root, part_move.removal(root, after, {"U1"}, []))
    segment = next(n for n in root.children if not n.is_atom and n.name == "segment")
    assert [float(v) for v in segment.find("start").values] == [ORIGIN[0] + 15, ORIGIN[1] + 14]


def test_the_answer_says_where_each_part_was_and_is(tmp_path):
    before = write_layer.load(_build(tmp_path / "a.kicad_pcb"))
    after = write_layer.load(_build(tmp_path / "b.kicad_pcb", angle=180))
    [row] = part_move._poses(before, after, ["U1"], list(ORIGIN))
    assert row == {"reference": "U1", "from": {"at": [20.0, 15.0], "rotation": 0.0, "layer": "F.Cu"},
                   "to": {"at": [20.0, 15.0], "rotation": 180.0, "layer": "F.Cu"}}


@needs_kicad
@pytest.mark.parametrize("severity, status", [("error", "incomplete"), ("warning", "proposed")])
def test_a_silk_or_text_check_raised_to_error_is_not_read_as_clean(tools, tmp_path, severity, status):
    pcb = _build(tmp_path / "p" / "b.kicad_pcb", *OLD)
    project = json.loads(PROJECT.read_text(encoding="utf-8"))
    project["board"]["design_settings"].setdefault("rule_severities", {})["silk_edge_clearance"] = severity
    write_layer.save_project(project, pcb.with_suffix(".kicad_pro"))
    proposal = tools["propose_part_move"](str(pcb), TURN, REDRAWN, output_dir=str(tmp_path / "out"))
    assert proposal["status"] == status and ("silk_edge_clearance" in proposal.get("reason", "")) == (severity == "error"), proposal
    done = part_move.confirm_part_move(pcb, proposal["revision_token"])
    assert done["status"] == ("applied" if severity == "warning" else "incomplete"), done


def test_a_text_rule_of_severity_error_and_an_unread_project_are_not_clean(tmp_path, monkeypatch):
    pcb = _build(tmp_path / "a.kicad_pcb")
    assert part_move._unjudged(pcb) == []
    pcb.with_suffix(".kicad_dru").write_text('(version 1)\n(rule "t" (severity error) (constraint text_height (min 1mm)))\n', encoding="utf-8")
    assert "text_height of custom rule 't'" in part_move._unjudged(pcb)[0]
    monkeypatch.setattr(part_move.rule_files, "load_applied", lambda _p: (None, "why"))
    assert "cannot be read" in part_move._unjudged(pcb)[0]
