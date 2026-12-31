"""Issue 639: add, remove and move named vias (propose_via_edits, applied by confirm_track_edit), and why KiCad gives
a via that lies in a pour another net (the ``cause`` of a net difference).

Board: ``simple_led`` (two copper layers, a net table) with VCC copper added through the write layer: a B.Cu track from
the VCC pin of J1 to via 1 and an F.Cu track from there to the VCC pad of R1, and a lone GND via 2. Coordinates are the
raw page coordinates; what was written is read back from the raw tokens. ``poured`` is the same with GND pours that
kicad-cli filled. The DRC of the dry run is a stub except where KiCad's answer is the point.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.client.client import Client
from mcp.server.mcpserver import MCPServer

from boardproof import changed_copper, kicad_cli, net_propagation, raw_geometry, track_edit as te, write_layer
from boardproof import via_edit as ve
from boardproof.server import build_server
from boardproof.toolsets import routing
from tests._fixture_copy import copy_fixture
from tests.test_net_check_writers import _tools
from tests.test_orphan_footprints import _cli
from tests.test_zone_islands import island_board

needs_kicad = pytest.mark.skipif(not _cli(), reason="kicad-cli not installed")
U = "00000000-0000-4000-8000-0000000006{:02d}"
HUB = (146.0, 92.0)


def _via(n: int, at, net: str, more: str = "") -> str:
    return f'(via (at {at[0]} {at[1]}) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") {more} (net {net}) (uuid "{U.format(n)}"))'


def _seg(n: int, a, b, layer: str, net: str) -> str:
    return f'(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width 0.25) (layer "{layer}") (net {net}) (uuid "{U.format(n)}"))'


COPPER = (_via(1, HUB, "1"), _via(2, (150, 94), "3"), _seg(3, (141, 86.23), HUB, "B.Cu", "1"), _seg(4, HUB, (147.5, 85.5), "F.Cu", "1"))


def _append(pcb: Path, *texts: str) -> None:
    root = write_layer.load(pcb)
    for text in texts:
        root.append(parse_string(text))
    write_layer.save(root, pcb)


@pytest.fixture()
def board(tmp_path: Path) -> Path:
    pcb = island_board(tmp_path, ring=None, front=False, refill=False, extra=COPPER)
    root = write_layer.load(pcb)
    root.children[:] = [c for c in root.children if c.is_atom or c.name != "zone"]
    write_layer.save(root, pcb)
    return pcb


@pytest.fixture(scope="module")
def filled(tmp_path_factory) -> Path:
    return island_board(tmp_path_factory.mktemp("filled"), ring=None)


@pytest.fixture()
def poured(filled: Path, tmp_path: Path) -> Path:
    copy_fixture(filled.parent, tmp_path / "poured")
    return tmp_path / "poured" / filled.name


def _no_links(pcb: Path, **_kw) -> dict:
    return {"violations": [], "unconnected_items": [], "ignored_checks": []}


def _description(tool: str) -> str:
    mcp = MCPServer("test")
    routing.build(mcp)
    return next(t.description for t in mcp._tool_manager.list_tools() if t.name == tool)


def _propose(pcb: Path, *edits: dict, drc=_no_links) -> dict:
    return ve.propose_via_edits(pcb, list(edits), drc=drc)


def _read(pcb: Path) -> dict[str, dict]:
    root = write_layer.load(pcb)
    table = raw_geometry.net_table(root)
    return {te.uuid(n): {"at": te.xy(n, "at"), "size": float(n.find("size").values[0]), "drill": float(n.find("drill").values[0]),
                         "layers": [str(v) for v in n.find("layers").values], "net": raw_geometry.net_name(n, table),
                         "kind": [str(c.value) for c in n.children if c.is_atom]}
            for n in root.children if not n.is_atom and n.name == "via"}


def test_one_call_adds_removes_and_moves_and_touches_nothing_else(board: Path) -> None:
    before = board.read_bytes()
    add = {"action": "add", "at": [144, 95], "net": "VCC", "size_mm": 0.8, "drill_mm": 0.4}
    proposal = _propose(board, add, {"action": "remove", "uuid": U.format(1)},
                        {"action": "move", "at": [150, 94], "net": "GND", "to": [151.0000000004, 94.5]})
    assert proposal["status"] == "proposed" and proposal["frame"] == "page", proposal
    assert board.read_bytes() == before
    done = te.confirm_track_edit(board, proposal["revision_token"])
    assert done["status"] == "edited", done
    [new] = proposal["added"]
    assert (done["vias_added"], done["vias_removed"], done["vias_moved"], done["segments_removed"]) == (1, 1, 1, 0)
    assert (done["added_uuids"], done["moved_uuids"]) == ([new["uuid"]], [U.format(2)])
    through = {"layers": ["F.Cu", "B.Cu"], "kind": []}
    assert _read(Path(done["output_pcb"])) == {
        U.format(2): {"at": (151.0, 94.5), "size": 0.6, "drill": 0.3, "net": "GND", **through},
        new["uuid"]: {"at": (144.0, 95.0), "size": 0.8, "drill": 0.4, "net": "VCC", **through}}
    assert board.read_bytes() == before
    checked = changed_copper.check_changed_copper(done["output_pcb"], confirm_result=done)  # as the tool text says
    assert checked["status"] != "error" and checked["summary"]["changed_items"] == 2, checked


def test_a_pure_removal_leaves_nothing_for_the_copper_check_as_the_tool_text_says(board: Path) -> None:
    proposal = _propose(board, {"action": "remove", "uuid": U.format(2)})
    done = te.confirm_track_edit(board, proposal["revision_token"])
    assert changed_copper.check_changed_copper(done["output_pcb"], confirm_result=done)["status"] == "error"
    assert "a call that only removed vias leaves nothing to check there" in _description("propose_via_edits")


@needs_kicad
def test_a_removal_says_what_it_cuts_off(board: Path) -> None:
    kicad_cli.resave(board)  # KiCad gives the pads of this old file the uuids the comparison goes by
    proposal = _propose(board, {"action": "remove", "at": list(HUB), "net": "VCC"}, drc=None)
    assert proposal["status"] == "proposed", proposal
    [row] = proposal["removed"]
    assert {(t["kind"], t["uuid"], t["layer"]) for t in row["touches"]} == {("track", U.format(3), "B.Cu"), ("track", U.format(4), "F.Cu")}
    assert [c["net"] for c in proposal["cut_off"]] == ["VCC"], proposal["cut_off"]
    assert "opens a link, or may open one, on net(s) VCC" in proposal["note"]


@needs_kicad
def test_vias_that_cut_a_pour_in_two_are_seen_after_the_refill(poured: Path) -> None:
    """A wall of VCC vias across both GND pours: only a refilled zone shows that GND falls apart."""
    wall = [ADD | {"at": [147.5, round(79 + 0.4 * i, 1)]} for i in range(44)]
    proposal = _propose(poured, *wall, drc=None)
    assert ("GND", 0) in {(c["net"], c["before"]) for c in proposal["cut_off"] if c["after"] > c["before"]}, proposal["cut_off"]


def test_a_dry_run_whose_drc_fails_gives_no_token(board: Path) -> None:
    def broken(pcb, **_kw):
        raise kicad_cli.KicadCliError("no report")

    proposal = _propose(board, {"action": "remove", "uuid": U.format(1)}, drc=broken)
    assert proposal["status"] == "incomplete" and proposal["revision_token"] is None and "no report" in proposal["reason"], proposal


ADD = {"action": "add", "at": [144, 95], "net": "VCC", "size_mm": 0.6, "drill_mm": 0.3}
REFUSED = {
    "unknown net": (ADD | {"net": "VC"}, "did you mean 'VCC'"),
    "unknown layer": (ADD | {"layers": ["F.Cu", "In1.Cu"]}, "'In1.Cu' is no copper layer"),
    "one layer": (ADD | {"layers": ["F.Cu"]}, "two different copper layers"),
    "drill": (ADD | {"drill_mm": 0.6}, "drill_mm 0.6 must be below size_mm 0.6"),
    "missing": ({k: v for k, v in ADD.items() if k != "drill_mm"}, "add needs 'drill_mm'"),
    "not taken": ({"action": "remove", "uuid": U.format(1), "to": [1, 1]}, "remove takes no 'to'"),
    "two names": ({"action": "remove", "uuid": U.format(1), "net": "VCC"}, "either uuid, or at with net"),
    "no via there": ({"action": "remove", "at": [146.1, 92], "net": "VCC"}, "no via of net 'VCC' at"),
    "a track's uuid": ({"action": "remove", "uuid": U.format(3)}, "no via has the uuid"),
    "point KiCad cannot hold": (ADD | {"at": [1e7, 5]}, ".at 10000000.0 is beyond"),
    "target KiCad cannot hold": ({"action": "move", "uuid": U.format(1), "to": [5, -1e7]}, ".to -10000000.0 is beyond"),
    "size KiCad cannot hold": (ADD | {"size_mm": 1e7}, ".size_mm 10000000.0 is beyond"),
    "occupied": (ADD | {"at": list(HUB)}, "would share the point"),
}


@pytest.mark.parametrize("case", REFUSED)
def test_a_bad_edit_refuses_the_whole_call(board: Path, case: str) -> None:
    edit, words = REFUSED[case]
    proposal = _propose(board, {"action": "remove", "uuid": U.format(2)}, edit)
    assert proposal["status"] == "refused" and proposal["revision_token"] is None, proposal
    assert words in proposal["reason"], proposal["reason"]


def test_a_via_named_twice_locked_or_in_a_group_is_refused(board: Path) -> None:
    remove = {"action": "remove", "uuid": U.format(2)}
    assert "named twice" in _propose(board, remove, {"action": "move", "at": [150, 94], "net": "GND", "to": [151, 94]})["reason"]
    _append(board, _via(5, (152, 95), "3", "(locked yes)"), f'(group "g" (uuid "{U.format(6)}") (members "{U.format(2)}"))')
    assert "group member" in _propose(board, remove)["reason"]
    assert "locked" in _propose(board, {"action": "move", "uuid": U.format(5), "to": [151, 95]})["reason"]


def test_vias_may_swap_places_and_a_move_to_the_same_point_is_nothing(board: Path) -> None:
    swap = [{"action": "move", "uuid": U.format(1), "to": [150, 94]}, {"action": "move", "uuid": U.format(2), "to": list(HUB)}]
    assert _propose(board, *swap)["status"] == "proposed"
    replaced = [{"action": "remove", "uuid": U.format(1)}, ADD | {"at": list(HUB)}]
    assert _propose(board, *replaced)["status"] == "proposed"
    same = _propose(board, {"action": "move", "uuid": U.format(2), "to": [150, 94]})
    assert same["status"] == "nothing_to_do" and same["revision_token"] is None, same


def test_touches_names_only_copper_of_the_vias_own_net(board: Path) -> None:
    _append(board, _seg(5, (150, 94), (151, 94), "F.Cu", "3"), _seg(6, (150, 94), (150, 95), "B.Cu", "1"))
    [row] = _propose(board, {"action": "remove", "uuid": U.format(2)})["removed"]
    assert [t["uuid"] for t in row["touches"]] == [U.format(5)]


@needs_kicad
def test_a_blind_and_a_buried_via_are_read_by_kicad_as_such(board: Path) -> None:
    root = write_layer.load(board)
    table = root.find("layers")
    table.children[1:1] = [parse_string('(1 "In1.Cu" signal)'), parse_string('(2 "In2.Cu" signal)')]
    write_layer.save(root, board)
    proposal = _propose(board, ADD | {"layers": ["In1.Cu", "F.Cu"]}, ADD | {"layers": ["In1.Cu", "In2.Cu"]})  # stacked: one common layer
    out = Path(te.confirm_track_edit(board, proposal["revision_token"])["output_pcb"])
    kicad_cli.resave(out)
    read = _read(out)
    assert [(read[r["uuid"]]["kind"], read[r["uuid"]]["layers"]) for r in proposal["added"]] == [
        (["blind"], ["F.Cu", "In1.Cu"]), (["buried"], ["In1.Cu", "In2.Cu"])]


@pytest.mark.parametrize("fault", ["added via elsewhere", "added via with one more token", "removed via survives"])
def test_the_self_check_fires_on_a_corrupted_write(board: Path, monkeypatch, fault: str) -> None:
    proposal = _propose(board, ADD, {"action": "remove", "uuid": U.format(1)})
    real = te._apply

    def corrupt(root, plan):
        kept = next(n for n in root.children if not n.is_atom and n.name == "via" and te.uuid(n) == U.format(1))
        real(root, plan)
        if fault == "removed via survives":
            root.children.append(kept)
            return
        new = next(n for n in root.children if te.uuid(n) == plan["add"][0]["uuid"])
        if fault == "added via elsewhere":
            write_layer.set_number(new.find("at"), 0, 144.1)
        else:
            new.append(parse_string("(locked yes)"))

    monkeypatch.setattr(te, "_apply", corrupt)
    done = te.confirm_track_edit(board, proposal["revision_token"])
    assert done["ok"] is False and done["code"] == "write_not_verified" and not Path(proposal["output_pcb"]).exists(), done


@needs_kicad
def test_a_via_in_a_pour_says_why_kicad_gives_it_another_net(poured: Path) -> None:
    """Two VCC vias in the GND fill, one with a VCC track on it: KiCad renames only the bare one, and the answer says why."""
    _append(poured, _seg(7, (151, 94), (152, 94), "F.Cu", '"VCC"'))
    proposal = _propose(poured, ADD, ADD | {"at": [151, 94]})
    done = _tools()["confirm_track_edit"](str(poured), proposal["revision_token"])
    assert done["status"] == "incomplete", done
    [row] = done["net_differences"]
    assert (row["uuid"], row["written_net"], row["kicad_net"]) == (proposal["added"][0]["uuid"], "VCC", "GND")
    cause = row["cause"]
    assert cause["kind"] == "in_pour_without_own_copper" and cause["pour_net"] == "GND" and cause["layers"] == ["F.Cu", "B.Cu"]
    assert "track of net 'VCC'" in cause["resolved_by"] and "before the zones are refilled" in cause["resolved_by"]
    hint = (f"via {row['uuid']} lies in a zone of net 'GND' and touches no track of its own net 'VCC': "
            "add the track first, ending where the via is to sit, then add or move the via")
    assert hint in done["reason"] and hint in row["reason"], done["reason"]


@needs_kicad
def test_the_track_first_and_the_via_second_keeps_the_net_in_a_pour(poured: Path) -> None:
    """The advice of the message, followed (issue 695). add_traces counts from the board origin (136, 77.5)."""
    tools = _tools()
    track = tools["add_traces"](str(poured), [{"start": [16, 16.5], "end": [15, 16.5], "width_mm": 0.25, "layer": "F.Cu", "net": "VCC"}])
    assert track["status"] == "incomplete", track
    proposal = _propose(poured, ADD | {"at": [151, 94]})
    done = tools["confirm_track_edit"](str(poured), proposal["revision_token"])
    assert "net_differences" not in done, done


@needs_kicad
def test_two_pending_proposals_get_folders_of_their_own_across_tools(poured: Path) -> None:
    """Issue 695: the via and track tools share one folder name; no proposal takes another's folder."""
    first = _propose(poured, ADD)
    second = te.propose_track_end_moves(poured, [{"uuid": U.format(99), "end": "start", "to": [1, 1]}])
    assert second["status"] != "proposed"  # a refused proposal
    second = _propose(poured, ADD | {"at": [151, 94]})
    paths = [Path(p["output_pcb"]) for p in (first, second)]
    assert paths[0].parent.name == f"{poured.parent.name}_track_edit" and paths[0] != paths[1], paths
    for proposal, path in zip((first, second), paths, strict=True):
        done = _tools()["confirm_track_edit"](str(poured), proposal["revision_token"])
        assert Path(done["output_pcb"]) == path and path.is_file(), done
    third = _propose(poured, ADD)
    assert third["status"] == "proposed" and Path(third["output_pcb"]).parent not in {p.parent for p in paths}, third


def _cause(pcb: Path, n: int, net: str) -> dict:
    def rename(scratch: Path) -> None:
        root = write_layer.load(scratch)
        write_layer.set_string(next(c for c in root.children if te.uuid(c) == U.format(n)).find("net"), 0, net)
        write_layer.save(root, scratch)

    [row] = net_propagation.check_written(pcb, {U.format(n)}, save=rename)["net_differences"]
    assert ("add the track first" in row["reason"]) == (row["cause"]["kind"] == "in_pour_without_own_copper"), row
    return row["cause"]


def test_a_via_that_touches_other_copper_is_not_put_down_to_the_pour(poured: Path) -> None:
    _append(poured, _via(8, (141, 88.77), '"VCC"'), _via(9, (144, 95), '"VCC"'))
    on_a_pad = _cause(poured, 8, "GND")
    assert on_a_pad["kind"] == "touches_other_copper" and {(t["kind"], t["net"]) for t in on_a_pad["touches"]} == {("pad", "GND")}, on_a_pad
    assert _cause(poured, 9, "LED_ANODE")["kind"] == "not_determined"  # it lies in the GND fill, not in one of the net KiCad gave
    _append(poured, f'(gr_line (start 1 1) (end 2 2) (stroke (width 0.2) (type solid)) (layer "F.Cu") (net "GND") (uuid "{U.format(10)}"))')
    assert _cause(poured, 9, "GND")["kind"] == "not_determined"  # a copper graphic of GND: its shape is not read


def test_the_tool_is_reached_through_the_server(board: Path) -> None:
    async def call() -> dict:
        async with Client(build_server()) as client:
            await client.call_tool("load_toolset", {"name": "routing"})
            result = await client.call_tool("propose_via_edits", {"pcb_path": str(board), "edits": [ADD | {"drill": 0.3}]})
            return json.loads(result.content[0].text)

    answer = asyncio.run(call())
    assert answer["status"] == "refused" and "unknown key 'drill' (did you mean 'drill_mm'?)" in answer["reason"], answer
