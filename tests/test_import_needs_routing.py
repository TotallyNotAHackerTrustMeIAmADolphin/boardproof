"""GitHub issue 822: the schematic import stages new parts clear of each other by their courtyards, takes the open items
the change itself makes (listed in needs_routing) and still refuses a connection that is lost between untouched pads.

The routed case is built on the rung-1 project: R1 is made a through-hole resistor, whose second pad (GND) joins a front
track from C1 with a back track that goes to C2. Swapping R1 back to 0603 takes that joint away."""

from __future__ import annotations

import copy
import json
from collections import Counter
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import checkpoint, net_groups, write_layer
from boardproof import schematic_import as si
from tests import _kept_import
from tests._fixture_copy import copy_fixture
from tests.test_import_footprint_swap import _set_footprint
from tests.test_schematic_import import NAME, RUNG1, _edit_sch, _first_revision, _kicad_cli_available

pytestmark = pytest.mark.skipif(not _kicad_cli_available(), reason="kicad-cli not installed")

THT = "Resistor_THT:R_Axial_DIN0207_L6.3mm_D2.5mm_P10.16mm_Horizontal"
SMD = "Resistor_SMD:R_0603_1608Metric"


def _fp(root, ref: str):
    return next(n for n in root.children if n.name == "footprint" and si._reference_of(n) == ref)


def _move(root, ref: str, x: float, y: float) -> None:
    at = _fp(root, ref).find("at")
    write_layer.set_number(at, 0, x)
    write_layer.set_number(at, 1, y)


def _copper(root, points: list, layer: str, ids: list[int]) -> None:
    sexp = write_layer.SExp
    for a, b in zip(points, points[1:], strict=False):
        ids[0] += 1
        root.append(sexp.list("segment", sexp.list("start", *a), sexp.list("end", *b), sexp.list("width", 0.25),
                              sexp.list("layer", write_layer.string(layer)), sexp.list("net", write_layer.string("GND")),
                              sexp.list("uuid", write_layer.string(f"00000000-0000-0000-0000-{ids[0]:012d}"))))


def _routed(tmp_path: Path, *, bridge: bool) -> Path:
    """The imported rung-1 board with a through-hole R1 and, on GND, C1 - R1 (front) and with ``bridge`` R1 - C2 (back,
    then a via and a front track)."""
    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    first = _first_revision(tmp_path / "proj" / f"{NAME}.kicad_pcb", tmp_path)

    def build(folder: Path) -> None:
        _edit_sch(first, _set_footprint("R1", THT))
        proposal = si.propose_schematic_import(first / f"{NAME}.kicad_pcb", output_dir=folder, replace_footprints=True)
        assert si.confirm_schematic_import(first / f"{NAME}.kicad_pcb", proposal["revision_token"])["status"] == "imported"

    _kept_import.copy_of(f"822 tht {_kept_import.digest(first)}", tmp_path / "tht", build)
    pcb = tmp_path / "tht" / f"{NAME}.kicad_pcb"
    root = write_layer.load(pcb)
    for ref, x in (("C1", 300.0), ("R1", 320.0), ("C2", 350.0)):
        _move(root, ref, x, 200.0)
    ids = [0]
    _copper(root, [(300.775, 200.0), (300.775, 205.0), (330.16, 205.0), (330.16, 200.0)], "F.Cu", ids)
    if bridge:
        sexp = write_layer.SExp
        _copper(root, [(330.16, 200.0), (340.0, 200.0)], "B.Cu", ids)
        root.append(sexp.list("via", sexp.list("at", 340.0, 200.0), sexp.list("size", 0.6), sexp.list("drill", 0.3),
                              sexp.list("layers", write_layer.string("F.Cu"), write_layer.string("B.Cu")),
                              sexp.list("net", write_layer.string("GND")),
                              sexp.list("uuid", write_layer.string("00000000-0000-0000-0000-000000000099"))))
        _copper(root, [(340.0, 200.0), (340.0, 205.0), (350.775, 205.0), (350.775, 200.0)], "F.Cu", ids)
    write_layer.save(root, pcb)
    _edit_sch(tmp_path / "tht", _set_footprint("R1", SMD))
    return pcb


def _swap(pcb: Path, out: Path, **kw) -> dict:
    proposal = si.propose_schematic_import(pcb, output_dir=out, replace_footprints=True, **kw)
    assert proposal["status"] == "proposed", proposal
    return si.confirm_schematic_import(pcb, proposal["revision_token"])


def test_a_pad_that_waits_for_routing_is_named_and_the_board_is_not_called_finished(tmp_path: Path) -> None:
    result = _swap(_routed(tmp_path, bridge=False), tmp_path / "out2")
    assert result["status"] == "imported", result
    assert any(e["net"] == "GND" and "R1.2" in e["pads"] for e in result["needs_routing"]), result["needs_routing"]
    assert result["needs_routing_count"] == len(result["needs_routing"])
    assert result["note"].startswith("NOT FINISHED"), result["note"]
    assert "no new unconnected item" not in result["verified"]


def test_a_connection_lost_between_untouched_pads_is_refused_unless_the_part_is_named(tmp_path: Path) -> None:
    pcb = _routed(tmp_path, bridge=True)
    refused = _swap(pcb, tmp_path / "out2")
    assert refused["status"] == "error" and refused["code"] == "write_not_verified", refused
    for part in ("C1 pad 2", "C2 pad 2", "held R1 pad 2", "accept_broken_by=['R1']"):
        assert part in refused["reason"], refused["reason"]
    assert not (tmp_path / "out2").exists()

    taken = _swap(pcb, tmp_path / "out2", accept_broken_by=["R1"])
    assert taken["status"] == "imported", taken
    lost = [e for e in taken["needs_routing"] if "no_longer_joined" in e]
    assert [e["was_joined_through"] for e in lost] == [["R1 pad 2"]], taken["needs_routing"]
    joined = lost[0]["no_longer_joined"]
    assert any("C1 pad 2" in part for part in joined) and any("C2 pad 2" in part for part in joined), joined


def test_pads_whose_joined_copper_cannot_be_told_refuse(tmp_path: Path, monkeypatch) -> None:
    pcb = _routed(tmp_path, bridge=False)  # before the patch: building the board imports too
    monkeypatch.setattr(net_groups, "split_pads", lambda old, new, changed: ([], "not measured here"))
    refused = _swap(pcb, tmp_path / "out2", accept_broken_by=["R1"])
    assert refused["status"] == "error", refused
    assert "cannot be told: not measured here" in refused["reason"]


def test_only_a_swapped_part_can_be_named(tmp_path: Path) -> None:
    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    result = si.propose_schematic_import(tmp_path / "proj" / f"{NAME}.kicad_pcb", output_dir=tmp_path / "o",
                                         accept_broken_by=["R1"])
    assert result["status"] == "error" and "R1" in result["reason"], result


def test_parts_of_very_different_size_are_staged_clear_of_each_other(tmp_path: Path) -> None:
    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    pcb = tmp_path / "proj" / f"{NAME}.kicad_pcb"
    proposal = si.propose_schematic_import(pcb, output_dir=tmp_path / "out", spacing=1.0)
    result = si.confirm_schematic_import(pcb, proposal["revision_token"])
    assert result["status"] == "imported", result  # KiCad's DRC found no courtyards_overlap
    assert result["needs_routing"] and result["note"].startswith("NOT FINISHED")


def test_a_new_part_keeps_clear_of_the_courtyard_of_a_part_on_the_board(tmp_path: Path) -> None:
    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    first = _first_revision(tmp_path / "proj" / f"{NAME}.kicad_pcb", tmp_path)
    pcb = first / f"{NAME}.kicad_pcb"
    root = write_layer.load(pcb)
    root.remove(_fp(root, "C1"))
    ox, oy = si._outline_bbox(root)[2] + 10.0, 300.0
    # C2's courtyard comes within 0.34 mm of C1's at the first cell; its pads stay 0.6 mm away
    _move(root, "C2", ox + 3.3, oy)
    write_layer.save(root, pcb)
    proposal = si.propose_schematic_import(pcb, output_dir=tmp_path / "o", staging_origin=(ox, oy), spacing=2.0)
    assert proposal["footprints"][0]["staging_at"] != [ox, oy], proposal["footprints"]


def test_staging_keeps_boxes_apart_and_off_the_outline() -> None:
    boxes = {"J1": (-30.0, -1.0, 1.0, 50.0), "R1": (-1.0, -0.5, 1.0, 0.5), "R2": (-1.0, -0.5, 1.0, 0.5), "U1": (-8.0, -8.0, 8.0, 8.0)}
    outline = (0.0, 0.0, 100.0, 100.0)
    positions, info = si._stage(list(boxes), outline, None, 3, 2.0, boxes=boxes, obstacles=[(131.0, 0.0, 140.0, 20.0)])
    placed = [(x + boxes[r][0], y + boxes[r][1], x + boxes[r][2], y + boxes[r][3]) for r, (x, y) in positions.items()]
    for i, a in enumerate(placed):
        for b in [*placed[i + 1:], outline, (131.0, 0.0, 140.0, 20.0)]:
            assert not si._meets(a, b), (a, b)
    assert info["origin"][0] >= 130.5  # J1 reaches 30 mm to the left of its own origin


def test_a_project_that_ignores_unconnected_items_is_incomplete(tmp_path: Path) -> None:
    pcb = _routed(tmp_path, bridge=True)
    pro = pcb.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    data.setdefault("board", {}).setdefault("design_settings", {}).setdefault("rule_severities", {})["unconnected_items"] = "ignore"
    write_layer.save_project(data, pro)
    result = _swap(pcb, tmp_path / "out2")
    assert result["status"] == "incomplete" and "unconnected_items to ignore" in result["reason"], result


def _board(*footprints: tuple[str, str]):
    """A board in memory with one SMD pad on net N per (reference, pad uuid)."""
    text = "".join(
        f'(footprint "x" (at 0 0) (property "Reference" "{ref}") (pad "1" smd rect (at {i} 0) (size 1 1) (layers "F.Cu") '
        f'(net "N") {f"(uuid {chr(34)}{uid}{chr(34)})" if uid else ""}))'
        for i, (ref, uid) in enumerate(footprints))
    return parse_string(f'(kicad_pcb (version 20260206) (layers (0 "F.Cu" signal) (2 "B.Cu" signal)) {text})')


_OPEN = {"violations": [], "schematic_parity": [], "unconnected_items": [{"items": [{"uuid": "a"}, {"uuid": "b"}]}]}


def _groups(joined: dict[str, int], content: str, **kw) -> net_groups.NetGroups:
    labels = {k: f"{k.upper()} pad 1" for k in joined}
    fields = {"links": 1, "count": 2, "unclear": "", "foreign": ""} | kw
    return net_groups.NetGroups(group_of=joined, labels=labels, pads=frozenset(joined), content=Counter([content]), **fields)


@pytest.mark.parametrize(("held", "swapped", "accepted", "hint"), [
    ((), {"R1"}, {"R1"}, False),  # no changed pad in the group: nothing to accept
    (("x",), {"R1"}, set(), False),  # held a renetted pad of a part that is not swapped
    (("r1",), {"R1"}, set(), True),
])
def test_a_split_refuses_although_the_number_of_links_is_the_same(monkeypatch, held, swapped, accepted, hint) -> None:
    root = _board(("A", "a"), ("B", "b"), *((k.upper(), k) for k in held))
    states = iter([_groups({"a": 0, "b": 0, **dict.fromkeys(held, 0)}, "before"), _groups({"a": 0, "b": 1}, "after")])
    monkeypatch.setattr(net_groups, "groups_of", lambda *a, **k: {"N": next(states)})
    changed = {k.upper() for k in held if k.upper() in swapped}
    renetted = {(k.upper(), "1") for k in held if k.upper() not in swapped}
    problem = si._broken_problem(Path("s"), Path("n"), root, root, _OPEN, _OPEN, {}, changed, renetted, swapped, accepted, [])
    assert problem and "A pad 1 and B pad 1" in problem[0], problem
    assert ("accept_broken_by" in problem[0]) is hint, problem[0]


@pytest.mark.parametrize("why", ["unclear", "foreign"])
def test_groups_that_are_not_known_split_nothing_and_say_why(why: str) -> None:
    old = _groups({"a": 0, "b": 0}, "x")
    assert net_groups.split_pads(old, _groups({"a": 0, "b": 0}, "x", **{why: "not read"}), set()) == ([], "not read")


def _problem(monkeypatch, tmp_path: Path, root, report: dict, **kw):
    """``_drc_problem`` on one hand-made board and report; returns what it gave the pad comparison."""
    called: list[tuple] = []
    monkeypatch.setattr(si, "_parse", lambda path: copy.deepcopy(root))
    monkeypatch.setattr(si.kicad_cli, "run_drc", lambda path, **_kw: report)
    monkeypatch.setattr(si, "_drc_without_pads", lambda *a, **k: (report | {"unconnected_items": []}, root))
    monkeypatch.setattr(si, "_broken_problem", lambda *a: called.append(a))
    monkeypatch.setattr(si.checkpoint, "copy_project", lambda src, dest, **_kw: dest)
    monkeypatch.setattr(si.write_layer, "save", lambda *a, **k: None)
    si._drc_problem(tmp_path / "src", tmp_path / "new", root, set(), **kw)
    return called


_CLEAN = {"violations": [], "schematic_parity": [], "unconnected_items": [], "ignored_checks": []}


def test_a_renetted_pad_alone_has_the_pads_compared(monkeypatch, tmp_path: Path) -> None:
    root = _board(("U1", "a"))
    assert _problem(monkeypatch, tmp_path, root, _CLEAN, renetted={("U1", "1")})
    ignored = _CLEAN | {"ignored_checks": [{"key": "unconnected_items"}]}
    with pytest.raises(checkpoint.Failed, match="unconnected_items"):
        _problem(monkeypatch, tmp_path, root, ignored, renetted={("U1", "1")})


def test_the_pads_are_compared_with_the_source_without_the_removed_copper(monkeypatch, tmp_path: Path) -> None:
    root = _board(("U1", "a"))
    root.append(write_layer.SExp.list("segment", write_layer.SExp.list("uuid", write_layer.string("s1"))))
    (call,) = _problem(monkeypatch, tmp_path, root, _CLEAN, renetted={("U1", "1")}, gone={"s1"}, cleared={"N"})
    assert not [n for n in call[2].children if n.name == "segment"]


def test_a_swapped_pad_without_a_uuid_refuses(monkeypatch, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no uuid"):
        _problem(monkeypatch, tmp_path, _board(("U1", "")), _CLEAN, renetted=set(), swapped={"U1"})
