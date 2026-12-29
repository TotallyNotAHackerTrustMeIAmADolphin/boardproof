"""An item that two groups list belongs to the later one only (issue 632), compared with KiCad's own reading."""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import SExp, parse_string

from boardproof import board_groups, group_edit, group_lock, raw_geometry, write_layer, zone_outline_edit
from tests import _kicad_oracle
from tests import test_board_groups
from tests.test_board_groups import SEG1, TXT, _fp_uuids, _group

board = test_board_groups.board  # the fixture

ZONE = "eeeeeeee-0000-4000-8000-000000000001"
OUTLINE = [(10.0, 10.0), (12.0, 10.0), (12.0, 12.5)]


def _pts(points) -> SExp:
    return SExp.list("pts", *[SExp.list("xy", write_layer.number(x), write_layer.number(y)) for x, y in points])


def _zone(uid: str = ZONE, filled: bool = True) -> SExp:
    kids = [SExp.list("net", write_layer.number(0)), SExp.list("net_name", write_layer.string("")),
            SExp.list("layer", write_layer.string("F.Cu")), SExp.list("uuid", write_layer.string(uid)), SExp.list("polygon", _pts(OUTLINE))]
    if filled:
        kids.append(SExp.list("filled_polygon", SExp.list("layer", write_layer.string("F.Cu")), _pts(OUTLINE)))
    return SExp.list("zone", *kids)


def _add(pcb: Path, *nodes: SExp) -> None:
    root = write_layer.load(pcb)
    for n in nodes:
        root.append(n)
    write_layer.save(root, pcb)


A, B = ("bbbbbbbb-0000-4000-8000-00000000000a", "bbbbbbbb-0000-4000-8000-00000000000b")


def _two_groups(pcb: Path, b_spelling=str, a_locked: bool = False) -> Path:
    """A: R1, D1, a track and a text; B (later in the file): R1, the track and the text again."""
    ids = _fp_uuids(pcb)
    root = write_layer.load(pcb)
    root.children[:] = [c for c in root.children if c.is_atom or c.name != "group"]
    root.append(_group("A", B, [ids["R1"], ids["D1"], SEG1, TXT], a_locked))  # its uuid sorts after B's: file order decides
    root.append(_group("B", A, [b_spelling(ids["R1"]), SEG1, TXT]))
    write_layer.save(root, pcb)
    return pcb


_MEMBERS = """
import wx; wx.Log.SetActiveTarget(wx.LogStderr())
import json, sys, pcbnew
board = pcbnew.LoadBoard(sys.argv[1])
print(json.dumps({g.GetName(): sorted(i.GetReference() for i in (j.Cast() for j in g.GetItems()) if i.GetClass() == "FOOTPRINT")
                  for g in board.Groups()}))
"""


def _kicad_members(pcb: Path) -> dict[str, list[str]]:
    script = pcb.parent / "members.py"
    script.write_text(_MEMBERS, encoding="utf-8")
    return _kicad_oracle._run_pcbnew_script(_kicad_oracle.kicad_python(), script, [pcb], pcb.parent)


@pytest.mark.parametrize("spelling", [str, str.upper])
def test_the_list_counts_an_item_of_two_groups_in_the_later_one(board: Path, spelling) -> None:
    first, second = board_groups.list_groups(_two_groups(board, spelling))["groups"]
    assert (first["footprints"], second["footprints"]) == (["D1"], ["R1"])
    assert first["members"] == 1 and first["other_members"] == {} and second["other_members"] == {"segment": 1, "gr_text": 1}
    assert [(h.get("reference"), h["kind"], h["group"]) for h in first["held_by_other_group"]] == [
        ("R1", "footprint", "B"), (None, "segment", "B"), (None, "gr_text", "B")]
    assert "held_by_other_group" not in second and not second["unresolved"]


def test_the_list_agrees_with_kicad(board: Path) -> None:
    pcb = _two_groups(board)
    want = _kicad_members(pcb)
    assert {g["name"]: g["footprints"] for g in board_groups.list_groups(pcb)["groups"]} == want


def test_group_lock_and_move_of_the_first_group_leave_the_other_groups_footprint(board: Path, tmp_path: Path) -> None:
    pcb = _two_groups(board)
    lock = group_lock.propose_group_lock(pcb, ["A"], True, tmp_path / "l")
    [row] = lock["groups"]
    assert row["footprints"] == ["D1"] and [h.get("reference") for h in row["held_by_other_group"]][0] == "R1"
    move = group_edit.propose_move_group(pcb, ["A"], 1.0, 1.0, tmp_path / "m")
    [row] = move["groups"]
    assert [f["reference"] for f in row["footprints"]] == ["D1"] and row["held_by_other_group"][0]["reference"] == "R1"
    done = group_edit.confirm_move_group(pcb, move["revision_token"])
    assert done["status"] == "moved", done

    def at(path, ref):
        root = write_layer.load(path)
        return next(raw_geometry.at_of(f, ref)[:2] for f in root.children
                    if not f.is_atom and f.name == "footprint" and raw_geometry.reference_of(f) == ref)

    out = Path(done["output_pcb"])
    assert at(out, "R1") == at(pcb, "R1") and at(out, "D1") != at(pcb, "D1")


def test_a_group_left_without_a_footprint_says_who_has_it(board: Path, tmp_path: Path) -> None:
    ids = _fp_uuids(board)
    root = write_layer.load(board)
    root.children[:] = [c for c in root.children if c.is_atom or c.name != "group"]
    root.append(_group("A", A, [ids["R1"]]))
    root.append(_group("B", B, [ids["R1"]]))
    write_layer.save(root, board)
    [row] = group_edit.propose_move_group(board, ["A"], 1.0, 1.0, tmp_path / "m")["refused"]
    assert row["reason"] == "the group has no footprint member" and row["held_by_other_group"][0]["group"] == "B"


def test_groups_with_one_uuid_give_their_members_to_the_later_one(board: Path) -> None:
    ids = _fp_uuids(board)
    root = write_layer.load(board)
    root.children[:] = [c for c in root.children if c.is_atom or c.name != "group"]
    root.append(_group("A", A, [ids["R1"]]))
    root.append(_group("B", A, [ids["D1"]]))
    write_layer.save(root, board)
    assert {g["name"]: g["footprints"] for g in board_groups.list_groups(board)["groups"]} == _kicad_members(board) == {"A": [], "B": ["D1", "R1"]}


def test_a_zone_listed_again_by_an_unlocked_group_is_not_held_by_the_locked_one(board: Path) -> None:
    root = write_layer.load(board)
    root.children[:] = [c for c in root.children if c.is_atom or c.name != "group"]
    root.append(_group("A", A, [SEG1, TXT], True))
    root.append(_group("B", B, [SEG1]))
    assert zone_outline_edit._in_locked_groups(root) == {board_groups.member_key(TXT)}


def _regroup(pcb: Path, *groups) -> Path:
    """Replace every group by ``groups``, each (name, uuid, members, locked); a footprint member is named by its reference."""
    ids = _fp_uuids(pcb)
    root = write_layer.load(pcb)
    root.children[:] = [c for c in root.children if c.is_atom or c.name != "group"]
    for name, uid, members, locked in groups:
        root.append(_group(name, uid, [ids.get(m, m) for m in members], locked))
    write_layer.save(root, pcb)
    return pcb


def _zone_locked(pcb: Path, uid: str) -> bool:
    return board_groups.member_key(uid) in zone_outline_edit._in_locked_groups(write_layer.load(pcb))


D = "bbbbbbbb-0000-4000-8000-00000000000d"


@pytest.mark.parametrize("inner", [[("C", B, ["D1", B, SEG1])], [("C", B, ["D1", D]), ("D", D, [B, SEG1])]])
def test_a_group_on_a_cycle_stays_with_every_group_that_lists_it(board: Path, tmp_path: Path, inner) -> None:
    pcb = _regroup(board, ("P", A, [B, "R1"], True), *[(n, u, m, False) for n, u, m in inner])
    [row] = group_edit.propose_move_group(pcb, ["P"], 1.0, 1.0, tmp_path / "m")["refused"]
    assert "nested group" in row["reason"]
    assert "nested group" in group_lock.propose_group_lock(pcb, ["P"], False, tmp_path / "l")["refused"][0]["reason"]
    assert _zone_locked(pcb, SEG1)


def test_a_group_listed_again_by_a_later_group_takes_its_lock_away(board: Path) -> None:
    c = "bbbbbbbb-0000-4000-8000-00000000000c"
    pcb = _regroup(board, ("P", A, [B], True), ("C", B, [SEG1], False), ("later", c, [B], False))
    assert not _zone_locked(pcb, SEG1)
    pcb = _regroup(board, ("P", A, [B], True), ("C", B, [SEG1], False), ("later", c, [SEG1], False))
    assert not _zone_locked(pcb, SEG1)  # an item of a nested group that a later group lists too


def test_a_locked_group_holds_what_it_lists_in_another_spelling(board: Path) -> None:
    pcb = _regroup(board, ("A", A, [SEG1], True), ("B", B, [SEG1.upper()], True))
    assert _zone_locked(pcb, SEG1)


def test_a_member_without_dashes_is_the_same_item(board: Path) -> None:
    ids = _fp_uuids(board)
    pcb = _regroup(board, ("A", A, ["R1"], False), ("B", B, [ids["R1"].replace("-", "")], False))
    got = {g["name"]: g["footprints"] for g in board_groups.list_groups(pcb)["groups"]}
    assert got == _kicad_members(pcb) == {"A": [], "B": ["R1"]}


def test_groups_with_one_unreadable_uuid_stay_apart(board: Path) -> None:
    pcb = _regroup(board, ("A", "hello", ["R1", SEG1], True), ("B", "hello", ["D1"], False))
    got = {g["name"]: g["footprints"] for g in board_groups.list_groups(pcb)["groups"]}
    assert got == _kicad_members(pcb) == {"A": ["R1"], "B": ["D1"]}
    assert _zone_locked(pcb, SEG1)


def test_one_group_listing_a_footprint_in_two_spellings_has_it_once(board: Path, tmp_path: Path) -> None:
    ids = _fp_uuids(board)
    pcb = _regroup(board, ("A", A, ["R1", ids["R1"].upper(), "D1"], False))
    [group] = board_groups.list_groups(pcb)["groups"]
    assert group["footprints"] == ["D1", "R1"] and group["members"] == 2 and _kicad_members(pcb) == {"A": ["D1", "R1"]}
    [row] = group_lock.propose_group_lock(pcb, ["A"], True, tmp_path / "l")["groups"]
    assert row["footprints"] == ["D1", "R1"]


def test_a_refused_lock_and_a_shadowed_group_say_who_has_the_member(board: Path, tmp_path: Path) -> None:
    pcb = _regroup(board, ("A", A, ["R1"], False), ("B", A, ["R1"], False))
    first, second = board_groups.list_groups(pcb)["groups"]
    assert first["held_by_other_group"][0]["group"] == "B" and second["footprints"] == ["R1"]
    pcb = _regroup(board, ("A", A, ["R1", "bbbbbbbb-0000-4000-8000-0000000000ff"], False), ("B", B, ["R1"], False))
    [row] = group_lock.propose_group_lock(pcb, ["A"], True, tmp_path / "l")["refused"]
    assert row["held_by_other_group"][0]["group"] == "B"


def _renamed(pcb: Path, uid: str) -> Path:
    """The first track gets ``uid``: the item the locked-group checks below ask about."""
    root = write_layer.load(pcb)
    track = next(c for c in root.children if not c.is_atom and c.name == "segment")
    track.find("uuid").set_value(0, uid) if uid != SEG1 else None
    write_layer.save(root, pcb)
    return pcb


@pytest.mark.parametrize("uid, first, bare", [("12", "12", "0012"), ("12", "00000012", "0012"), ("1e5", "1e5", "1e5")])  # 1e5 parses to 100000.0
def test_a_later_unquoted_member_text_takes_the_item_as_written(board: Path, uid: str, first: str, bare: str) -> None:
    pcb = _regroup(_renamed(board, uid), ("A", A, [first], False), ("B", B, ["x"], True))
    root = write_layer.load(pcb)
    b = next(g for g in root.children if not g.is_atom and g.name == "group" and raw_geometry.direct_uuid(g) == B)
    b.find("members").children[:] = parse_string(f"(members {bare})").children  # unquoted
    write_layer.save(root, pcb)
    assert _zone_locked(pcb, uid)


def test_a_group_with_several_uuids_goes_by_the_last(board: Path) -> None:
    u5, u6 = "bbbbbbbb-0000-4000-8000-000000000055", "bbbbbbbb-0000-4000-8000-000000000066"
    pcb = _regroup(board, ("A", A, [SEG1], False), ("B", u5, [SEG1], False), ("G", u6, [], True))
    root = write_layer.load(pcb)
    b = next(g for g in root.children if not g.is_atom and g.name == "group" and raw_geometry.direct_uuid(g) == u5)
    b.append(SExp.list("uuid", write_layer.string(u6)))
    write_layer.save(root, pcb)
    assert _zone_locked(pcb, SEG1)


def test_a_member_kicad_does_not_read_takes_nothing_away(board: Path) -> None:
    pcb = _regroup(_renamed(board, "hello"), ("A", A, ["hello"], True), ("B", B, ["hello"], False))
    assert _zone_locked(pcb, "hello")


U5, U6 = "bbbbbbbb-0000-4000-8000-000000000055", "bbbbbbbb-0000-4000-8000-000000000066"


def test_a_nested_group_listed_by_its_last_uuid_is_in_the_locked_group(board: Path) -> None:
    pcb = _regroup(board, ("P", A, [U6], True), ("C", U5, [SEG1], False))
    root = write_layer.load(pcb)
    c = next(g for g in root.children if not g.is_atom and g.name == "group" and raw_geometry.direct_uuid(g) == U5)
    c.append(SExp.list("uuid", write_layer.string(U6)))
    write_layer.save(root, pcb)
    assert board_groups.list_groups(pcb)["groups"][0]["nested_groups"] == [U6]
    assert _zone_locked(pcb, SEG1)


def test_a_zone_listed_by_its_second_uuid_is_in_the_locked_group(board: Path) -> None:
    pcb = _regroup(board, ("P", A, [U6], True))
    zone = _zone()
    zone.append(SExp.list("uuid", write_layer.string(U6)))
    _add(pcb, zone)
    assert board_groups.list_groups(pcb)["groups"][0]["unresolved"] == []
    [read] = zone_outline_edit._read_zones(write_layer.load(pcb))
    assert read["in_locked_group"]
