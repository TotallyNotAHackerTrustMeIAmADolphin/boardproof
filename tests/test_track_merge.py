"""Issue 304: propose/confirm merge of collinear track joints and removal of duplicate tracks.

Synthetic cases add segments through the write layer to a copy of the KiCad demo pic_programmer, far from its
copper (x below 20 mm), with a stubbed DRC; the demo itself runs once with the real kicad-cli DRC.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp

from boardproof import raw_geometry, track_merge as tm, write_layer

NET = "GND"
U = "bbbbbbbb-0000-4000-8000-0000000000{:02d}"
CLEAN = {"violations": [], "unconnected_items": []}


def _stub(pcb, refill_zones=False):
    return CLEAN


def _seg(n: int, a, b, width=0.25, layer="F.Cu", locked=False, net=NET) -> SExp:
    kids = [SExp.list("start", write_layer.number(a[0]), write_layer.number(a[1])),
            SExp.list("end", write_layer.number(b[0]), write_layer.number(b[1])),
            SExp.list("width", write_layer.number(width)), SExp.list("layer", write_layer.string(layer))]
    if locked:
        kids.append(SExp.list("locked", write_layer.symbol("yes")))
    kids += [SExp.list("net", write_layer.string(net)), SExp.list("uuid", write_layer.string(U.format(n)))]
    return SExp.list("segment", *kids)


def _via(n: int, at) -> SExp:
    return SExp.list("via", SExp.list("at", write_layer.number(at[0]), write_layer.number(at[1])),
                     SExp.list("size", write_layer.number(0.6)), SExp.list("drill", write_layer.number(0.3)),
                     SExp.list("layers", write_layer.string("F.Cu"), write_layer.string("B.Cu")),
                     SExp.list("net", write_layer.string(NET)), SExp.list("uuid", write_layer.string(U.format(n))))


def _arc(n: int, a, mid, b) -> SExp:
    return SExp.list("arc", SExp.list("start", write_layer.number(a[0]), write_layer.number(a[1])),
                     SExp.list("mid", write_layer.number(mid[0]), write_layer.number(mid[1])),
                     SExp.list("end", write_layer.number(b[0]), write_layer.number(b[1])),
                     SExp.list("width", write_layer.number(0.25)), SExp.list("layer", write_layer.string("F.Cu")),
                     SExp.list("net", write_layer.string(NET)), SExp.list("uuid", write_layer.string(U.format(n))))


@pytest.fixture
def demo(kicad_demo) -> Path:
    return kicad_demo("pic_programmer") / "pic_programmer.kicad_pcb"


def _board(pcb: Path, *nodes: SExp) -> Path:
    root = write_layer.load(pcb)
    root.children[:] = [c for c in root.children if c.is_atom or c.name not in ("segment", "arc", "via")]
    for node in nodes:
        root.append(node)
    write_layer.save(root, pcb)
    return pcb


def _hash(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _propose(pcb: Path, tmp_path: Path, **kw) -> dict:
    return tm.propose_track_cleanup(pcb, output_dir=tmp_path / "out", **kw)


def _segments(pcb: Path) -> dict[str, tuple]:
    out = {}
    for n in write_layer.load(pcb).children:
        if not n.is_atom and n.name == "segment":
            out[str(n.find("uuid").values[0])] = (tuple(float(v) for v in n.find("start").values[:2]),
                                                  tuple(float(v) for v in n.find("end").values[:2]))
    return out


def _merged(result: dict) -> list[tuple[str, list[str]]]:
    return [(m["kept"], m["removed"]) for m in result["merges"]]


# --- detection --------------------------------------------------------------------------------------------------

def test_a_chain_of_three_collinear_pieces_becomes_one_and_the_first_keeps_its_uuid(demo: Path, tmp_path: Path) -> None:
    pcb = _board(demo, _seg(2, (3, 1), (5, 1)), _seg(1, (1, 1), (3, 1)), _seg(3, (8, 1), (5, 1)))
    before = _hash(pcb)
    result = _propose(pcb, tmp_path)
    assert result["status"] == "proposed", result
    assert _merged(result) == [(U.format(2), [U.format(1), U.format(3)])]
    m = result["merges"][0]
    assert sorted([m["start"], m["end"]]) == [[1.0, 1.0], [8.0, 1.0]] and m["pieces"] == 3
    assert _hash(pcb) == before and not (tmp_path / "out").exists()
    done = tm.confirm_track_cleanup(pcb, result["revision_token"], drc=_stub)
    assert done["status"] == "cleaned", done
    segs = _segments(tmp_path / "out" / pcb.name)
    assert set(segs) == {U.format(2)} and sorted(segs[U.format(2)]) == [(1.0, 1.0), (8.0, 1.0)]
    assert _hash(pcb) == before


def test_a_duplicate_goes_and_the_first_in_file_order_stays(demo: Path, tmp_path: Path) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (3, 2)), _seg(2, (3, 2), (1, 1)))
    result = _propose(pcb, tmp_path)
    assert [(d["uuid"], d["kept"]) for d in result["duplicates"]] == [(U.format(2), U.format(1))] and result["merges"] == []
    done = tm.confirm_track_cleanup(pcb, result["revision_token"], drc=_stub)
    assert done["status"] == "cleaned" and set(_segments(tmp_path / "out" / pcb.name)) == {U.format(1)}


@pytest.mark.parametrize("extra, why", [
    ((_via(9, (3, 1)),), "via"),
    ((_seg(9, (3, 1), (3, 4)),), "third segment"),
    ((_seg(9, (3, 1), (3, 4), net="VCC"),), "third segment of another net"),
    ((_arc(9, (3, 1), (4, 3), (3, 5)),), "arc end"),
])
def test_a_third_item_at_the_joint_blocks_the_merge(demo: Path, tmp_path: Path, extra, why) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (3, 1)), _seg(2, (3, 1), (5, 1)), *extra)
    assert _propose(pcb, tmp_path)["merges"] == [], why


@pytest.mark.parametrize("second, why", [
    (_seg(2, (3, 1), (5, 1), width=0.3), "width"),
    (_seg(2, (3, 1), (5, 1.01)), "bend above the tolerance"),
    (_seg(2, (3, 1), (2, 1)), "fold-back"),
    (_seg(2, (3, 1), (5, 1), layer="B.Cu"), "other layer"),
    (_seg(2, (3, 1), (5, 1), locked=True), "locked"),
])
def test_a_joint_that_is_not_a_plain_straight_continuation_is_not_merged(demo: Path, tmp_path: Path, second, why) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (3, 1)), second)
    result = _propose(pcb, tmp_path)
    assert result["merges"] == [] and not any("drifts" in c["reason"] for c in result["not_checked"]), why


def test_a_group_member_at_a_joint_with_a_duplicate_is_neither_merged_nor_removed(demo: Path, tmp_path: Path) -> None:
    group = SExp.list("group", write_layer.string(""), SExp.list("uuid", write_layer.string(U.format(50))),
                      SExp.list("members", write_layer.string(U.format(2))))
    pcb = _board(demo, _seg(3, (1, 1), (3, 1)), _seg(2, (1, 1), (3, 1)), _seg(1, (3, 1), (5, 1)), group)
    result = _propose(pcb, tmp_path)
    touched = {d["uuid"] for d in result["duplicates"]} | {u for m in result["merges"] for u in [m["kept"], *m["removed"]]}
    assert U.format(2) not in touched, result
    assert any(c.get("uuid") == U.format(2) and "group member" in c["reason"] for c in result["not_checked"]), result


def test_an_exact_locked_copy_after_an_unlocked_track_keeps_both(demo: Path, tmp_path: Path) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (3, 1)), _seg(2, (1, 1), (3, 1), locked=True))
    result = _propose(pcb, tmp_path)
    assert result["duplicates"] == [] and result["merges"] == [] and result["status"] == "nothing_to_do", result


def test_two_nets_meeting_end_to_end_are_not_merged(demo: Path, tmp_path: Path) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (3, 1)), _seg(2, (3, 1), (5, 1), net="VCC"))
    result = _propose(pcb, tmp_path)
    assert result["status"] == "nothing_to_do" and result["merges"] == [], result


@pytest.mark.parametrize("y, merged", [
    (1.0, True),
    (1.000001, False),  # 1 integer nm off: KiCad joins copper by strict overlap, so 1 nm can flip a contact
    (1.0000004, True),  # KiCad rounds the token to 1000000 nm: exactly on the line
    (1.0000006, False),  # rounds to 1000001 nm
    (1.0005, False),
])
def test_only_an_exactly_collinear_joint_in_integer_nm_merges(demo: Path, tmp_path: Path, y, merged) -> None:
    """Owner decision 2026-12-04: merge only exactly collinear joints (integer nanometres, as KiCad stores them)."""
    pcb = _board(demo, _seg(1, (1, 1), (3, y)), _seg(2, (3, y), (5, 1)))
    assert len(_propose(pcb, tmp_path)["merges"]) == (1 if merged else 0)


def test_tokens_are_read_as_kicad_rounds_them_half_away_from_zero() -> None:
    assert [tm._nm(v) for v in (1.0000004, 1.0000006, -1.0000006, -1.0000004, 0.0, 12.5, 0.0000025, -0.0000025)] == [
        1000000, 1000001, -1000001, -1000000, 0, 12500000, 3, -3]


def test_the_reviewers_1_nm_board_is_not_merged(demo: Path, tmp_path: Path) -> None:
    """Review of 5ed9f51: straightening s5/s6 by 1 nm joined s7 and cut s8 off at an equal pair count."""
    pcb = _board(demo, _seg(5, (10, 1), (12, 1.000001)), _seg(6, (12, 1.000001), (14, 1)),
                 _seg(7, (12, 0.750001), (12, 0.3)), _seg(8, (12, 1.25), (12, 1.8)))
    result = _propose(pcb, tmp_path)
    assert result["merges"] == [] and result["status"] == "nothing_to_do", result


@pytest.mark.parametrize("off, removed", [(0.0, True), (0.000001, False), (0.000002, False)])
def test_a_duplicate_goes_only_when_both_ends_match_in_integer_nm(demo: Path, tmp_path: Path, off, removed) -> None:
    pcb = _board(demo, _seg(1, (1, 7), (2, 7)), _seg(2, (1, 7), (2, 7 + off)))
    assert len(_propose(pcb, tmp_path)["duplicates"]) == (1 if removed else 0)


@pytest.mark.parametrize("width, removed", [(0.25, True), (0.250001, False), (0.3, False)])
def test_a_duplicate_goes_only_with_the_same_width_in_integer_nm(demo: Path, tmp_path: Path, width, removed) -> None:
    pcb = _board(demo, _seg(1, (1, 7), (2, 7)), _seg(2, (1, 7), (2, 7), width=width))
    assert len(_propose(pcb, tmp_path)["duplicates"]) == (1 if removed else 0)


def test_the_mcp_surface_has_no_tolerance_parameter() -> None:
    import inspect

    assert not any("tol" in p for p in inspect.signature(tm.propose_track_cleanup).parameters)


def test_a_bent_joint_that_moves_copper_is_not_merged_with_real_kicad_cli(demo: Path, tmp_path: Path) -> None:
    """Review of fc9daf8: straightening s5/s6 (0.009 mm bend) cut s8 off and joined s7 at an equal pair count."""
    pcb = _board(demo, _seg(5, (10, 1), (12, 1.009)), _seg(6, (12, 1.009), (14, 1)),
                 _seg(7, (12, 0.755), (12, 0.3)), _seg(8, (12, 1.255), (12, 1.8)))
    result = _propose(pcb, tmp_path)
    assert result["merges"] == [] and result["status"] == "nothing_to_do", result


def test_a_chain_breaks_at_the_one_joint_off_the_line(demo: Path, tmp_path: Path) -> None:
    # joints at x=3 and x=7 are exactly on their neighbours' lines (slope 1 nm per 2 mm), the apex at x=5 is not:
    # links stop there, so no merged line can drift off an inner joint
    pts = [(1, 1), (3, 1.000001), (5, 1.000002), (7, 1.000001), (9, 1)]
    pcb = _board(demo, *[_seg(i + 1, pts[i], pts[i + 1]) for i in range(4)])
    got = sorted(sorted([m["start"][0], m["end"][0]]) for m in _propose(pcb, tmp_path)["merges"])
    assert got == [[1.0, 5.0], [5.0, 9.0]], got


def test_a_locked_track_and_an_arc_are_listed_not_checked(demo: Path, tmp_path: Path) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (3, 1), locked=True), _arc(2, (1, 5), (2, 6), (3, 5)))
    reasons = {c.get("uuid"): c["reason"] for c in _propose(pcb, tmp_path)["not_checked"]}
    assert reasons == {U.format(1): "it is locked", U.format(2): "an arc is not analysed"}


def test_a_pad_on_the_joint_blocks_and_an_unproven_pad_is_listed(demo: Path, tmp_path: Path, monkeypatch) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (3, 1)), _seg(2, (3, 1), (5, 1)))
    monkeypatch.setattr(raw_geometry, "pads_cover", lambda pads, layer, p: True)
    assert _propose(pcb, tmp_path)["merges"] == []
    monkeypatch.setattr(raw_geometry, "pads_cover", lambda pads, layer, p: None)
    result = _propose(pcb, tmp_path)
    assert result["merges"] == [] and any("pad" in c["reason"] for c in result["not_checked"])


def test_an_unreadable_track_blocks_and_writes_nothing(demo: Path, tmp_path: Path) -> None:
    bad = _seg(2, (3, 1), (5, 1))
    bad.children[:] = [c for c in bad.children if c.is_atom or c.name != "width"]
    pcb = _board(demo, _seg(1, (1, 1), (3, 1)), bad)
    before = _hash(pcb)
    result = _propose(pcb, tmp_path)
    assert result["status"] == "blocked" and "width" in result["reason"] and _hash(pcb) == before


def test_nothing_to_do(demo: Path, tmp_path: Path) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (3, 1)))
    assert _propose(pcb, tmp_path)["status"] == "nothing_to_do"


# --- confirm guards ---------------------------------------------------------------------------------------------

def _two(demo: Path) -> Path:
    return _board(demo, _seg(1, (1, 1), (3, 1)), _seg(2, (3, 1), (5, 1)), _seg(3, (1, 7), (2, 7)), _seg(4, (1, 7), (2, 7)))


def test_drift_after_the_proposal_is_refused(demo: Path, tmp_path: Path) -> None:
    pcb = _two(demo)
    result = _propose(pcb, tmp_path)
    root = write_layer.load(pcb)
    root.append(_seg(9, (10, 10), (11, 10)))
    write_layer.save(root, pcb)
    before = _hash(pcb)
    done = tm.confirm_track_cleanup(pcb, result["revision_token"], drc=_stub)
    assert done["status"] == "error" and "re-run propose_track_cleanup" in done["reason"]
    assert _hash(pcb) == before and not (tmp_path / "out").exists()


def test_a_plan_that_differs_on_the_copy_is_refused_and_the_token_spent(demo: Path, tmp_path: Path, monkeypatch) -> None:
    pcb = _two(demo)
    result = _propose(pcb, tmp_path)
    real = tm._plan
    monkeypatch.setattr(tm, "_plan", lambda root: {**real(root), "duplicates": []})
    done = tm.confirm_track_cleanup(pcb, result["revision_token"], drc=_stub)
    assert done["status"] == "error" and "re-run propose_track_cleanup" in done["reason"], done
    assert not (tmp_path / "out").exists()
    monkeypatch.setattr(tm, "_plan", real)
    assert tm.confirm_track_cleanup(pcb, result["revision_token"], drc=_stub)["status"] == "error"


def test_a_corrupted_write_is_caught(demo: Path, tmp_path: Path, monkeypatch) -> None:
    pcb = _two(demo)
    result = _propose(pcb, tmp_path)
    real = write_layer.save

    def drop_one(root, path, *a, **k):
        root.children[:] = [c for c in root.children if c.is_atom or c.name != "segment" or str(c.find("uuid").values[0]) != U.format(3)]
        return real(root, path, *a, **k)

    monkeypatch.setattr(write_layer, "save", drop_one)
    done = tm.confirm_track_cleanup(pcb, result["revision_token"], drc=_stub)
    assert done.get("code") == "write_not_verified", done
    assert not (tmp_path / "out").exists()


def test_a_plan_that_moves_a_track_end_is_caught(demo: Path, tmp_path: Path, monkeypatch) -> None:
    pcb = _two(demo)
    result = _propose(pcb, tmp_path)
    real = tm._apply

    def shift(root, plan):
        real(root, plan)
        node = next(c for c in root.children if not c.is_atom and c.name == "segment" and str(c.find("uuid").values[0]) == U.format(3))
        write_layer.set_number(node.find("end"), 0, 2.5)

    monkeypatch.setattr(tm, "_apply", shift)
    done = tm.confirm_track_cleanup(pcb, result["revision_token"], drc=_stub)
    assert done.get("code") == "write_not_verified" and "track end" in done["reason"], done


def test_a_new_unconnected_pair_is_caught(demo: Path, tmp_path: Path) -> None:
    pcb = _two(demo)
    result = _propose(pcb, tmp_path)
    calls = []

    def drc(path, refill_zones=False):
        calls.append(path)
        if len(calls) == 1:
            return CLEAN
        return {"violations": [], "unconnected_items": [{"items": [{"uuid": U.format(1)}, {"uuid": U.format(3)}]}]}

    done = tm.confirm_track_cleanup(pcb, result["revision_token"], drc=drc)
    assert done.get("code") == "write_not_verified" and "unconnected" in done["reason"], done


@pytest.mark.parametrize("kind", ["merge", "duplicate"])
def test_a_pair_that_only_moves_from_a_removed_piece_to_its_survivor_is_not_new(demo: Path, tmp_path: Path, kind) -> None:
    """KiCad names any item of an island in its unconnected pair; after a merge the removed piece's uuid is gone and
    the same pair names the kept piece. Same island, same partner: not a new pair (the batch gate found this)."""
    pcb = _two(demo)
    result = _propose(pcb, tmp_path)
    if kind == "merge":
        gone, kept = result["merges"][0]["removed"][0], result["merges"][0]["kept"]
    else:
        gone, kept = result["duplicates"][0]["uuid"], result["duplicates"][0]["kept"]
    others = [{"items": [{"uuid": U.format(1)}, {"uuid": U.format(3)}]}]  # the two islands of this board and the demo's own copper
    calls = []

    def drc(path, refill_zones=False):
        calls.append(path)
        return {"violations": [], "unconnected_items": [{"items": [{"uuid": gone if len(calls) == 1 else kept}, {"uuid": "pad-x"}]}, *others]}

    done = tm.confirm_track_cleanup(pcb, result["revision_token"], drc=drc)
    assert done["status"] == "cleaned", done


def test_a_pair_kicad_moves_to_another_item_of_the_island_is_cleaned_with_real_kicad_cli(demo: Path, tmp_path: Path) -> None:
    """Review of 865f81a: before the merge KiCad reports (s2, s4), after it (s3, s4): same islands, other names."""
    pcb = _board(demo, _seg(1, (1, 1), (3, 1)), _seg(2, (3, 1), (5, 1)), _seg(3, (5, 1), (5, 1.5)), _seg(4, (3, 2), (3, 3)))
    result = _propose(pcb, tmp_path)
    assert [(m["kept"], m["removed"]) for m in result["merges"]] == [(U.format(1), [U.format(2)])], result
    done = tm.confirm_track_cleanup(pcb, result["revision_token"])
    assert done["status"] == "cleaned", done


def test_a_chain_of_duplicate_and_merge_is_cleaned(demo: Path, tmp_path: Path) -> None:
    """Segments 1 and 2 merge, 3 duplicates 2; the before pair names 3, the after pair names 1."""
    pcb = _board(demo, _seg(1, (1, 1), (3, 1)), _seg(2, (3, 1), (5, 1)), _seg(3, (3, 1), (5, 1)))
    result = _propose(pcb, tmp_path)
    calls = []

    def drc(path, refill_zones=False):
        calls.append(path)
        return {"violations": [], "unconnected_items": [{"items": [{"uuid": U.format(3 if len(calls) == 1 else 1)}, {"uuid": "pad-x"}]}]}

    done = tm.confirm_track_cleanup(pcb, result["revision_token"], drc=drc)
    assert done["status"] == "cleaned", done


def _rise(first: list, second: list):
    calls = []

    def drc(path, refill_zones=False):
        calls.append(path)
        return {"violations": [], "unconnected_items": first if len(calls) == 1 else second}
    return drc


def test_a_rise_on_one_net_is_refused_even_when_another_net_falls(demo: Path, tmp_path: Path) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (3, 1)), _seg(2, (3, 1), (5, 1)), _seg(5, (1, 9), (2, 9), net="VCC"),
                 _seg(6, (1, 11), (2, 11), net="VCC"))
    result = _propose(pcb, tmp_path)
    vcc = {"items": [{"uuid": U.format(5)}, {"uuid": U.format(6)}]}
    gnd = {"items": [{"uuid": U.format(1)}, {"uuid": "pad-x"}]}
    done = tm.confirm_track_cleanup(pcb, result["revision_token"], drc=_rise([vcc, vcc], [gnd]))
    assert done.get("code") == "write_not_verified" and "GND" in done["reason"] and "0 before, 1 after" in done["reason"], done


def test_an_unconnected_pair_with_no_known_net_is_refused(demo: Path, tmp_path: Path) -> None:
    pcb = _two(demo)
    result = _propose(pcb, tmp_path)
    odd = {"items": [{"uuid": "nobody"}, {"uuid": "nobody-else"}]}
    before = _hash(pcb)
    done = tm.confirm_track_cleanup(pcb, result["revision_token"], drc=_rise([odd], [odd]))
    assert done["status"] in ("incomplete", "error") and "no single known net" in done["reason"], done
    assert _hash(pcb) == before and not (tmp_path / "out").exists()
    done = tm.confirm_track_cleanup(pcb, result["revision_token"], drc=_rise([], [odd]))  # after-side only
    assert done.get("code") == "write_not_verified" and "no single known net" in done["reason"], done


def test_a_pair_naming_two_nets_is_refused(demo: Path, tmp_path: Path) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (3, 1)), _seg(2, (3, 1), (5, 1)), _seg(5, (1, 9), (2, 9), net="VCC"))
    result = _propose(pcb, tmp_path)
    mixed = {"items": [{"uuid": U.format(1)}, {"uuid": U.format(5)}]}
    done = tm.confirm_track_cleanup(pcb, result["revision_token"], drc=_rise([], [mixed]))
    assert done.get("code") == "write_not_verified" and "no single known net" in done["reason"], done


@pytest.mark.parametrize("bad", ["garbage", None, {"a": 1}, [{"items": 5}], [7]])
@pytest.mark.parametrize("side", ["before", "after"])
def test_an_unreadable_unconnected_list_is_refused_with_a_reason(demo: Path, tmp_path: Path, bad, side) -> None:
    pcb = _two(demo)
    result = _propose(pcb, tmp_path)
    first, second = (bad, []) if side == "before" else ([], bad)
    done = tm.confirm_track_cleanup(pcb, result["revision_token"], drc=_rise(first, second))
    assert done["status"] != "cleaned" and "unreadable" in done.get("reason", ""), done
    assert not (tmp_path / "out").exists()


def test_more_dangling_tracks_are_caught(demo: Path, tmp_path: Path) -> None:
    pcb = _two(demo)
    result = _propose(pcb, tmp_path)
    calls = []

    def drc(path, refill_zones=False):
        calls.append(path)
        return CLEAN if len(calls) == 1 else {"violations": [{"type": "track_dangling", "items": [{"uuid": "x"}]}], "unconnected_items": []}

    done = tm.confirm_track_cleanup(pcb, result["revision_token"], drc=drc)
    assert done.get("code") == "write_not_verified" and "dangling" in done["reason"], done


def test_a_track_that_dangles_instead_of_another_one_is_caught(demo: Path, tmp_path: Path) -> None:
    """Issue 604: one dangling track before, one after, but not the same."""
    pcb = _two(demo)
    result = _propose(pcb, tmp_path)
    before = pcb.read_bytes()
    reports = [{"violations": [{"type": "track_dangling", "severity": "warning", "description": "d", "items": [{"uuid": u, "description": "Track", "pos": {"x": n, "y": 1}}]}],
                "unconnected_items": []} for n, u in enumerate(("x", "y"))]
    done = tm.confirm_track_cleanup(pcb, result["revision_token"], drc=lambda path, refill_zones=False: reports.pop(0))
    assert done.get("code") == "write_not_verified" and "1 track(s) dangle that did not before" in done["reason"], done
    assert pcb.read_bytes() == before and not (tmp_path / "out").exists()


# --- the demo with the real kicad-cli DRC -----------------------------------------------------------------------

def test_kicad_demo_pic_programmer_figures_and_a_merge_checked_against_the_raw_tokens(demo: Path, tmp_path: Path) -> None:
    """Figures measured with KiCad 10.0.7's demo (a baseline, not a target)."""
    before = _hash(demo)
    result = _propose(demo, tmp_path)
    s = result["summary"]
    assert (result["status"], s["segments"], s["duplicates"], s["merges"], s["segments_removed"], s["not_checked"]) == (
        "proposed", 370, 0, 7, 7, 0)
    m = next(m for m in result["merges"] if m["kept"] == "65eb646d-9c09-4d98-b9e5-50286dd5f680")
    old = _segments(demo)
    assert old[m["kept"]] == ((77.47, 117.475), (77.47, 120.65))
    assert sorted(old[m["removed"][0]]) == [(77.47, 117.20363), (77.47, 117.475)]
    done = tm.confirm_track_cleanup(demo, result["revision_token"])
    assert done["status"] == "cleaned" and done["unconnected_after"] == 0, done
    new = _segments(tmp_path / "out" / demo.name)
    assert len(new) == 363 and new[m["kept"]] == ((77.47, 120.65), (77.47, 117.20363)) and m["removed"][0] not in new
    assert _hash(demo) == before


# --- the MCP surface --------------------------------------------------------------------------------------------

def test_no_seam_reaches_the_mcp_surface() -> None:
    import ast
    import asyncio

    from mcp.client import Client

    from boardproof.server import build_server
    from tests.test_dangling_copper_surface import ROUTING, SEAMS

    tools = ("propose_track_cleanup", "confirm_track_cleanup")
    tree = ast.parse(ROUTING.read_text(encoding="utf-8"))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and isinstance(n.func.value, ast.Name) and n.func.value.id == "_track_merge"]
    assert len(calls) == 2 and all(kw.arg not in SEAMS and kw.arg is not None for c in calls for kw in c.keywords)

    async def schemas() -> dict:
        async with Client(build_server(), mode="auto") as client:
            await client.call_tool("load_toolset", {"name": "routing"})
            return {t.name: t.input_schema for t in (await client.list_tools()).tools if t.name in tools}

    found = asyncio.run(schemas())
    assert set(found) == set(tools)
    for name, schema in found.items():
        assert not SEAMS & set(schema.get("properties", {})), name
