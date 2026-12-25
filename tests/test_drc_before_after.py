"""A write judged by a DRC before and after it (issues 604 and 574): a new error never hides behind one of the same type that
went away, and a list KiCad cut at its limit proves nothing. The first tests run the real kicad-cli; the others feed the shared
functions of ``drc_compare`` and every tool that uses them hand-made reports.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from boardproof import checkpoint, dangling_copper as dc, drc_compare, drc_limits, isolation, kicad_cli, measured_clearance, net_groups, schematic_import as si, track_end_snaps as ts, track_merge as tm, write_layer
from boardproof import verify_board as gate
from tests.test_isolation import SLOT, build
from tests.test_isolation import apply as cut_slot
from tests.test_orphan_footprints import _cli
from tests.test_track_end_snaps import board
from tests.test_track_jogs import seg

needs_kicad = pytest.mark.skipif(not _cli(), reason="kicad-cli not installed")


def _hole(x: float, y: float, k: int, r: float = 0.2) -> str:
    return (f'(gr_circle (center {x} {y}) (end {x + r} {y}) (stroke (width 0.05) (type solid)) (fill no) (layer "Edge.Cuts") '
            f'(uuid "22222222-0000-4000-8000-{k:012d}"))')


def _swap_board(tmp_path: Path) -> Path:
    """A vertical track 8 um right of the two ends it should meet. It is 4 um too close to the hole on its right and clear of the one on
    its left by 4 um; the snap moves it 8 um to the left, so one copper_edge_clearance error goes and another comes."""
    reach = 0.125 + 0.5 + 0.2  # half the track, the clearance, the hole
    x = 145.008
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(x, 80, x, 82), seg(145, 82, 150, 82),
                _hole(x + reach - 0.004, 81, 1), _hole(x - reach - 0.004, 81, 2))
    pro = pcb.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    data["board"]["design_settings"]["rules"]["min_copper_edge_clearance"] = 0.5
    write_layer.save_project(data, pro)
    return pcb


@needs_kicad
def test_a_snap_that_clears_one_error_and_makes_another_of_its_type_is_refused(tmp_path: Path) -> None:
    pcb = _swap_board(tmp_path)
    seen: list[dict] = []

    def drc(path: Path, refill_zones: bool) -> dict:
        seen.append(kicad_cli.run_drc(path, refill_zones=refill_zones))
        return seen[-1]

    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out", drc=drc)
    errors = [[v for v in r["violations"] if v["severity"] == "error" and v["type"] == "copper_edge_clearance"] for r in seen]
    holes = [[i["uuid"] for v in found for i in v["items"] if i["uuid"].startswith("22222222")] for found in errors]
    assert holes == [["22222222-0000-4000-8000-000000000001"], ["22222222-0000-4000-8000-000000000002"]]  # KiCad: one each, another one
    assert proposal["status"] == "refused" and proposal["revision_token"] is None, proposal
    assert "copper_edge_clearance" in proposal["reason"] and not (tmp_path / "out").exists()


@needs_kicad
def test_an_old_error_beside_the_snap_does_not_refuse_it(tmp_path: Path) -> None:
    pcb = _swap_board(tmp_path)
    proposal = ts.propose_track_end_snaps(pcb, nets=["VCC"], output_dir=tmp_path / "out", drc=None)
    assert proposal["status"] == "refused"
    quiet = board(tmp_path / "b", seg(140, 80, 145, 80), seg(145.005, 80, 147, 80), seg(160, 80, 165, 80), seg(160, 80.3, 165, 80.3, net=3))
    done = ts.confirm_track_end_snaps(quiet, ts.propose_track_end_snaps(quiet, output_dir=tmp_path / "o2")["revision_token"])
    assert done["status"] == "snapped" and done["drc_after"]["errors"].get("clearance"), done  # the old error is still there


@needs_kicad
def test_a_board_whose_list_is_at_the_limit_proves_nothing(tmp_path: Path) -> None:
    """210 vias with a drill below the board's minimum: KiCad lists 199 of them."""
    small = [f'(via (at {100 + i % 30} {120 + i // 30}) (size 0.6) (drill 0.1) (layers "F.Cu" "B.Cu") (net 1) (uuid "33333333-0000-4000-8000-{i:012d}"))'
             for i in range(210)]
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 147, 80), *small)
    report = kicad_cli.run_drc(pcb)
    assert Counter(v["type"] for v in report["violations"] if v["severity"] == "error")["drill_out_of_range"] == 199
    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out")
    assert proposal["status"] == "incomplete" and proposal["revision_token"] is None, proposal
    assert "stops listing drill_out_of_range at 199" in proposal["reason"]


# --- the shared functions ------------------------------------------------------------------------------------------


def _finding(kind: str, *names: str, severity: str = "error", x: float = 1.0, words: str = "") -> dict:
    return {"type": kind, "severity": severity, "description": words,
            "items": [{"uuid": n, "description": f"item {n}", "pos": {"x": x, "y": 2.0}} for n in names]}


def _report(violations=(), links=()) -> dict:
    return {"violations": list(violations), "unconnected_items": list(links), "ignored_checks": []}


def _many(kind: str, count: int, severity: str = "error") -> list[dict]:
    return [_finding(kind, f"n{i}", severity=severity) for i in range(count)]


def _root(*uuids: str):
    return write_layer.parse_string("(kicad_pcb " + " ".join(f'(segment (uuid "{u}"))' for u in uuids) + ")")


B = Path("no-such-folder") / "b.kicad_pcb"


def test_there_is_one_definition_of_the_limits() -> None:
    assert [drc_limits.list_limit(k) for k in ("clearance", "unconnected_items", "silk_overlap")] == [499, 499, 199]
    assert gate._truncated_codes is drc_limits.truncated_codes and measured_clearance.CLEARANCE_CAP == 499
    src = Path(drc_limits.__file__).parent
    assert [p.name for p in src.rglob("*.py") if "= 499" in p.read_text(encoding="utf-8") or "= 199" in p.read_text(encoding="utf-8")] == ["drc_limits.py"]


@pytest.mark.parametrize("first", ["gate_state", "verify_board", "drc_compare", "checkpoint"])
def test_the_modules_load_whichever_comes_first(first: str) -> None:
    done = subprocess.run([sys.executable, "-c", f"import boardproof.{first}, boardproof.drc_compare, boardproof.gate_state"], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize(("kind", "count", "cut"), [("x", 198, False), ("x", 199, True), ("x", 200, True), ("clearance", 498, False), ("clearance", 499, True)])
def test_an_error_kind_at_its_limit_refuses(kind: str, count: int, cut: bool) -> None:
    report = _report(_many(kind, count))
    if cut:
        with pytest.raises(checkpoint.Failed, match=f"stops listing {kind} at {count}") as refused:
            drc_compare.judged_run(report, B, _root())
        assert refused.value.status == "incomplete"
    else:
        assert len(drc_compare.judged_run(report, B, _root())["violations"]) == count


def test_a_cut_list_of_warnings_refuses_only_who_counts_warnings(tmp_path: Path) -> None:
    report = _report(_many("silk_overlap", 199, "warning"))
    assert drc_compare.judged_run(report, B, _root())["violations"] == []
    for how in ({"warnings": True}, {"kinds": ("silk_overlap",)}):
        with pytest.raises(checkpoint.Failed, match="silk_overlap at 199"):
            drc_compare.judged_run(report, B, _root(), **how)
    one_error = _report([*_many("silk_overlap", 198, "warning"), _finding("silk_overlap", "e")])
    with pytest.raises(checkpoint.Failed):
        drc_compare.judged_run(one_error, B, _root())


def _write_rules(path: Path, rules: str) -> None:
    write_layer.save_bytes(f"(version 1)\n{rules}\n".encode(), path, verify=lambda _temporary: None)


def test_warnings_at_the_limit_may_hide_an_error_that_a_custom_rule_gives(tmp_path: Path) -> None:
    pcb, report = tmp_path / "b.kicad_pcb", _report(_many("silk_overlap", 199, "warning"))
    rules = pcb.with_suffix(".kicad_dru")
    _write_rules(rules, "(rule a (constraint silk_clearance (min 0.2mm)) (severity warning))")
    assert drc_compare.judged_run(report, pcb, _root())["violations"] == []
    _write_rules(rules, "(rule a (constraint silk_clearance (min 0.2mm)) (severity error))")
    with pytest.raises(checkpoint.Failed):
        drc_compare.judged_run(report, pcb, _root())


@pytest.mark.parametrize(("kind", "severities", "refused"), [
    ("drill_out_of_range", {}, True),  # an error by KiCad's default
    ("drill_out_of_range", {"drill_out_of_range": "warning"}, False),
    ("silk_overlap", {}, False), ("silk_overlap", {"silk_overlap": "error"}, True),
    ("a_kind_of_kicad_11", {}, True)])
def test_a_cut_list_of_warnings_passes_only_for_a_kind_that_cannot_be_an_error(tmp_path: Path, kind: str, severities: dict, refused: bool) -> None:
    """A rule with a lower severity makes warnings of a kind the project keeps at error; they can push an error off the list."""
    pcb, report = tmp_path / "b.kicad_pcb", _report(_many(kind, 199, "warning"))
    _write_rules(pcb.with_suffix(".kicad_dru"), "(rule low (constraint hole_size (min 0.3mm)) (severity warning))")
    write_layer.save_project({"board": {"design_settings": {"rule_severities": severities}}, "meta": {"version": 3}}, pcb.with_suffix(".kicad_pro"))
    if refused:
        with pytest.raises(checkpoint.Failed, match=f"{kind} at 199"):
            drc_compare.refuse_cut_lists(report, pcb)
    else:
        drc_compare.refuse_cut_lists(report, pcb)


def test_an_unreadable_project_does_not_prove_a_kind_harmless(tmp_path: Path) -> None:
    pcb = tmp_path / "b.kicad_pcb"
    write_layer.save_project([], pcb.with_suffix(".kicad_pro"))
    with pytest.raises(checkpoint.Failed):
        drc_compare.refuse_cut_lists(_report(_many("silk_overlap", 199, "warning")), pcb)


@needs_kicad
def test_an_error_pushed_off_the_list_by_lowered_warnings_is_not_missed(tmp_path: Path) -> None:
    vias = [f'(via (at {100 + i % 30} {120 + i // 30}) (size 0.6) (drill 0.1) (layers "F.Cu" "B.Cu") (net 1) (uuid "33333333-0000-4000-8000-{i:012d}"))'
            for i in range(210)]
    vias.append('(via (at 100 140) (size 0.6) (drill 0.1) (layers "F.Cu" "B.Cu") (net 3) (uuid "33333333-0000-4000-8000-000000009999"))')
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 147, 80), *vias)
    _write_rules(pcb.with_suffix(".kicad_dru"), """(rule low (condition "A.NetName == 'VCC'") (constraint hole_size (min 0.3mm)) (severity warning))""")
    listed = Counter((v["type"], v["severity"]) for v in kicad_cli.run_drc(pcb)["violations"] if v["type"] == "drill_out_of_range")
    assert listed == {("drill_out_of_range", "warning"): 199}  # the error of the last via is not there
    proposal = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out")
    assert proposal["status"] == "incomplete" and "drill_out_of_range at 199" in proposal["reason"], proposal


def test_the_gate_counts_a_list_at_or_above_its_limit_as_cut() -> None:
    links = [_finding("unconnected_items", "a", "b")]
    assert drc_limits.truncated_codes(_report(_many("x", 198), links * 498)) == []
    for more in (0, 1):
        assert drc_limits.truncated_codes(_report(_many("x", 199 + more), links * (499 + more))) == ["x", "unconnected_items"]


def test_a_finding_without_items_is_known_by_its_words() -> None:
    """KiCad writes missing_footprint with an empty list of items."""
    c1, c2 = ({"type": "missing_footprint", "severity": "error", "description": f"Missing footprint {r}", "items": []} for r in ("C1", "C2"))
    for stored in ((), ("a",)):
        assert _new([c1], [c1], stored=stored) == [] and _new([c1], [c2], stored=stored) == [c2]


def test_the_open_links_are_refused_at_their_limit_by_who_judges_them() -> None:
    links = [_finding("unconnected_items", f"a{i}", f"b{i}") for i in range(499)]
    assert drc_compare.judged_run(_report((), links), B, _root())["unconnected_items"] == []
    for judge in (lambda r: drc_compare.judged_run(r, B, _root(), links=True), lambda r: net_groups.pairs_per_net(r, {}, "b")):
        with pytest.raises(checkpoint.Failed, match="unconnected_items at 499"):
            judge(_report((), links))


@pytest.mark.parametrize("report", [{}, {"violations": None}, {"violations": "x"}])
def test_a_missing_list_is_never_an_empty_one(report: dict) -> None:
    with pytest.raises(checkpoint.NotVerified, match="violations list of the DRC report is unreadable"):
        drc_compare.judged_run(report, B, _root())
    with pytest.raises(checkpoint.NotVerified, match="unconnected_items list of the DRC report is unreadable"):
        drc_compare.judged_run({"violations": []}, B, _root(), links=True)


@pytest.mark.parametrize("bad", ["x", {}, {"type": "x", "severity": "error"},
                                 {"type": "x", "description": "", "items": [{"uuid": "a", "description": "", "pos": {"x": 1, "y": 1}}]}])
def test_an_unreadable_finding_on_either_side_refuses(bad) -> None:
    good, broken = drc_compare.judged_run(_report(), B, _root()), drc_compare.judged_run(_report([bad]), B, _root())
    for pair in ((good, broken), (broken, good)):
        with pytest.raises(checkpoint.NotVerified, match="cannot be compared"):
            drc_compare.new_findings(*pair, "b")


def _new(before: list, after: list, stored: tuple = (), **kw) -> list[dict]:
    return drc_compare.new_findings(*(drc_compare.judged_run(_report(v), B, _root(*stored), by_uuid=bool(stored), **kw) for v in (before, after)), "b")


def test_a_new_error_of_the_type_that_went_away_is_new() -> None:
    assert [i["uuid"] for v in _new([_finding("x", "a")], [_finding("x", "b")]) for i in v["items"]] == ["b"]
    assert _new([_finding("x", "a"), _finding("x", "b")], [_finding("x", "b")]) == []
    assert len(_new([_finding("x", "a")], [_finding("x", "a"), _finding("x", "a")])) == 1  # one to one


def test_a_stored_uuid_names_an_item_wherever_it_lies_unless_it_was_moved() -> None:
    old, new = _finding("x", "a", "b", words="actual 0.10 mm"), _finding("x", "a", "b", x=9, words="actual 0.05 mm")
    assert len(_new([old], [new])) == 1
    assert _new([old], [new], stored=("a", "b")) == []
    assert _new([old], [new], stored=("a", "b"), moved={"a"}) == [new]  # as kicad-cli reported it
    longer = {**old, "items": [{**i, "description": "Track, length 2.0 mm"} for i in old["items"]]}
    assert _new([old], [longer], stored=("a", "b"), moved={"a"}) == []  # the length is no figure of the error
    assert len(_new([old], [new], stored=("a",))) == 1  # b has a uuid KiCad made up: known by its place


def test_only_a_distance_that_grew_is_an_old_error_eased() -> None:
    def words(actual: str, kind: str = "clearance", name: str = "r1") -> dict:
        return _finding(kind, "a", "b", words=f"Clearance violation ({name} clearance 0.2000 mm; actual {actual} mm)")

    def new(before: list, after: list) -> list:
        return _new(before, after, stored=("a", "b"), moved={"a"})

    assert new([words("0.1000")], [words("0.1100")]) == [] == new([words("0,1000")], [words("0,1100")])
    for worse in (words("0.0900"), words("0.1100", name="r2"), words("0.1100", kind="length_out_of_range")):
        assert new([words("0.1000", kind=worse["type"])], [worse]) == [worse]
    harder = words("0.1000") | {"description": "Clearance violation (r1 clearance 0.3000 mm; actual 0.1000 mm)"}
    both = words("0.1000") | {"description": "Clearance violation (r1 clearance 0.3000 mm; actual 0.1100 mm)"}
    for after in (harder, both, words("-0.0600"), words("unknown")):  # the board asks for more, or the overlap grew
        assert new([words("-0.0500") if after is not harder and after is not both else words("0.1000")], [after]) == [after]
    assert new([words("-0.0600")], [words("-0.0500")]) == []
    named = [words(actual, name=f"rule 'actual {n} mm'") for n, actual in (("0.1", "0.2000"), ("0.2", "0.1000"))]
    assert new(named[:1], named[1:]) == named[1:]  # KiCad prints the rule's name: two figures behind "actual" prove nothing
    elsewhere = words("0.1100") | {"items": _finding("clearance", "a", "c")["items"]}  # the error at b went away, one at c came
    assert _new([words("0.1000")], [elsewhere], stored=("a", "b", "c"), moved={"a"}) == [elsewhere]
    for how in ({"stored": ("a", "b")}, {}):  # no item moved: by uuid the figures do not count, by words another figure is another error
        assert _new([words("0.1000")], [words("0.1100")], **how) == ([] if how else [words("0.1100")])
    assert new([words("0.1000")], [words("0.1000"), words("0.1100")]) == [words("0.1100")]  # the old one is still there
    assert len(new([words("0.1000")], [words("0.1100"), words("0.1200")])) == 1


@pytest.mark.parametrize("by_uuid", [False, True])
def test_a_finding_that_names_a_shared_uuid_is_never_an_old_one(by_uuid: bool) -> None:
    """Comment on issue 604, found in issue 606: the error of one item went away, the other item has a new one."""
    old = _finding("x", "same", "one")
    runs = [drc_compare.judged_run(_report([old]), B, _root("same", "same", "one"), by_uuid=by_uuid) for _ in range(2)]
    [new] = drc_compare.new_findings(*runs, "b")
    assert new["items"] == old["items"] and "share a uuid" in new["description"]
    assert _new([_finding("x", "one")], [_finding("x", "one")], stored=("same", "same", "one")) == []


@pytest.mark.parametrize("pair", [("abcdef01-0000-4000-8000-000000000001", "ABCDEF01-0000-4000-8000-000000000001"),
                                  ("abcdef01-0000-4000-8000-000000000001", "{abcdef01000040008000000000000001}"),
                                  ("00000000-0000-0000-0000-00005e102030", "5E102030")])
def test_two_spellings_of_one_uuid_are_shared_too(pair: tuple[str, str]) -> None:
    assert drc_compare._uuids(_root(*pair, "other"))[0] == {"other"}
    assert all(drc_compare.shared_uuid(_root(*pair), u) for u in pair)


def test_a_refusal_does_not_say_that_the_change_made_a_finding_on_a_shared_uuid() -> None:
    old = _finding("clearance", "u1", "u2")
    [shared] = _new([old], [old], stored=("u1", "u1"))
    assert drc_compare.new_finding_reason([shared]) == ("1 DRC finding(s) on a uuid that two items of the board share, so it cannot be told whether they were there before: "
                                                        "fix these first")
    [new] = _new([], [_finding("clearance", "u3", "u4")])
    assert drc_compare.new_finding_reason([new]) == "1 new error-level DRC finding(s)"
    assert drc_compare.new_finding_reason([new, shared]).startswith("1 new error-level DRC finding(s) and 1 DRC finding(s) on a uuid")


def test_a_uuid_that_two_nets_share_names_no_net() -> None:
    from boardproof.dangling_copper import net_of_uuids

    root = write_layer.parse_string('(kicad_pcb (net 1 "A") (net 2 "B") (segment (net 1) (uuid "u")) (segment (net 2) (uuid "u")) '
                                    '(segment (net 1) (uuid "v")) (segment (net 1) (uuid "v")))')
    assert net_of_uuids(root, {1: "A", 2: "B"}) == {"v": "A"}


@needs_kicad
@pytest.mark.parametrize("by_uuid", [False, True])
def test_the_real_drc_reports_both_items_by_the_uuid_they_share(tmp_path: Path, by_uuid: bool) -> None:
    """Two vias with one uuid. The drill of the first is too small before, that of the second after."""
    shared = "00000000-0000-4000-8000-00000000aaaa"
    runs, seen = [], []
    for name, drills in (("a", (0.1, 0.3)), ("b", (0.3, 0.1))):
        pcb = board(tmp_path / name, *(f'(via (at {x} 110) (size 0.6) (drill {d}) (layers "F.Cu" "B.Cu") (net 1) (uuid "{shared}"))'
                                       for x, d in zip((140, 160), drills, strict=True)))
        report = kicad_cli.run_drc(pcb)
        seen += [(i["uuid"], i["pos"]["x"]) for v in report["violations"] if v["type"] == "drill_out_of_range" for i in v["items"]]
        runs.append(drc_compare.judged_run(report, pcb, write_layer.load(pcb), kinds=("drill_out_of_range",), by_uuid=by_uuid))
    assert seen == [(shared, 160), (shared, 160)]  # KiCad gives the second via's place for the first one's error
    assert len(drc_compare.new_findings(*runs, "b")) == 1


def test_a_changed_rule_set_is_not_compared(tmp_path: Path) -> None:
    a, b = tmp_path / "a" / "b.kicad_pcb", tmp_path / "c" / "b.kicad_pcb"
    for pcb in (a, b):
        pcb.parent.mkdir()
    _write_rules(b.with_suffix(".kicad_dru"), "")
    with pytest.raises(checkpoint.NotVerified, match="other design rules"):
        drc_compare.new_findings(drc_compare.judged_run(_report(), a, _root()), drc_compare.judged_run(_report(), b, _root()), "b")


# --- the tools -----------------------------------------------------------------------------------------------------


@needs_kicad
def test_a_slot_whose_error_replaces_another_of_its_type_is_refused(tmp_path: Path) -> None:
    reports = [_report([_finding("copper_edge_clearance", "a")]), _report([_finding("copper_edge_clearance", "b")])]
    failed = cut_slot(build(tmp_path), tmp_path, drc=lambda _p: reports.pop(0), slots=[SLOT])
    assert failed["status"] == "error" and failed["drc_growth"] == {"copper_edge_clearance": {"before": 1, "after": 1, "new": 1}}, failed
    assert not (tmp_path / "out").exists()


SHARED = "77777777-0000-4000-8000-000000000001"


def _two_tracks(tmp_path: Path) -> Path:
    return build(tmp_path, [write_layer.parse_string(f'(segment (start 145 {y}) (end 150 {y}) (width 0.25) (layer "F.Cu") (net 1) (uuid "{SHARED}"))') for y in (100, 101)])


@needs_kicad
@pytest.mark.parametrize(("more", "said", "grown"), [
    ([], "copper_edge_clearance 1 -> 1 (for", {"before": 1, "after": 1, "new": 0, "on_a_shared_uuid": 1}),
    ([_finding("copper_edge_clearance", "b")], "copper_edge_clearance 1 -> 2 (1 new)", {"before": 1, "after": 2, "new": 1, "on_a_shared_uuid": 1})])
def test_a_slot_is_not_blamed_for_an_error_on_a_shared_uuid(tmp_path: Path, more: list, said: str, grown: dict) -> None:
    old = [_finding("copper_edge_clearance", SHARED)]
    reports = [_report(old), _report(old + more)]
    failed = cut_slot(_two_tracks(tmp_path), tmp_path, drc=lambda _p: reports.pop(0), slots=[SLOT])
    assert failed["status"] == "error" and said in failed["reason"] and "two items of the board share" in failed["reason"], failed
    assert failed["drc_growth"] == {"copper_edge_clearance": grown}


def test_an_import_names_the_new_error_and_not_one_on_a_shared_uuid(monkeypatch: pytest.MonkeyPatch) -> None:
    root = write_layer.parse_string(f'(kicad_pcb (layers (0 "F.Cu" signal) (2 "B.Cu" signal)) (segment (uuid "{SHARED}")) (segment (uuid "{SHARED}")) (segment (uuid "n1")))')
    old, new = _finding("clearance", SHARED), _finding("zz_real", "n1")
    reports = {"src": _report([old])}
    monkeypatch.setattr(si, "_parse", lambda _path: root)
    monkeypatch.setattr(si.kicad_cli, "run_drc", lambda path, **_kw: reports[str(path)])

    def problem(*found: dict) -> tuple:
        reports["new"] = _report(found)
        return si._drc_problem(Path("src"), Path("new"), root, set(), set())[0]
    assert problem(old, new) == ("new error-level DRC violation 'zz_real'", "DRC zz_real", "absent", ["n1"])
    text, *rest = problem(old)
    assert "two items of the board share" in text and "new" not in text and rest == ["DRC clearance", "absent", [SHARED]]


def test_a_cleanup_and_a_removal_are_not_blamed_for_a_finding_on_a_shared_uuid(tmp_path: Path) -> None:
    pcb = _two_tracks(tmp_path)
    root = write_layer.load(pcb)
    expected = [write_layer.serialise(n, compact=True) for n in root.children]
    dangling = _report([_finding("track_dangling", SHARED, severity="warning")])
    state = {"pcb": pcb, "expected": expected, "ends": tm._segment_ends(root), "drc": lambda _p, **_kw: dangling, "refill": False, "before": {},
             "dangling": tm._dangling(dangling, pcb, root, {})}
    with pytest.raises(checkpoint.NotVerified, match=r"CRITICAL: 1 DRC finding\(s\) on a uuid that two items of the board share"):
        tm._verify(tmp_path, state)
    links = _report(links=[_finding("unconnected_items", SHARED, SHARED)])
    state = {"pcb": pcb, "gone": [], "expected": dc._snapshot(root, set()), "drc": lambda _p, **_kw: links, "refill": False, "before": dc._open_links(links, pcb, root)}
    with pytest.raises(checkpoint.NotVerified, match=r"CRITICAL: 1 DRC finding\(s\) on a uuid that two items of the board share"):
        dc._verify(tmp_path, state)


@needs_kicad
def test_a_slot_is_not_proven_by_a_cut_list_of_a_watched_kind_and_needs_no_other(tmp_path: Path) -> None:
    cut = _report(_many("copper_edge_clearance", 199, "warning"))
    failed = cut_slot(build(tmp_path), tmp_path, drc=lambda _p: cut, slots=[SLOT])
    assert failed["status"] == "incomplete" and "copper_edge_clearance at 199" in failed["reason"], failed
    other = _report(_many("clearance", 499), [_finding("unconnected_items", f"a{i}", f"b{i}") for i in range(499)])
    assert cut_slot(build(tmp_path, name="p2"), tmp_path, drc=lambda _p: other, slots=[SLOT])["status"] == "built"
    assert isolation._WATCHED  # the kinds the tool names in its answer


def test_a_dangling_end_that_moves_to_the_track_that_stays_is_not_new(tmp_path: Path) -> None:
    root = write_layer.parse_string('(kicad_pcb (segment (uuid "keep")) (segment (uuid "gone")) (segment (uuid "other")))')
    old = tm._dangling(_report([_finding("track_dangling", "gone", severity="warning")]), B, root, {"gone": "keep"})

    def after(*names: str) -> list[dict]:
        return drc_compare.new_findings(old, tm._dangling(_report([_finding("track_dangling", n, severity="warning") for n in names]), B, root, {}), "b")
    assert after("keep") == [] and after() == []
    assert [v["items"][0]["uuid"] for v in after("other")] == ["other"]  # one went away, another one came


def test_a_dangling_end_of_a_removed_track_whose_uuid_a_pad_shares_is_no_old_one() -> None:
    root = write_layer.parse_string('(kicad_pcb (segment (uuid "keep")) (segment (uuid "gone")) (footprint "f" (pad "1" (uuid "gone"))))')
    found = _report([_finding("track_dangling", "gone", severity="warning")])
    after = _report([_finding("track_dangling", "keep", severity="warning")])
    old = tm._dangling(found, B, root, {"gone": "keep"})
    assert len(drc_compare.new_findings(old, tm._dangling(after, B, root, {}), "b")) == 1


def test_the_panel_check_compares_each_type_and_refuses_a_cut_list(monkeypatch: pytest.MonkeyPatch) -> None:
    from boardproof.toolsets import manufacturing

    reports = {"s": _report([_finding("silk_overlap", "a")]), "p": _report([_finding("clearance", "b")])}
    monkeypatch.setattr(kicad_cli, "run_drc", lambda path: reports[path.name])
    pair = manufacturing._drc_pair(Path("s"), Path("p"))
    assert pair["status"] == "complete" and manufacturing._more_than_inherited(pair, 1) == {"clearance": 1}
    reports["p"] = _report(_many("silk_overlap", 199))
    pair = manufacturing._drc_pair(Path("s"), Path("p"))
    assert pair["status"] == "incomplete" and "silk_overlap" in pair["reason"]


def test_the_counts_of_a_placement_say_when_kicad_cut_a_list(monkeypatch: pytest.MonkeyPatch) -> None:
    from boardproof.toolsets import placement

    monkeypatch.setattr(kicad_cli, "run_drc", lambda path: _report(_many("clearance", 499)))
    assert "clearance" in placement._drc_counts(Path("b"))["at_least"]
    monkeypatch.setattr(kicad_cli, "run_drc", lambda path: _report(_many("clearance", 498)))
    assert "at_least" not in placement._drc_counts(Path("b"))


def test_only_the_shared_functions_feed_the_comparison() -> None:
    """Issue 604: no tool builds the input of ``compare_drc_results`` or reads the gate's name for the limits."""
    src = Path(drc_limits.__file__).parent
    users = {name: sorted(p.name for p in src.rglob("*.py") if name in p.read_text(encoding="utf-8")) for name in ("compare_drc_results(", "_truncated_codes")}
    assert users == {"compare_drc_results(": ["drc_compare.py", "verification.py"], "_truncated_codes": ["verify_board.py"]}
