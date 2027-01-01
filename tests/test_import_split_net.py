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
from tests.test_import_footprint_swap import _set_footprint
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
    assert result["status"] == "blocked" and "swap: pads move both ways between +3V3" in result["reason"], result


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


# --- review round 1 ------------------------------------------------------------------------------


def test_a_swap_through_a_net_without_copper_is_refused(rev: Path, tmp_path: Path) -> None:
    _segment(rev, "D2", "2", "/LED_A", "aaaaaaaa-0928-4000-8000-000000000007")  # only /LED_A has copper, +3V3 goes on
    result = si.propose_schematic_import(rev, output_dir=tmp_path / "out2", netlist_exporter=_moved(
        {("D2", "2"): "+3V3", ("R3", "2"): "+3V3", ("C2", "1"): "/LED_A"}))
    assert result["status"] == "blocked" and "swap:" in result["reason"], result


def _item_on(pcb: Path, kind: str, uid: str, layers: tuple[str, ...]) -> None:
    """A GND track or arc from the centre of R1 pad 2, with ``layers`` as its (layer ...) or (layers ...) token."""
    root = write_layer.load(pcb)
    x, y = _centre(pcb, "R1", "2")
    ends = [_node("start", x, y)] + ([_node("mid", x + 0.4, y + 1.0)] if kind == "arc" else []) + [_node("end", x, y + 2.0)]
    named = [write_layer.string(v) for v in layers]
    token = [_node("layer", *named)] if len(named) == 1 else [_node("layers", *named)] if named else []
    root.children.append(_node(kind, *ends, _node("width", 0.2), *token, _node("net", _net(root, "GND")),
                               _node("uuid", write_layer.string(uid))))
    faults.write_unchecked(root, pcb)


def _judge(pcb: Path, swaps: list[dict] | None = None, extra_pads: dict | None = None, number: str = "2") -> list[dict]:
    """``_held_pads`` for R1's pad leaving GND for /TEMP, on the board as it is."""
    pads = {**si._pad_nets(write_layer.load(pcb)), **(extra_pads or {})}
    pin_net = {key: sorted(nets)[0] for key, nets in pads.items()}
    pin_net[("R1", number)] = "/TEMP"
    present = {ref for ref, _ in pads}
    return si._held_pads(pcb, [{"reference": "R1", "pad": number, "board_net": "GND", "schematic_net": "/TEMP"}], pads,
                         pin_net, present, {}, swaps or [], set())


@pytest.mark.parametrize(("kind", "layers", "touches"), [
    ("segment", ("F.Cu", "F.Mask"), True), ("arc", ("F.Cu",), True), ("segment", (), None), ("segment", ("F.Mask",), None),
], ids=["mask", "arc", "no-layer", "no-copper-layer"])
def test_copper_at_the_pad_holds_it_however_its_layer_is_written(rev: Path, kind: str, layers: tuple, touches) -> None:
    _item_on(rev, kind, "aaaaaaaa-0928-4000-8000-000000000008", layers)
    (held,) = _judge(rev)
    assert [(i["uuid"], i["touches"]) for i in held["items"]] == [("aaaaaaaa-0928-4000-8000-000000000008", touches)]


def test_a_net_that_a_drawing_names_too_holds_the_pad(rev: Path) -> None:
    root = write_layer.load(rev)
    root.children.append(_node("gr_line", _node("start", 10.0, 10.0), _node("end", 11.0, 10.0), _node("width", 0.2),
                               _node("layer", write_layer.string("F.Cu")), _node("net", _net(root, "GND")),
                               _node("uuid", write_layer.string("aaaaaaaa-0928-4000-8000-000000000009"))))
    write_layer.save(root, rev)
    (held,) = _judge(rev)
    assert "also used by gr_line" in held["why"] and held["items"] == []


def test_a_pad_without_geometry_is_held(rev: Path) -> None:
    (held,) = _judge(rev, extra_pads={("R1", "9"): {"GND"}}, number="9")
    assert "geometry of the pad is not read" in held["why"]


def test_a_held_pad_number_on_several_nets_is_refused(rev: Path) -> None:
    _item_on(rev, "segment", "aaaaaaaa-0928-4000-8000-000000000008", ("F.Cu",))
    with pytest.raises(si._Blocked, match="on several"):
        _judge(rev, extra_pads={("R1", "2"): {"GND", "+3V3"}})


def test_a_held_pad_of_a_swapped_footprint_is_refused(rev: Path, monkeypatch) -> None:
    _item_on(rev, "segment", "aaaaaaaa-0928-4000-8000-000000000008", ("F.Cu",))
    monkeypatch.setattr(si, "_swapped_copy", lambda root, swaps: root)
    with pytest.raises(si._Blocked, match="while its footprint is swapped"):
        _judge(rev, swaps=[{"reference": "R1"}])


def test_the_written_net_check_refuses_a_renet_that_left_copper_on_the_pad(rev: Path, tmp_path: Path, monkeypatch) -> None:
    _segment(rev, "R1", "2", "GND", "aaaaaaaa-0928-4000-8000-000000000002")
    monkeypatch.setattr(si, "_held_pads", lambda *a: [])
    moves = {("R1", "2"): "/TEMP"}
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "out2", netlist_exporter=_moved(moves))
    result = si.confirm_schematic_import(rev, proposal["revision_token"], netlist_exporter=_moved(moves))
    assert result["status"] != "imported" and "a pad left takes another net" in result["reason"], result
    assert not (tmp_path / "out2").exists()


def test_a_pad_that_gets_the_name_of_a_renamed_net_is_refused(rev: Path, tmp_path: Path) -> None:
    _segment(rev, "D2", "2", "/LED_A", "aaaaaaaa-0928-4000-8000-000000000007")
    _segment(rev, "D2", "1", "GND", "aaaaaaaa-0928-4000-8000-000000000010")
    result = si.propose_schematic_import(rev, output_dir=tmp_path / "out2", netlist_exporter=_moved(
        {("D2", "2"): "/NEW", ("R3", "2"): "/NEW", ("R1", "2"): "/LED_A"}))
    assert result["status"] == "blocked" and "a pad of GND gets the name /LED_A" in result["reason"], result


def test_a_rename_that_takes_its_copper_asks_for_no_refill(rev: Path, tmp_path: Path) -> None:
    _gnd_pour(rev)
    moves = {("J2", "2"): "/UPDI_NEW", ("U1", "19"): "/UPDI_NEW"}
    _segment(rev, "J2", "2", "/UPDI", "aaaaaaaa-0928-4000-8000-000000000011")
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "out2", netlist_exporter=_moved(moves))
    assert proposal["status"] == "proposed" and "zones_to_refill" not in proposal, proposal


def test_a_changed_project_file_of_a_named_schematic_is_refused(rev: Path, tmp_path: Path) -> None:
    sch = _elsewhere(rev, tmp_path)
    proposal = si.propose_schematic_import(rev, sch, output_dir=tmp_path / "out2")
    faults.rewrite_bytes(sch.with_suffix(".kicad_pro"), lambda old: old + b"\n")
    result = si.confirm_schematic_import(rev, proposal["revision_token"])
    assert result["status"] == "error" and f"{NAME}.kicad_pro" in result["reason"], result


def test_every_sheet_of_the_tree_is_bound_to_the_token(tmp_path: Path, monkeypatch) -> None:
    copy_fixture(Path(__file__).parent / "fixtures" / "multi_sheet_unit", tmp_path / "multi")
    (pcb,) = (tmp_path / "multi").glob("*.kicad_pcb")
    bound: list = []
    issue = si._PENDING.issue
    monkeypatch.setattr(si._PENDING, "issue", lambda src, payload, extra_files: (
        bound.extend(extra_files), issue(src, payload, extra_files=extra_files))[1])
    proposal = si.propose_schematic_import(pcb, output_dir=tmp_path / "out")
    assert proposal["status"] == "proposed", proposal
    sheets = {p.resolve() for p in (tmp_path / "multi").rglob("*.kicad_sch")}
    assert len(sheets) > 1 and sheets <= {Path(p).resolve() for p in bound}


# --- review round 2: a track or arc with a solder mask opening, through propose and confirm -------


@pytest.mark.parametrize("kind", ["segment", "arc"])
def test_a_masked_track_holds_its_pad_and_the_rest_is_imported(rev: Path, tmp_path: Path, kind: str) -> None:
    _item_on(rev, kind, "aaaaaaaa-0928-4000-8000-000000000012", ("F.Cu", "F.Mask"))
    if kind == "arc":  # the gate's joined-copper reader takes an arc end only at a track end, so one starts at each
        root = write_layer.load(rev)
        x, y = _centre(rev, "R1", "2")
        for uid, start, end in (("14", (x, y), (x, y - 1.0)), ("15", (x, y + 2.0), (x, y + 3.0))):
            root.children.append(_node("segment", _node("start", *start), _node("end", *end), _node("width", 0.2),
                                       _node("layer", write_layer.string("F.Cu")), _node("net", _net(root, "GND")),
                                       _node("uuid", write_layer.string(f"aaaaaaaa-0928-4000-8000-0000000000{uid}"))))
        write_layer.save(root, rev)
    _, result = _run(rev, tmp_path, {("R1", "2"): "/TEMP", ("R2", "2"): "/OTHER"})
    nets = _nets(tmp_path, rev)
    assert nets[("R1", "2")] == {"GND"} and nets[("R2", "2")] == {"/OTHER"}
    (held,) = result["pads_held"]
    assert "a track with a solder mask opening, has no tool here: delete it in KiCad" in held["why"]  # window clear cannot take it
    assert ("aaaaaaaa-0928-4000-8000-000000000012", ["F.Cu", "F.Mask"], True) in [
        (i["uuid"], i["layers"], i["touches"]) for i in held["items"]]


@pytest.mark.parametrize("kind", ["segment", "arc"])
def test_a_rename_takes_a_masked_track_with_it(rev: Path, tmp_path: Path, kind: str) -> None:
    """The island check reads the track: /LED_A joins /LED_CTL, which the board has."""
    root = write_layer.load(rev)
    x, y = _centre(rev, "D2", "2")
    ends = [_node("start", x, y)] + ([_node("mid", x + 0.4, y + 1.0)] if kind == "arc" else []) + [_node("end", x, y + 2.0)]
    root.children.append(_node(kind, *ends, _node("width", 0.2),
                               _node("layers", write_layer.string("F.Cu"), write_layer.string("F.Mask")),
                               _node("net", _net(root, "/LED_A")),
                               _node("uuid", write_layer.string("aaaaaaaa-0928-4000-8000-000000000013"))))
    write_layer.save(root, rev)
    proposal, _ = _run(rev, tmp_path, {("D2", "2"): "/LED_CTL", ("R3", "2"): "/LED_CTL"})
    assert "renamed_copper_not_shown_linked" not in proposal
    moved = si._copper_items(write_layer.load(tmp_path / "out2" / rev.name), {"/LED_CTL"})
    assert [n.name for n, _ in moved] == [kind]


@pytest.mark.parametrize("kind", ["segment", "arc"])
def test_a_masked_track_at_a_swapped_pad_is_listed_for_removal(rev: Path, tmp_path: Path, kind: str) -> None:
    """R1 becomes an 0805: the track of pad 2 touches it, and remove_conflicting_copper reads it."""
    _item_on(rev, kind, "aaaaaaaa-0928-4000-8000-000000000012", ("F.Cu", "F.Mask"))
    _edit_sch(rev.parent, _set_footprint("R1", "Resistor_SMD:R_0805_2012Metric"))
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "out2", replace_footprints=True,
                                           remove_conflicting_copper=True)
    assert proposal["status"] == "proposed", proposal
    assert [c["layer"] for c in proposal["conflicting_copper"]] == ["F.Cu"]
    result = si.confirm_schematic_import(rev, proposal["revision_token"])
    assert result["status"] == "imported", result


@pytest.mark.parametrize(("tag", "values", "layer"), [
    ("layer", ("F.Cu",), "F.Cu"), ("layers", ("F.Cu", "F.Mask"), "F.Cu"), ("layers", ("F.Mask",), None),
    ("layers", ("F.Cu", "B.Cu"), None), ("layers", ("*.Cu",), None), ("layers", ("F&B.Cu",), None), (None, (), None),
])
def test_the_track_layer_is_one_copper_layer_or_unknown(tag, values, layer) -> None:
    token = [_node(tag, *[write_layer.string(v) for v in values])] if tag else []
    assert raw_geometry.track_layer(_node("segment", *token)) == layer


@pytest.mark.parametrize("layers", [("F.Cu", "F.Mask"), ("F.Mask",)], ids=["read", "unread"])
def test_a_copper_drawing_at_a_masked_track_is_seen(rev: Path, layers: tuple) -> None:
    from boardproof import copper_edge

    root = write_layer.load(rev)
    root.children.append(_node("gr_line", _node("start", 10.0, 10.0), _node("end", 12.0, 10.0),
                               _node("stroke", _node("width", 0.2), _node("type", write_layer.symbol("solid"))),
                               _node("layer", write_layer.string("F.Cu")),
                               _node("uuid", write_layer.string("aaaaaaaa-0928-4000-8000-000000000016"))))
    track = _node("segment", _node("start", 11.0, 10.0), _node("end", 11.0, 12.0), _node("width", 0.2),
                  _node("layers", *[write_layer.string(v) for v in layers]))
    why = copper_edge.DrawingContacts(root).node(track)
    assert why and why.startswith("not decided: the copper layer") == (layers == ("F.Mask",)), why


@pytest.mark.parametrize("kind", ["segment", "arc"])
def test_the_copper_reader_of_the_written_net_check_places_a_masked_track(rev: Path, kind: str) -> None:
    from boardproof import changed_copper

    _item_on(rev, kind, "aaaaaaaa-0928-4000-8000-000000000017", ("F.Cu", "F.Mask"))
    items = changed_copper._read_items(write_layer.load(rev), [])[0]
    item = items["aaaaaaaa-0928-4000-8000-000000000017"]
    assert [shape[0] for shape in item.shapes] == ["F.Cu"]


def test_the_joined_copper_reader_keeps_a_copper_drawing_with_a_mask_opening() -> None:
    from boardproof import net_groups

    drawing = _node("gr_line", _node("start", 1.0, 1.0), _node("end", 2.0, 1.0), _node("width", 0.2),
                    _node("layers", write_layer.string("F.Cu"), write_layer.string("F.Mask")),
                    _node("net", write_layer.string("GND")), _node("uuid", write_layer.string("aaaaaaaa-0928-4000-8000-000000000018")))
    item = net_groups._track(drawing, set(), ["F.Cu", "B.Cu"])
    assert item is not None and not item.shapes  # kept, its shape not read


def test_the_joined_copper_reader_reads_a_track_with_its_mask_margin() -> None:
    from boardproof import net_groups

    track = _node("segment", _node("start", 1.0, 1.0), _node("end", 2.0, 1.0), _node("width", 0.2),
                  _node("layers", write_layer.string("F.Cu"), write_layer.string("F.Mask")), _node("solder_mask_margin", 0.1),
                  _node("net", write_layer.string("GND")), _node("uuid", write_layer.string("aaaaaaaa-0928-4000-8000-000000000019")))
    assert [shape[0] for shape in net_groups._track(track, set(), ["F.Cu", "B.Cu"]).shapes] == ["F.Cu"]
