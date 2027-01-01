"""Issue 920: lock tracks, arcs and vias, and keep the router off the copper that is on the board.

KiCadRoutingTools ripped up and deleted unlocked tracks; ``confirm_route`` adds the new copper only, so the new nets ran
through the old tracks. It now gets a copy of the board with all existing copper locked.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import checkpoint, guided_route as gr, pad_stitching_vias as psv, placement_anchor
from boardproof import raw_geometry, stitching_vias as sv, track_edit as te, track_lock, via_grid as vg, write_layer
from boardproof.routers import kicad_routing_tools as krt
from boardproof.toolsets import routing
from tests.test_guided_route import make_board
from tests.test_pad_stitching_vias import BOTH, board as stitch_board, smd
from tests.test_zone_islands import island_board


def _tools() -> dict:
    mcp = MCPServer("t")
    routing.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _board(tmp_path: Path, *, barrier: bool = False) -> Path:
    """Net OTHER's pads joined by a hand-laid track across the way of net SIG; with ``barrier`` also on B.Cu, by two vias."""
    pcb = make_board(tmp_path)
    model = write_layer.load_pcb(pcb)
    lines = [((10, 4), (10, 16), "F.Cu"), ((10, 4), (10, 0.5), "F.Cu"), ((10, 16), (10, 19.5), "F.Cu")]
    if barrier:
        lines.append(((10, 0.5), (10, 19.5), "B.Cu"))
    for start, end, layer in lines:
        model.add_trace(start, end, width=0.25, layer=layer, net="OTHER")
    if barrier:
        for y in (0.5, 19.5):
            model.add_via(10, y, net="OTHER")
    write_layer.save_pcb(model, pcb)
    return pcb


def _locks(pcb: Path) -> list[bool]:
    return [placement_anchor.is_locked(n) for n in track_lock.items(write_layer.load(pcb))]


def _uuids(pcb: Path) -> list[str]:
    return [raw_geometry.direct_uuid(n) for n in track_lock.items(write_layer.load(pcb))]


def _new_locks(source: Path, done: dict) -> list[bool]:
    """The lock state of the items the revision has and its source has not."""
    old, out = set(_uuids(source)), write_layer.load(done["output_pcb"])
    return [placement_anchor.is_locked(n) for n in track_lock.items(out) if raw_geometry.direct_uuid(n) not in old]


def test_lock_copper_by_net_uuid_and_area_and_names_what_it_did_not_find(tmp_path: Path) -> None:
    pcb, lock = _board(tmp_path, barrier=True), _tools()["lock_copper"]
    ids = _uuids(pcb)

    done = lock(str(pcb), uuids=[ids[0], "nope"], nets=["SIG"])
    assert done["status"] == "incomplete" and done["not_found"] == {"nets": ["SIG"], "uuids": ["nope"], "areas": []}
    assert [r["uuid"] for r in done["changed"]] == [ids[0]] and done["changed"][0]["net"] == "OTHER"
    assert _locks(pcb) == [True, False, False, False, False, False]

    # the area takes the via at (10, 0.5) alone: the tracks that end there reach out of it
    done = lock(str(pcb), areas=[{"x_min": 9, "y_min": 0, "x_max": 11, "y_max": 1}, {"x_min": 0, "y_min": 0, "x_max": 1, "y_max": 1}])
    assert done["not_found"]["areas"] == [1] and [r["kind"] for r in done["changed"]] == ["via"]

    done = lock(str(pcb), nets=["OTHER"])
    assert done["status"] == "ok" and done["changed_count"] == 4 and done["unchanged_count"] == 2, done
    assert all(_locks(pcb))

    before = pcb.read_bytes()
    assert lock(str(pcb), nets=["OTHER"])["changed_count"] == 0 and pcb.read_bytes() == before

    done = lock(str(pcb), locked=False, nets=["OTHER"])
    assert done["status"] == "ok" and not any(_locks(pcb))
    assert lock(str(pcb))["code"] == "invalid_argument"
    assert lock(str(pcb), areas=[{"x_min": 0}])["code"] == "invalid_argument"


def test_unlocking_an_item_of_a_locked_group_says_it_stays_locked(tmp_path: Path) -> None:
    pcb = _board(tmp_path)
    root = write_layer.load(pcb)
    first = _uuids(pcb)[0]
    root.append(parse_string(f'(group "g" (uuid "99999999-0000-4000-8000-000000000001") (locked yes) (members "{first}"))'))
    write_layer.save(root, pcb)
    assert [raw_geometry.direct_uuid(n) for n in track_lock.locked_items(write_layer.load(pcb))] == [first]
    done = _tools()["lock_copper"](str(pcb), locked=False, uuids=[first])
    assert done["status"] == "incomplete" and [r["uuid"] for r in done["still_locked_by_group"]] == [first]


def test_a_lock_that_does_not_read_back_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _board(tmp_path)
    before, save = pcb.read_bytes(), write_layer.save

    def corrupted(root, path, **kw):
        track_lock.set_lock(track_lock.items(root)[-1], True)
        return save(root, path, **kw)

    monkeypatch.setattr(write_layer, "save", corrupted)
    done = _tools()["lock_copper"](str(pcb), uuids=[_uuids(pcb)[0]])
    assert done["code"] == "write_not_verified" and pcb.read_bytes() == before, done


def test_add_traces_writes_locked_and_does_not_claim_it_for_a_skipped_duplicate(tmp_path: Path) -> None:
    pcb, add = make_board(tmp_path), _tools()["add_traces"]
    spec = {"start": [4, 5], "end": [6, 5], "net": "SIG"}
    done = add(str(pcb), [spec], check_copper=False, locked=True)
    assert done["added"] == 1 and _locks(pcb) == [True], done
    again = add(str(pcb), [spec], check_copper=False, locked=True)
    assert again["status"] == "incomplete" and "lock_copper" in again["reason"], again


def test_the_router_is_handed_a_copy_with_every_track_locked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _board(tmp_path, barrier=True)
    before, seen = pcb.read_bytes(), []

    def fake(script, args, **kw):
        seen.append((Path(args[0]), _locks(Path(args[0])), Path(args[0]).with_suffix(".kicad_pro").is_file()))
        raise krt.KicadRoutingToolsError("stop here")

    monkeypatch.setattr(krt, "run_router_script", fake)
    monkeypatch.setattr(krt, "find_kicad_routing_tools", lambda: tmp_path)
    with pytest.raises(krt.KicadRoutingToolsError, match="stop here"):
        krt.run_kicad_routing_tools(pcb, tmp_path / "out" / pcb.name)
    [(handed, locks, has_project)] = seen
    assert handed != pcb and locks == [True] * 6 and has_project and pcb.read_bytes() == before


def test_lost_copper_names_what_the_routed_copy_removed_or_changed(tmp_path: Path) -> None:
    pcb = _board(tmp_path)
    _tools()["lock_copper"](str(pcb), uuids=[_uuids(pcb)[0]])
    routed = tmp_path / "routed.kicad_pcb"
    root = write_layer.load(pcb)
    moved, gone = track_lock.items(root)[:2]
    write_layer.set_number(moved.find("start"), 0, 11)
    root.children.remove(gone)
    write_layer.save(root, routed)
    assert [(r["uuid"], r["locked"], r["net"]) for r in routing.lost_copper(pcb, routed)] == [
        (_uuids(pcb)[0], True, "OTHER"), (_uuids(pcb)[1], False, "OTHER")]
    assert routing.lost_copper(pcb, pcb) == []


def test_confirm_route_refuses_a_changed_locked_item_and_writes_locked(tmp_path: Path) -> None:
    pcb, confirm = make_board(tmp_path), _tools()["confirm_route"]
    specs = [{"start": [4, 10], "end": [16, 10], "width_mm": 0.25, "layer": "F.Cu", "net": "SIG"}]
    row = {"uuid": "u-1", "kind": "segment", "net": "OTHER", "locked": True}
    bound, _ = checkpoint.bind_project(pcb)
    token = routing._register_proposal(pcb, specs, [], ["existing_copper_removed"], bound=bound, lost=[row])
    before = pcb.read_bytes()
    done = confirm(str(pcb), token, acknowledge_router_flags=True)
    assert done["code"] == "locked_copper_changed" and "u-1" in done["reason"] and pcb.read_bytes() == before, done

    token = routing._register_proposal(pcb, specs, [], bound=bound, lost=[{**row, "locked": False}])
    assert confirm(str(pcb), token, locked=True)["status"] == "confirmed"
    assert _locks(pcb) == [True]


def test_a_proposal_that_lost_copper_is_flagged() -> None:
    assert routing._router_flags({"existing_copper_lost": [{"uuid": "u"}]}) == ["existing_copper_removed"]
    assert routing._router_flags({"existing_copper_lost": []}) == []


def test_stitching_and_pad_stitching_and_grid_vias_are_written_locked(tmp_path: Path) -> None:
    island = island_board(tmp_path / "a")
    found = sv.propose_stitching_vias(island, ["GND"], output_dir=tmp_path / "a-out", locked=True)
    done = sv.confirm_stitching_vias(island, found["revision_token"])
    assert done["status"] == "stitched" and _new_locks(island, done) == [True], done

    pcb = stitch_board(tmp_path / "b", *BOTH, smd("U1"))
    found = psv.propose_pad_stitching_vias(pcb, output_dir=tmp_path / "b-out", locked=True)
    done = psv.confirm_pad_stitching_vias(pcb, found["revision_token"])
    assert done["status"] == "stitched" and _new_locks(pcb, done) == [True], done

    zone = str(next(n for n in write_layer.load(pcb).children if not n.is_atom and n.name == "zone").find("uuid").values[0])
    found = vg.propose_via_grid(pcb, [{"zone": zone, "pitch": 4, "size": 0.6, "drill": 0.3, "pad_distance": 0.3}], output_dir=tmp_path / "c-out", locked=True)
    assert found["status"] == "proposed", found
    done = psv.confirm_pad_stitching_vias(pcb, found["revision_token"])
    assert done["status"] == "stitched" and set(_new_locks(pcb, done)) == {True}, done


def test_via_edits_and_guided_route_write_locked(tmp_path: Path) -> None:
    pcb, tools = make_board(tmp_path), _tools()
    add = {"action": "add", "at": [10, 10], "net": "SIG", "size_mm": 0.6, "drill_mm": 0.3}
    found = tools["propose_via_edits"](str(pcb), [add], str(tmp_path / "v"), locked=True)
    done = te.confirm_track_edit(pcb, found["revision_token"])
    assert done["status"] == "edited" and _locks(Path(done["output_pcb"])) == [True], done

    found = gr.propose_guided_route(pcb, [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}],
                                    grid_mm=0.5, output_dir=tmp_path / "g", locked=True)
    done = gr.confirm_guided_route(pcb, found["revision_token"])
    assert done["status"] == "applied" and set(_locks(Path(done["output_pcb"]))) == {True}, done


@pytest.mark.needs_krt
def test_the_router_does_not_cross_or_move_a_hand_laid_track(tmp_path: Path) -> None:
    """The cause, with the real router: unlocked tracks across the way stay whole and nothing new crosses them."""
    pcb = _board(tmp_path, barrier=True)
    tools = _tools()
    found = tools["propose_route_with_retry"](str(pcb), backend="kicad_routing_tools", max_attempts=1)
    assert found["status"] == "pending_confirmation", found
    assert found["attempts"][0]["existing_copper_lost"] == []
    assert tools["confirm_route"](str(pcb), found["revision_token"])["status"] == "confirmed"
    report = routing.kicad_cli.run_drc(pcb)
    assert not [v for v in report["violations"] if v["type"] in ("tracks_crossing", "shorting_items")], report["violations"]
