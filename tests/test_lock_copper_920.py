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
from boardproof import testpoint_placement as tpp, via_edit
from boardproof import drc_limits, report_nets
from boardproof.routers import kicad_routing_tools as krt
from boardproof.toolsets import placement, routing, verification
from tests.test_guided_route import make_board
from tests.test_pad_stitching_vias import BOTH, board as stitch_board, smd
from tests.test_testpoint_placement import board as testpoint_board, pour, tp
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
    # the barrier leaves SIG open: the answer names it and says that existing copper is not moved
    assert found["best_attempt_drc_summary"]["open_nets"] == ["SIG"], found
    assert "SIG" in found["warning"] and "existing copper may be what blocks" in found["warning"], found["warning"]
    assert tools["confirm_route"](str(pcb), found["revision_token"])["status"] == "confirmed"
    report = routing.kicad_cli.run_drc(pcb)
    assert not [v for v in report["violations"] if v["type"] in ("tracks_crossing", "shorting_items")], report["violations"]


# --- review round 1: from a router result to the refusal, every path -----------------------------

def _drop_first_track(pcb: Path) -> None:
    root = write_layer.load(pcb)
    root.children.remove(track_lock.items(root)[0])
    write_layer.save(root, pcb)


def _stub_krt(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(_input, output, **_kw):
        Path(output).parent.mkdir(parents=True, exist_ok=True)
        Path(output).write_bytes(Path(_input).read_bytes())
        _drop_first_track(Path(output))
        return {"exit_code": 0, "elapsed_s": 0, "log": {}}

    monkeypatch.setattr(krt, "check_availability", lambda: {"status": "complete"})
    monkeypatch.setattr(krt, "run_kicad_routing_tools", run)


def _stub_freerouting(monkeypatch: pytest.MonkeyPatch) -> None:
    """pcbnew and Freerouting replaced: the "imported" copy has lost the first track."""
    def specctra(command, *args, **_kw):
        if command == "export":
            Path(args[1]).write_bytes(b"(pcb x)")
        else:
            _drop_first_track(Path(args[0]))
        return {"ok": True}

    monkeypatch.setattr(routing, "_freerouting_problem", lambda *_a: None)
    monkeypatch.setattr(routing, "run_kicad_specctra", specctra)
    monkeypatch.setattr(routing, "run_freerouting", lambda *_a, **_k: {})


@pytest.mark.parametrize(("tool", "kwargs", "stub"), [
    ("propose_route_with_retry", {"backend": "kicad_routing_tools", "max_attempts": 1}, _stub_krt),
    ("propose_route_with_retry", {"max_attempts": 1}, _stub_freerouting),
    ("propose_route_with_freerouting", {}, _stub_freerouting),
], ids=["krt", "freerouting-retry", "freerouting"])
def test_a_route_that_lost_a_locked_track_cannot_be_confirmed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                              tool: str, kwargs: dict, stub) -> None:
    pcb, tools = _board(tmp_path), _tools()
    tools["lock_copper"](str(pcb), nets=["OTHER"])
    stub(monkeypatch)
    before = pcb.read_bytes()
    found = tools[tool](str(pcb), **kwargs)
    assert found["status"] == "pending_confirmation" and "existing_copper_removed" in found["router_flags"], found
    if tool == "propose_route_with_retry":  # nothing was added: SIG stays open and the answer says so
        assert "SIG" in found["best_attempt_drc_summary"]["open_nets"] and "stay open" in found["warning"], found["warning"]
    done = tools["confirm_route"](str(pcb), found["revision_token"], acknowledge_router_flags=True)
    assert done["code"] == "locked_copper_changed" and pcb.read_bytes() == before, done


def _lock_step_does_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(track_lock, "set_lock", lambda *_a: None)


def _refused(done: dict) -> None:
    assert done.get("ok") is False and done.get("code") == "write_not_verified", done


def test_confirm_route_and_add_traces_refuse_a_lock_that_was_not_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb, tools = make_board(tmp_path), _tools()
    specs = [{"start": [4, 10], "end": [16, 10], "width_mm": 0.25, "layer": "F.Cu", "net": "SIG"}]
    bound, _ = checkpoint.bind_project(pcb)
    token = routing._register_proposal(pcb, specs, [], bound=bound)
    before = pcb.read_bytes()
    _lock_step_does_nothing(monkeypatch)
    _refused(tools["confirm_route"](str(pcb), token, locked=True))
    _refused(tools["add_traces"](str(pcb), specs, check_copper=False, locked=True))
    assert pcb.read_bytes() == before


def test_confirm_route_says_that_a_skipped_duplicate_is_not_locked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb, tools = make_board(tmp_path), _tools()
    spec = {"start": [4, 10], "end": [16, 10], "width_mm": 0.25, "layer": "F.Cu", "net": "SIG"}
    tools["add_traces"](str(pcb), [spec], check_copper=False)
    bound, _ = checkpoint.bind_project(pcb)
    done = tools["confirm_route"](str(pcb), routing._register_proposal(pcb, [spec], [], bound=bound), locked=True)
    assert done["status"] == "incomplete" and "lock_copper" in done["reason"] and _locks(pcb) == [False], done

    # not measured and not all locked: the answer gives both reasons
    monkeypatch.setattr(routing, "_drc_of_board", lambda *_a: {"status": "incomplete", "reason": "no kicad-cli"})
    done = tools["confirm_route"](str(pcb), routing._register_proposal(pcb, [spec], [], bound=checkpoint.bind_project(pcb)[0]),
                                  locked=True)
    assert "not measured" in done["reason"] and "lock_copper" in done["reason"], done


def test_via_confirms_refuse_a_lock_that_was_not_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    island = island_board(tmp_path / "a")
    stitching = sv.propose_stitching_vias(island, ["GND"], output_dir=tmp_path / "a-out", locked=True)
    pads = stitch_board(tmp_path / "b", *BOTH, smd("U1"))
    padded = psv.propose_pad_stitching_vias(pads, output_dir=tmp_path / "b-out", locked=True)
    plain = make_board(tmp_path / "g")
    guided = gr.propose_guided_route(plain, [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}],
                                     grid_mm=0.5, output_dir=tmp_path / "g-out", locked=True)
    _lock_step_does_nothing(monkeypatch)
    _refused(sv.confirm_stitching_vias(island, stitching["revision_token"]))
    _refused(psv.confirm_pad_stitching_vias(pads, padded["revision_token"]))
    _refused(gr.confirm_guided_route(plain, guided["revision_token"]))


def test_testpoint_vias_and_tracks_are_written_locked_and_read_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = testpoint_board(tmp_path, pour("GND", "B.Cu"), tp("TP1", "GND"))
    found = tpp.propose_testpoint_placement(pcb, output_dir=tmp_path / "out", locked=True)
    done = tpp.confirm_testpoint_placement(pcb, found["revision_token"])
    assert done["status"] == "placed" and _new_locks(pcb, done) == [True, True], done

    found = tpp.propose_testpoint_placement(pcb, output_dir=tmp_path / "out2", locked=True)
    _lock_step_does_nothing(monkeypatch)
    _refused(tpp.confirm_testpoint_placement(pcb, found["revision_token"]))


def test_the_tools_pass_locked_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mcp = MCPServer("t")
    routing.build(mcp)
    verification.build(mcp)
    placement.build(mcp)
    tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]
    got: dict[str, object] = {}

    def record(name: str):
        def fake(*_a, **kw):
            got[name] = kw.get("locked")
            return {}
        return fake

    for module, name in ((psv, "propose_pad_stitching_vias"), (vg, "propose_via_grid"), (via_edit, "propose_via_edits"),
                         (gr, "propose_guided_route"), (sv, "propose_stitching_vias"), (tpp, "propose_testpoint_placement")):
        monkeypatch.setattr(module, name, record(name))
    pcb = str(tmp_path / "b.kicad_pcb")
    tools["propose_pad_stitching_vias"](pcb, locked=True)
    tools["propose_via_grid"](pcb, [], locked=True)
    tools["propose_via_edits"](pcb, [], locked=True)
    tools["propose_guided_route"](pcb, [], locked=True)
    tools["propose_stitching_vias"](pcb, locked=True)
    tools["propose_testpoint_placement"](pcb, locked=True)
    assert len(got) == 6 and set(got.values()) == {True}, got


# --- review round 3: the open nets are called complete only when that is proven ------------------

def _entry(net: str) -> dict:
    return {"items": [{"description": f"Pad 1 [{net}] of R1 on F.Cu"}]}


def test_the_open_nets_are_partial_when_kicad_cut_its_list(tmp_path: Path) -> None:
    pcb = make_board(tmp_path)  # no copper on it
    limit = drc_limits.list_limit("unconnected_items")
    summary = {"unconnected_count": limit, **routing._open_nets(pcb, {"unconnected_items": [_entry("SIG")] * limit})}
    assert summary["open_nets"] == ["SIG"] and summary["open_nets_complete"] is False
    note = routing._open_note(pcb, summary)
    assert f"at least {limit} connection(s)" in note and "may be incomplete" in note and "already on the board" not in note, note

    summary = {"unconnected_count": 1, **routing._open_nets(pcb, {"unconnected_items": [_entry("SIG")]})}
    assert summary["open_nets_complete"] is True
    note = routing._open_note(pcb, summary)
    assert "at least" not in note and "incomplete" not in note, note


def test_a_link_whose_net_cannot_be_told_is_counted_and_said(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = make_board(tmp_path)
    report = {"unconnected_items": [_entry("SIG"), _entry("NOPE")]}
    summary = {"unconnected_count": 2, **routing._open_nets(pcb, report)}
    assert (summary["open_links_net_unknown"], summary["open_nets_complete"]) == (1, False)
    note = routing._open_note(pcb, summary)
    assert "SIG and 1 link(s) whose net cannot be told" in note and "may be incomplete" in note, note

    def unreadable(_root):
        raise raw_geometry.RawGeometryError("no")

    monkeypatch.setattr(report_nets.BoardNets, "of_board", unreadable)
    assert routing._open_nets(pcb, report) == {"open_nets": [], "open_links_net_unknown": 2, "open_nets_complete": False}


def test_a_long_list_of_open_nets_is_cut_and_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = make_board(tmp_path)
    names = [f"N{i:03d}" for i in range(60)]
    monkeypatch.setattr(report_nets.BoardNets, "of_board", lambda _root: report_nets.BoardNets(names))
    summary = {"unconnected_count": 60, **routing._open_nets(pcb, {"unconnected_items": [_entry(n) for n in names]})}
    assert (len(summary["open_nets"]), summary["open_nets_total"], summary["open_nets_complete"]) == (50, 60, False)
    note = routing._open_note(pcb, summary)
    assert "N019" in note and "N020" not in note and "40 more" in note, note
