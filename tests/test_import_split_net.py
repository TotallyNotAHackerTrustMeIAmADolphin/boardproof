"""Issue 928: a pin that leaves a net that goes on is renetted and the net keeps its copper; copper that touches the
leaving pad keeps that pad, and only that pad, on its net; the confirm reads the schematic the proposal named.

The netlist is kicad-cli's export of the rung-1 sheets with named nodes moved to another net, which reaches what a
schematic edit of that fixture cannot (a GND pin that gets its own net); one test edits the sheets themselves."""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.client.client import Client

from boardproof import raw_geometry, write_layer
from boardproof import schematic_import as si
from boardproof.server import build_server
from tests import _kicad_faults as faults
from tests._fixture_copy import copy_fixture
from tests.test_import_conflicting_copper import _node
from tests.test_import_net_rename import _relabel_first
from tests.test_schematic_import import NAME, RUNG1, _edit_sch, _first_revision, _kicad_cli_available

pytestmark = pytest.mark.skipif(not _kicad_cli_available(), reason="kicad-cli not installed")


def _moved(moves: dict[tuple[str, str], str]):
    """An exporter: the real netlist with each ``(ref, pin)`` of ``moves`` on the named net."""

    def export(sch: Path, out: Path):
        from kicad_tools.operations.netlist import Netlist
        from kicad_tools.sexp import SExp

        si._kicad_cli_export(sch, out)
        tree = write_layer.load(out)
        nets = tree.find_children("nets")[0]
        taken = []
        for net in nets.find_children("net"):
            for node in net.find_children("node"):
                key = (node.find_children("ref")[0].get_string(0), node.find_children("pin")[0].get_string(0))
                if key in moves:
                    net.remove(node)
                    taken.append((moves[key], node))
        assert len(taken) == len(moves)
        for name, node in taken:
            net = next((n for n in nets.find_children("net") if n.find_children("name")[0].get_string(0) == name), None)
            if net is None:
                net = SExp.list("net", SExp.list("code", write_layer.string(str(900 + len(nets.children)))),
                                SExp.list("name", write_layer.string(name)))
                nets.append(net)
            net.append(node)
        faults.write_unchecked(tree, out)  # the netlist export, not a design file
        return Netlist.load(out)

    return export


@pytest.fixture()
def rev(tmp_path: Path) -> Path:
    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    pcb = tmp_path / "proj" / f"{NAME}.kicad_pcb"
    return _first_revision(pcb, tmp_path) / pcb.name


def _centre(pcb: Path, ref: str, number: str) -> tuple[float, float]:
    fp = next(f for f in raw_geometry.read_footprints(pcb) if f.reference == ref)
    pad = next(p for p in fp.pads if p.number == number)
    return raw_geometry.place(pad.at_mm, pad.angle_deg, pad.offset_mm)


def _net(root, name: str):
    """The (net ...) value of ``name``: its number, or the name itself where KiCad 10 saved the board without a table."""
    return next((n for n, v in raw_geometry.net_table(root).items() if v == name), write_layer.string(name))


def _gnd_pour(pcb: Path) -> None:
    """R1 and R2 moved into the board outline, and a filled GND zone on F.Cu around both."""
    root = write_layer.load(pcb)
    for ref, x in (("R1", 145.0), ("R2", 152.0)):
        at = next(n for n in root.children if n.name == "footprint" and si._reference_of(n) == ref).find("at")
        write_layer.set_number(at, 0, x)
        write_layer.set_number(at, 1, 105.0)
    corners = [(141, 101), (156, 101), (156, 109), (141, 109)]
    root.children.append(_node(
        "zone", _node("net", _net(root, "GND")), _node("net_name", write_layer.string("GND")), _node("layer", write_layer.string("F.Cu")),
        _node("uuid", write_layer.string("aaaaaaaa-0928-4000-8000-000000000001")), _node("hatch", "edge", 0.5),
        _node("connect_pads", _node("clearance", 0.2)), _node("min_thickness", 0.2),
        _node("fill", "yes", _node("thermal_gap", 0.5), _node("thermal_bridge_width", 0.5)),
        _node("polygon", _node("pts", *[_node("xy", a, b) for a, b in corners])),
    ))
    write_layer.save(root, pcb)
    si._refill_board(pcb)


def _segment(pcb: Path, ref: str, number: str, net: str, uid: str) -> None:
    root = write_layer.load(pcb)
    x, y = _centre(pcb, ref, number)
    root.children.append(_node("segment", _node("start", x, y), _node("end", x, y + 2.0), _node("width", 0.2),
                               _node("layer", write_layer.string("F.Cu")), _node("net", _net(root, net)),
                               _node("uuid", write_layer.string(uid))))
    write_layer.save(root, pcb)


def _via(pcb: Path, ref: str, number: str, net: str, uid: str) -> None:
    root = write_layer.load(pcb)
    root.children.append(_node("via", _node("at", *_centre(pcb, ref, number)), _node("size", 0.6), _node("drill", 0.3),
                               _node("layers", write_layer.string("F.Cu"), write_layer.string("B.Cu")),
                               _node("net", _net(root, net)), _node("uuid", write_layer.string(uid))))
    write_layer.save(root, pcb)


def _run(pcb: Path, tmp_path: Path, moves: dict) -> tuple[dict, dict]:
    proposal = si.propose_schematic_import(pcb, output_dir=tmp_path / "out2", netlist_exporter=_moved(moves))
    assert proposal["status"] == "proposed", proposal
    result = si.confirm_schematic_import(pcb, proposal["revision_token"], netlist_exporter=_moved(moves))
    assert result["status"] == "imported", result
    return proposal, result


def _nets(tmp_path: Path, pcb: Path) -> dict:
    return si._pad_nets(write_layer.load(tmp_path / "out2" / pcb.name))


def _copper(tmp_path: Path, pcb: Path) -> list[tuple[str, str]]:
    return [(n.name, name) for n, name in si._copper_items(write_layer.load(tmp_path / "out2" / pcb.name), {"GND", "/TEMP"})]


def test_a_pad_in_a_pour_leaves_and_the_pour_stays(rev: Path, tmp_path: Path) -> None:
    _gnd_pour(rev)
    proposal, result = _run(rev, tmp_path, {("R1", "2"): "/TEMP"})
    nets = _nets(tmp_path, rev)
    assert nets[("R1", "2")] == {"/TEMP"} and nets[("R2", "2")] == {"GND"}
    assert _copper(tmp_path, rev) == [("zone", "GND")]
    zone = "aaaaaaaa-0928-4000-8000-000000000001"
    for answer in (proposal, result):
        assert answer["zones_to_refill"] == [zone] and answer["note"].startswith("REFILL THE ZONES"), answer["note"]
        assert "confirm_zone_refill" in answer["note"]
    assert "pads_held" not in result


def test_a_pad_with_a_track_keeps_its_net_and_the_rest_is_imported(rev: Path, tmp_path: Path) -> None:
    _segment(rev, "R1", "2", "GND", "aaaaaaaa-0928-4000-8000-000000000002")
    proposal, result = _run(rev, tmp_path, {("R1", "2"): "/TEMP", ("R2", "2"): "/OTHER"})
    nets = _nets(tmp_path, rev)
    assert nets[("R1", "2")] == {"GND"} and nets[("R2", "2")] == {"/OTHER"}
    for answer in (proposal, result):
        (held,) = answer["pads_held"]
        assert (held["reference"], held["pad"], held["board_net"], held["schematic_net"]) == ("R1", "2", "GND", "/TEMP")
        (item,) = held["items"]
        assert item["uuid"] == "aaaaaaaa-0928-4000-8000-000000000002" and item["layers"] == ["F.Cu"] and item["start"]
        assert "propose_track_window_clear" in held["why"]
        assert "NOT AS THE SCHEMATIC" in answer["note"]
        assert [(r["reference"], r["pad"]) for r in answer["renetted"]] == [("R2", "2")]


def test_a_pad_with_a_via_in_it_keeps_its_net(rev: Path, tmp_path: Path) -> None:
    _via(rev, "R1", "2", "GND", "aaaaaaaa-0928-4000-8000-000000000003")
    _, result = _run(rev, tmp_path, {("R1", "2"): "/TEMP"})
    assert _nets(tmp_path, rev)[("R1", "2")] == {"GND"}
    (held,) = result["pads_held"]
    assert [(i["kind"], i["uuid"]) for i in held["items"]] == [("via", "aaaaaaaa-0928-4000-8000-000000000003")]


def test_a_net_that_goes_on_without_copper(rev: Path, tmp_path: Path) -> None:
    _, result = _run(rev, tmp_path, {("R1", "2"): "/TEMP"})
    assert _nets(tmp_path, rev)[("R1", "2")] == {"/TEMP"}
    assert "pads_held" not in result and "zones_to_refill" not in result and "attention" not in result


def test_two_pins_leave_one_net_to_two_nets(rev: Path, tmp_path: Path) -> None:
    _gnd_pour(rev)
    _segment(rev, "D2", "1", "GND", "aaaaaaaa-0928-4000-8000-000000000004")
    _run(rev, tmp_path, {("R1", "2"): "/TEMP", ("C1", "2"): "/OTHER"})
    nets = _nets(tmp_path, rev)
    assert nets[("R1", "2")] == {"/TEMP"} and nets[("C1", "2")] == {"/OTHER"} and nets[("D2", "1")] == {"GND"}
    assert sorted(_copper(tmp_path, rev)) == [("segment", "GND"), ("zone", "GND")]


def test_the_old_net_disappearing_is_refused_by_name(rev: Path, tmp_path: Path) -> None:
    _segment(rev, "R3", "2", "/LED_A", "aaaaaaaa-0928-4000-8000-000000000005")
    result = si.propose_schematic_import(rev, output_dir=tmp_path / "out2",
                                         netlist_exporter=_moved({("R3", "2"): "/X", ("D2", "2"): "/Y"}))
    assert result["status"] == "blocked", result
    assert "split: /LED_A" in result["reason"] and "no pad stays on /LED_A" in result["reason"], result
    assert "propose_track_window_clear" in result["reason"] and "confirm_track_edit" in result["reason"]


def test_pads_moving_both_ways_are_a_swap(rev: Path, tmp_path: Path) -> None:
    _segment(rev, "D2", "1", "GND", "aaaaaaaa-0928-4000-8000-000000000006")
    result = si.propose_schematic_import(rev, output_dir=tmp_path / "out2",
                                         netlist_exporter=_moved({("R1", "2"): "+3V3", ("C1", "1"): "GND"}))
    assert result["status"] == "proposed", result  # +3V3 takes a GND pin, GND takes pins of others: no way back
    result = si.propose_schematic_import(rev, output_dir=tmp_path / "out3",
                                         netlist_exporter=_moved({("R1", "2"): "+3V3", ("C2", "1"): "GND"}))
    assert result["status"] == "blocked" and "swap: pads move both ways between GND" in result["reason"], result


def test_a_split_by_a_sheet_edit_agrees_with_the_netlist(rev: Path, tmp_path: Path) -> None:
    """Point 5 on real sheets: one LED_A label renamed, the other pad of /LED_A stays."""
    _edit_sch(rev.parent, _relabel_first("LED_A", "LED_X"))
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "out2")
    assert proposal["status"] == "proposed", proposal
    result = si.confirm_schematic_import(rev, proposal["revision_token"])
    assert result["status"] == "imported", result
    out = tmp_path / "out2" / rev.name
    netlist = si._kicad_cli_netlist(out.with_suffix(".kicad_sch"), tmp_path / "check.net")
    nets = si._pad_nets(write_layer.load(out))
    for net in netlist.nets:
        if net.name in ("/LED_A", "/LED_X"):
            assert all(nets[(n.reference, str(n.pin))] == {net.name} for n in net.nodes)
    assert {"/LED_A", "/LED_X"} <= set().union(*nets.values())


# --- point 6: the confirm reads the schematic its proposal named ---------------------------------


def _elsewhere(rev: Path, tmp_path: Path) -> Path:
    """A copy of the project's sheets in another folder, with one LED_A label renamed there."""
    other = tmp_path / "other"
    copy_fixture(rev.parent, other)
    _edit_sch(other, _relabel_first("LED_A", "LED_X"))
    return other / f"{NAME}.kicad_sch"


def test_the_confirm_reads_the_schematic_the_proposal_named(rev: Path, tmp_path: Path) -> None:
    sch = _elsewhere(rev, tmp_path)
    proposal = si.propose_schematic_import(rev, sch, output_dir=tmp_path / "out2")
    assert proposal["status"] == "proposed", proposal
    result = si.confirm_schematic_import(rev, proposal["revision_token"])
    assert result["status"] == "imported", result
    assert "/LED_X" in set().union(*_nets(tmp_path, rev).values())
    assert "not the board's own" in result["note"]


@pytest.mark.parametrize("change", ["edit", "remove"])
def test_a_changed_or_missing_named_schematic_is_refused(rev: Path, tmp_path: Path, change: str) -> None:
    sch = _elsewhere(rev, tmp_path)
    proposal = si.propose_schematic_import(rev, sch, output_dir=tmp_path / "out2")
    assert proposal["status"] == "proposed", proposal
    if change == "edit":
        _edit_sch(sch.parent, _relabel_first("UPDI", "UPDI_2"))
    else:
        sch.unlink()
    result = si.confirm_schematic_import(rev, proposal["revision_token"])
    assert result["status"] == "error" and "changed" in result["reason"], result
    assert sch.name in result["reason"] and not (tmp_path / "out2").exists()


def test_replace_footprints_with_another_schematic_is_refused(rev: Path, tmp_path: Path) -> None:
    sch = _elsewhere(rev, tmp_path)
    result = si.propose_schematic_import(rev, sch, output_dir=tmp_path / "out2", replace_footprints=True)
    assert result["status"] == "error" and "leave schematic_path out" in result["reason"], result


@pytest.mark.asyncio
async def test_both_tool_texts_say_how_a_split_is_treated() -> None:
    async with Client(build_server(), mode="auto") as client:
        tools = {t.name: t.description for t in (await client.list_tools()).tools}
    assert all(si.SPLIT_SENTENCE in tools[name] for name in ("propose_schematic_import", "confirm_schematic_import"))
