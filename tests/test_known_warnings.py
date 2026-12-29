"""verify_board names the warnings that are new since the pin first and apart (issue 642). The verdict never depends on it."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp, parse_string

from boardproof import drc_compare, footprint_flip, kicad_cli, known_warnings, raw_geometry, rule_loosening, write_layer
from boardproof import verify_board as gate
from boardproof.verify_board import pin_baseline_file, shape_for_display, verify_board
from tests._fixture_copy import copy_fixture
from tests.test_verify_board import _FakeDrc, _write_board_dir
from tests.test_verify_board import _report as _bare_report

PASS_BASE = Path(__file__).parent / "fixtures" / "verify_pass_base"
SHARED = "11111111-2222-4333-8444-555555555555"


def _report(**lists) -> dict:
    return {**_bare_report(**lists), "kicad_version": "10.0.9"}


def _warning(n: int = 0, kind: str = "silk_overlap", x: float = 1.0, uuid: str | None = None) -> dict:
    return {"type": kind, "severity": "warning", "description": "Silkscreen overlap",
            "items": [{"uuid": uuid or f"u{n}", "description": f"Reference field of R{n}", "pos": {"x": x, "y": 2.0}}]}


def _pin(tmp_path: Path, *known: dict) -> tuple[Path, str]:
    board = _write_board_dir(tmp_path)
    return board, pin_baseline_file(board, drc=_FakeDrc(_report(violations=list(known))))["baseline_path"]


def _grade(board: Path, *now: dict, **baseline) -> dict:
    return verify_board(board, parity="required", drc=_FakeDrc(_report(violations=list(now))), **baseline)


def _edit(path: str, change) -> None:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    change(data)
    Path(path).write_text(json.dumps(data), encoding="utf-8")


def _add_texts(board: Path, *texts: str) -> None:
    root = write_layer.load(board)
    for text in texts:
        root.append(parse_string(text))
    write_layer.save(root, board)


def _silk_text(uuid: str, x: float, y: float) -> str:
    return f'(gr_text "TP" (at {x} {y} 0) (layer "F.SilkS") (uuid "{uuid}") (effects (font (size 1 1) (thickness 0.15))))'


def _not_compared(result: dict, why: str) -> None:
    said = result["warnings_since_pin"]
    assert said["status"] == "not_compared" and said["new"] is None and why in said["statement"], said
    assert "compare_drc_results" in said["statement"] and "nothing is said about new ones" in said["statement"]
    assert not any("new_since_pin" in w for w in result["warnings"])


def test_a_new_silkscreen_fault_is_named_apart_from_the_known_warnings(tmp_path: Path) -> None:
    """The reported case with the real kicad-cli: the only trace of the fault is a silkscreen warning among accepted ones."""
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")
    copy_fixture(PASS_BASE, tmp_path / "b")
    board = tmp_path / "b" / "verify_pass_base.kicad_pcb"
    _add_texts(board, _silk_text("aaaaaaaa-0000-4000-8000-000000000001", 141, 84))  # on J1's reference: known and accepted
    pinned = pin_baseline_file(board)
    grade = {"parity": "not_applicable", "parity_reason": "fixture", "baseline_path": pinned["baseline_path"]}
    same = verify_board(board, **grade)
    assert same["warnings_since_pin"]["status"] == "compared" and same["warnings_since_pin"]["new"] == 0, same["warnings_since_pin"]
    known = pinned["known_warnings"]["count"]
    assert same["warnings_since_pin"]["known"] == len(same["warnings"]) == known > 3

    _add_texts(board, _silk_text("aaaaaaaa-0000-4000-8000-000000000002", 141, 87.5))  # on J1's pad
    result = verify_board(board, **grade)
    assert result["verdict"] == same["verdict"] == "PASS", result["incomplete_reasons"]
    said, short = result["warnings_since_pin"], shape_for_display(result, detail=False)
    assert said["status"] == "compared" and said["known"] == known and said["new"] == len(result["warnings"]) - known > 0
    assert all(any("TP" in i["description"] for i in w["items"]) for w in short["warnings_new"]) and len(short["warnings_new"]) == said["new"]
    assert sum(g["count"] for g in short["warnings_grouped"]) == known


def test_new_warnings_come_first_and_no_warning_is_lost(tmp_path: Path) -> None:
    board, path = _pin(tmp_path, _warning(1), _warning(2), _warning(2))
    now = [_warning(1), _warning(2), _warning(2), _warning(2), _warning(1, x=1.5), _warning(1, kind="silk_edge_clearance")]
    result = _grade(board, *now, baseline_path=path)
    assert result["verdict"] == "PASS"
    assert [w.get("new_since_pin", False) for w in result["warnings"]] == [True] * 3 + [False] * 3  # a third equal one, a moved one, another kind
    assert result["warnings_since_pin"]["statement"] == "3 of 6 warning(s) are new since the pin."
    plain = [{k: w[k] for k in ("type", "items")} for w in result["warnings"]]
    assert sorted(map(str, plain)) == sorted(str({"type": w["type"], "items": w["items"]}) for w in now)


def test_a_warning_without_items_is_known_by_its_words(tmp_path: Path) -> None:
    bare = {"type": "silk_overlap", "severity": "warning", "description": "no place", "items": []}
    board, path = _pin(tmp_path, bare)
    assert _grade(board, bare, baseline_path=path)["warnings_since_pin"]["new"] == 0
    assert _grade(board, {**bare, "description": "other"}, baseline_path=path)["warnings_since_pin"]["new"] == 1


def test_a_warning_on_a_uuid_two_items_share_counts_as_new_with_the_reason(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)
    _add_texts(board, _silk_text(SHARED, 1, 1), _silk_text(SHARED, 9, 9))
    report = _report(violations=[_warning(1, uuid=SHARED), _warning(2)])
    path = pin_baseline_file(board, drc=_FakeDrc(report))["baseline_path"]
    result = verify_board(board, parity="required", drc=_FakeDrc(report), baseline_path=path)
    first, second = result["warnings"]
    assert first["items"][0]["uuid"] == SHARED and "share a uuid" in first["new_because"] and first["description"] == "Silkscreen overlap"
    assert "new_since_pin" not in second
    said = result["warnings_since_pin"]
    assert said["status"] == "partly_compared" and "it cannot be told" in said["statement"] and "uuid" in " ".join(said["reasons"])


def test_a_uuid_shared_only_at_the_pin_is_a_doubt_of_the_comparison(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)
    clean = write_layer.load(board)
    _add_texts(board, _silk_text(SHARED, 1, 1), _silk_text(SHARED, 9, 9))
    report = _report(violations=[_warning(1, uuid=SHARED)])
    path = pin_baseline_file(board, drc=_FakeDrc(report))["baseline_path"]
    write_layer.save(clean, board)
    said = verify_board(board, parity="required", drc=_FakeDrc(report), baseline_path=path)["warnings_since_pin"]
    assert said["status"] == "partly_compared" and said["new"] == 1 and "1 warning(s) at the pin" in said["reasons"][0]


@pytest.mark.parametrize("when", ["pin", "now"])
def test_parity_on_one_side_only_is_a_doubt_of_the_comparison(tmp_path: Path, when: str) -> None:
    board = _write_board_dir(tmp_path)
    sheet = board.with_suffix(".kicad_sch")
    aside = sheet.rename(tmp_path / "aside")
    if when == "pin":
        aside.rename(sheet)
    path = pin_baseline_file(board, drc=_FakeDrc(_report()))["baseline_path"]
    (sheet if when == "pin" else aside).rename(aside if when == "pin" else sheet)
    said = _grade(board, baseline_path=path)["warnings_since_pin"]
    assert said["status"] == "partly_compared" and "schematic parity" in said["reasons"][0] and f"only {when if when == 'now' else 'at the pin'}" in said["reasons"][0]


@pytest.mark.parametrize("broken_at", [("pin",), ("now",), ("pin", "now")])
def test_a_schematic_kicad_did_not_read_is_no_proof_of_parity(tmp_path: Path, broken_at: tuple) -> None:
    """kicad-cli gives no parity finding and exit code 0 for an empty or cut schematic."""
    board = _write_board_dir(tmp_path)
    sheet = board.with_suffix(".kicad_sch")
    good, empty = sheet.rename(tmp_path / "good"), tmp_path / "empty"
    empty.touch()

    def stand(when: str) -> None:
        shutil.copy2(empty if when in broken_at else good, sheet)

    stand("pin")
    path = pin_baseline_file(board, drc=_FakeDrc(_report()))["baseline_path"]
    stand("now")
    said = _grade(board, baseline_path=path)["warnings_since_pin"]
    assert said["status"] == "partly_compared"
    [reason] = said["reasons"]
    assert "schematic parity" in reason and " and ".join({"pin": "at the pin", "now": "now"}[w] for w in broken_at) in reason


@pytest.mark.parametrize("check", ["_annotation_problems_in", "_netlist_count_problems"])
@pytest.mark.parametrize("fails", [False, True])
def test_each_check_of_the_sheets_at_the_pin_decides_alone(tmp_path: Path, monkeypatch, check: str, fails: bool) -> None:
    def finds(*_a) -> list[str]:
        if fails:
            raise RuntimeError("not checked")
        return ["a sheet KiCad reads only in part"]

    with monkeypatch.context() as at_the_pin:
        at_the_pin.setattr(gate, check, finds)
        board, path = _pin(tmp_path, _warning(1))
    result = _grade(board, _warning(1), baseline_path=path)
    [reason] = result["warnings_since_pin"]["reasons"]
    assert result["verdict"] == "PASS" and result["warnings_since_pin"]["status"] == "partly_compared"
    assert "schematic parity" in reason and "at the pin" in reason and "now" not in reason


def test_a_report_without_a_parity_list_is_no_proof_of_parity(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)
    report = {k: v for k, v in _report().items() if k != "schematic_parity"}
    path = pin_baseline_file(board, drc=_FakeDrc(report))["baseline_path"]
    assert "schematic parity" in _grade(board, baseline_path=path)["warnings_since_pin"]["statement"]


def test_a_board_without_a_schematic_on_both_sides_is_compared(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)
    board.with_suffix(".kicad_sch").unlink()
    path = pin_baseline_file(board, drc=_FakeDrc(_report()))["baseline_path"]
    result = verify_board(board, parity="not_applicable", parity_reason="none", drc=_FakeDrc(_report()), baseline_path=path)
    assert result["warnings_since_pin"]["status"] == "compared"


def test_an_unknown_kicad_version_is_a_doubt_of_the_comparison(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)
    path = pin_baseline_file(board, drc=_FakeDrc(_bare_report()))["baseline_path"]
    result = verify_board(board, parity="required", drc=_FakeDrc(_bare_report()), baseline_path=path)
    assert "KiCad version" in result["warnings_since_pin"]["reasons"][0]


def test_another_kicad_version_is_a_doubt_of_the_comparison(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)
    path = pin_baseline_file(board, drc=_FakeDrc({**_report(), "kicad_version": "10.0.8"}))["baseline_path"]
    result = verify_board(board, parity="required", drc=_FakeDrc({**_report(), "kicad_version": "10.0.9"}), baseline_path=path)
    assert result["verdict"] == "PASS" and result["warnings_since_pin"]["status"] == "partly_compared"
    assert "10.0.8" in result["warnings_since_pin"]["statement"]


def test_a_cut_list_of_copper_errors_is_no_doubt(tmp_path: Path) -> None:
    board, path = _pin(tmp_path, _warning(1))
    errors = [{**_warning(n, kind="track_dangling"), "severity": "error"} for n in range(199)]
    assert "shorting_items" in gate.muted_checks.COPPER_CHECKS and "track_dangling" not in gate.muted_checks.COPPER_CHECKS
    copper = [{**e, "type": "shorting_items"} for e in errors]
    assert _grade(board, _warning(1), *copper, baseline_path=path)["warnings_since_pin"]["status"] == "compared"
    assert _grade(board, _warning(1), *errors, baseline_path=path)["warnings_since_pin"]["status"] == "partly_compared"


def test_rules_not_proven_to_be_the_pinned_ones_are_a_doubt(tmp_path: Path, monkeypatch) -> None:
    board, path = _pin(tmp_path, _warning(1))
    monkeypatch.setattr(gate, "_rules_text", lambda *_a: (["a text variable changed"], False))
    said = _grade(board, _warning(1), baseline_path=path)["warnings_since_pin"]
    assert said["status"] == "partly_compared" and "not proven to be the pinned ones" in said["statement"], said


def test_rules_too_deep_to_compare_are_a_doubt(tmp_path: Path, monkeypatch) -> None:
    board, path = _pin(tmp_path, _warning(1))

    read = gate._current_rules  # the gate reads the rules after its runs: only its own comparison of them is too deep

    def then_deep(*a) -> dict:
        def deep(*_a) -> bool:
            raise RecursionError

        rules = read(*a)
        monkeypatch.setattr(rule_loosening, "same", deep)
        return rules

    monkeypatch.setattr(gate, "_current_rules", then_deep)
    monkeypatch.setattr(gate, "_rules_text", lambda *_a: ([], False))
    said = _grade(board, _warning(1), baseline_path=path)["warnings_since_pin"]
    assert said["status"] == "partly_compared" and "not proven to be the pinned ones" in said["statement"], said


@pytest.mark.parametrize("when", ["pin", "now"])
def test_a_list_kicad_cut_makes_the_comparison_partial(tmp_path: Path, when: str) -> None:
    many = [_warning(n) for n in range(199)]
    board, path = _pin(tmp_path, *(many if when == "pin" else many[:5]))
    said = _grade(board, *(many if when == "now" else many[:5]), baseline_path=path)["warnings_since_pin"]
    assert said["status"] == "partly_compared" and "KiCad cut its list of silk_overlap" in said["statement"]
    assert ("at the pin" if when == "pin" else "now") in said["reasons"][0] and len(said["reasons"]) == 1


def test_changed_rules_are_named_as_a_doubt_of_the_comparison(tmp_path: Path) -> None:
    board, path = _pin(tmp_path, _warning(1))
    report = {**_report(violations=[_warning(1), _warning(2)]), "ignored_checks": [{"key": "silk_edge_clearance"}]}
    result = verify_board(board, parity="required", drc=_FakeDrc(report), baseline_path=path)
    said = result["warnings_since_pin"]
    assert said["status"] == "partly_compared" and (said["new"], said["known"]) == (1, 1) and "other design rules" in said["statement"]


def test_an_old_baseline_file_grades_as_before_and_says_that_nothing_was_compared(tmp_path: Path) -> None:
    board, path = _pin(tmp_path, _warning(1))
    _edit(path, lambda data: data.pop("known_warnings"))
    result = _grade(board, _warning(1), _warning(2), baseline_path=path)
    assert result["verdict"] == "PASS"
    _not_compared(result, "pinned before they were stored")
    short = shape_for_display(result, detail=False)
    assert "warnings_new" not in short and short["warnings_total"] == 2


def test_an_edited_list_is_not_compared_and_does_not_touch_the_verdict(tmp_path: Path) -> None:
    board, path = _pin(tmp_path, _warning(1))
    _edit(path, lambda data: data["known_warnings"]["entries"].append(data["known_warnings"]["entries"][0]))
    result = _grade(board, _warning(1), baseline_path=path)
    assert result["verdict"] == "PASS"
    _not_compared(result, "edited")


def test_without_a_file_nothing_is_compared(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)
    pinned = pin_baseline_file(board, drc=_FakeDrc(_report(violations=[_warning(1)])))
    assert pinned["known_warnings"]["count"] == 1 and "entries" not in pinned["known_warnings"]
    inline = _grade(board, _warning(1), baseline=pinned)
    assert inline["verdict"] == "PASS"
    _not_compared(inline, "pass baseline_path")
    _not_compared(_grade(board, _warning(1)), "no baseline was passed")
    _not_compared(_grade(board, _warning(1), baseline_path=str(tmp_path / "none.json")), "baseline file unusable")


def test_a_board_that_could_not_be_graded_says_so(tmp_path: Path) -> None:
    board, path = _pin(tmp_path, _warning(1))

    def drc(*_a, **_k) -> dict:
        raise kicad_cli.KicadCliError("crashed")

    _not_compared(verify_board(board, parity="required", drc=drc, baseline_path=path), "not graded")


def test_the_pin_sees_what_the_gate_sees_and_still_pins_when_that_run_fails(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)
    calls = []

    def drc(_board: Path, **flags: bool) -> dict:
        calls.append(flags)
        if flags["refill_zones"]:
            raise kicad_cli.KicadCliError("the refill crashed")
        return _report()

    path = pin_baseline_file(board, drc=drc)["baseline_path"]
    assert calls[0] == {"refill_zones": True, "schematic_parity": True}
    result = _grade(board, _warning(1), baseline_path=path)
    assert result["verdict"] == "PASS"
    _not_compared(result, "the refill crashed")


def test_the_rules_are_pinned_when_the_warnings_cannot_be_stored(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(known_warnings, "pinned", lambda *_a, **_k: 1 / 0)
    board, path = _pin(tmp_path, _warning(1))
    result = _grade(board, _warning(1), baseline_path=path)
    assert result["verdict"] == "PASS"
    _not_compared(result, "ZeroDivisionError")


def test_a_failing_comparison_leaves_the_verdict_and_the_list(tmp_path: Path, monkeypatch) -> None:
    board, path = _pin(tmp_path, _warning(1))
    monkeypatch.setattr(drc_compare, "compare_drc_results", lambda *_a: 1 / 0)
    result = _grade(board, _warning(1), _warning(2), baseline_path=path)
    assert result["verdict"] == "PASS" and len(result["warnings"]) == 2
    _not_compared(result, "ZeroDivisionError")


def test_the_short_answer_lists_new_ones_first_and_groups_many() -> None:
    known, new = [_warning(n) for n in range(50)], [{**_warning(n, x=7.0), "new_since_pin": True} for n in range(21)]
    result = {"verdict": "PASS", "incomplete_reasons": [], "notes": [], "warnings_since_pin": {"new": 20}, "warnings": [*new[:20], *known], "runs": 3}
    short = shape_for_display(result, detail=False)
    keys = list(short)
    assert keys[:3] == ["verdict", "incomplete_reasons", "notes"]
    assert keys.index("warnings_since_pin") < keys.index("warnings_new") < keys.index("warnings_grouped")
    assert short["warnings_new"] == new[:20] and [g["count"] for g in short["warnings_grouped"]] == [50] and short["warnings_total"] == 70
    many = shape_for_display({**result, "warnings": [*new, *known[:3]]}, detail=False)
    assert "warnings_new" not in many and [g["count"] for g in many["warnings_new_grouped"]] == [21]
    assert many["warnings_cut"] is True and "detail=true" in many["warnings_note"]
    kinds = [{**_warning(n, kind=f"t{n}"), "new_since_pin": True} for n in range(25)]
    note = shape_for_display({**result, "warnings": [*kinds, *known[:3]]}, detail=False)["warnings_note"]
    assert "5 more group(s) of new warnings left out" in note and "known" not in note
    assert gate.shape_for_display(result, detail=True)["warnings"] == result["warnings"]


# --------------------------------------------------------------------------- a renamed net (issue 693)

RUN = {"parity": "proven", "kicad_version": "10.0.9"}
VIA, VIA_2, PAD, PAD_2 = (f"aaaaaaaa-0000-4000-8000-0000000000{n}" for n in (10, 11, 20, 21))
OLD, NEW = "/Lamp/A{slash}B", "/Light/A{slash}B"  # KiCad prints A/B


def _net_board(*more: str) -> SExp:
    """Two vias and one pad on OLD, one pad on GND, one track on the net EMPTY, which has no pad."""
    vias = [f'(via (at {n} 5) (net "{OLD}") (uuid "{u}"))' for n, u in enumerate((VIA, VIA_2))]
    pads = " ".join(f'(pad "{n}" smd rect (net "{net}") (uuid "{u}"))' for n, (net, u) in enumerate(((OLD, PAD), ("GND", PAD_2)), 1))
    track = '(segment (net "EMPTY") (uuid "aaaaaaaa-0000-4000-8000-000000000040"))'
    return parse_string(f"(kicad_pcb {' '.join(vias)} (footprint \"X\" {pads}) {track} {' '.join(more)})")


def _rename(root: SExp, new: str = NEW, *, only: tuple[str, ...] = (), but: str = "", old: str = OLD) -> None:
    for node in root.iter_all():
        net = None if node.is_atom else raw_geometry.child(node, "net")
        if net is not None and net.values == [old]:
            uuid = raw_geometry.child(node, "uuid").values[0]
            if uuid != but and (not only or uuid in only):
                write_layer.set_string(net, 0, new)


def _via(net: str, uuid: str = VIA, *, x: float = 0.0, more: tuple = (), **changed) -> dict:
    return {"type": "via_dangling", "severity": "warning", "description": "Via is not connected or connected on only one layer",
            "items": [{"uuid": uuid, "description": f"Via [{net.replace('{slash}', '/')}] on F.Cu - B.Cu", "pos": {"x": x, "y": 5.0}}, *more], **changed}


def _state(root: SExp, warnings: list[dict]) -> dict:
    return known_warnings.pinned(warnings, _cut(warnings), lambda: root, RUN)


def _cut(warnings: list[dict]) -> list[str]:
    return gate._cut_warnings(gate._truncated_codes(_report(violations=warnings)))


def _compared(state: dict, root: SExp, now: list[dict], run: dict | None = None) -> dict:
    new, said = known_warnings.compare({known_warnings.KEY: state}, now, _cut(now), lambda: root, changed=[], unproven=False, run=run or RUN)
    assert len(new) == said["new"] and said["new"] + said["known"] == len(now)
    return said


def _since(root: SExp, before: list[dict], now: list[dict], change=_rename) -> dict:
    state = _state(root, before)
    change(root)
    return _compared(state, root, now)


def test_a_warning_whose_net_was_only_renamed_is_known_and_counted_apart() -> None:
    said = _since(_net_board(), [_via(OLD), _via(OLD, VIA_2, x=1.0), _warning(1)], [_via(NEW), _via(NEW, VIA_2, x=1.0), _warning(1)])
    assert (said["status"], said["new"], said["known"], said["matched_by_renamed_net"]) == ("compared", 0, 3, 2)
    assert said["statement"].startswith("0 of 3 warning(s) are new since the pin.") and "2 of the known ones" in said["statement"]


def test_the_words_of_the_real_kicad_cli_are_matched_across_a_renamed_net(tmp_path: Path) -> None:
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")
    copy_fixture(PASS_BASE, tmp_path / "b")
    board = tmp_path / "b" / "verify_pass_base.kicad_pcb"
    _add_texts(board, f'(via (at 120 80) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net "LED_ANODE") (uuid "{VIA}"))')
    path = pin_baseline_file(board)["baseline_path"]
    root = write_layer.load(board)
    _rename(root, old="LED_ANODE")
    write_layer.save(root, board)
    result = verify_board(board, parity="not_applicable", parity_reason="fixture", baseline_path=path)
    [via] = [w for w in result["warnings"] if w["type"] == "via_dangling"]
    assert "[/Light/A/B]" in via["items"][0]["description"] and "new_since_pin" not in via
    said = result["warnings_since_pin"]
    assert (said["status"], said["new"], said["matched_by_renamed_net"]) == ("compared", 0, 1), said


def test_without_a_renamed_net_the_answer_says_that_none_was_matched_that_way() -> None:
    said = _since(_net_board(), [_via(OLD)], [_via(OLD)], lambda _b: None)
    assert (said["new"], said["matched_by_renamed_net"], said["statement"]) == (0, 0, "0 of 1 warning(s) are new since the pin.")


OTHER = {"uuid": VIA_2, "description": "Via [/Light/A/B] on F.Cu - B.Cu", "pos": {"x": 1.0, "y": 5.0}}


@pytest.mark.parametrize("now", [
    [_via(NEW, type="silk_overlap")],
    [_via(NEW, description="Via is somewhere else")],
    [_via(NEW, x=0.01)],
    [_via(NEW, VIA_2)],
    [_via(NEW, "bbbbbbbb-0000-4000-8000-000000000010")],
    [_via(NEW, more=(OTHER,))],
    [_via(NEW, more=(_via(NEW)["items"][0],))],
    [_via("/Light/C")],
    [{**_via(NEW), "items": [{**_via(NEW)["items"][0], "description": "Track [/Light/A/B] on F.Cu"}]}],
], ids=["type", "words", "place", "other item", "uuid not in the file", "one more item", "the item twice", "net not the file's", "item words"])
def test_any_other_difference_beside_the_net_name_stays_new(now: list[dict]) -> None:
    said = _since(_net_board(), [_via(OLD)], now)
    assert (said["new"], said["matched_by_renamed_net"]) == (1, 0)


def test_words_that_hold_the_net_twice_are_not_matched() -> None:
    """A part or a pad may be called like the net: which of the two is the net is not told."""
    then, now = ({**_via(net), "items": [{**_via(net)["items"][0], "description": f"Via [{shown}] of [{shown}]"}]}
                 for net, shown in ((OLD, "/Lamp/A/B"), (NEW, "/Light/A/B")))
    assert _since(_net_board(), [then], [now])["new"] == 1


def test_a_via_that_moved_to_another_net_is_new() -> None:
    said = _since(_net_board(), [_via(OLD)], [_via("GND")], lambda b: _rename(b, "GND", only=(VIA,)))
    assert (said["new"], said["matched_by_renamed_net"]) == (1, 0)


BOTH = {**_via(OLD), "type": "hole_to_hole", "items": [_via(OLD)["items"][0], _via(OLD, VIA_2, x=1.0)["items"][0]]}


def test_a_net_that_was_split_is_no_renamed_net() -> None:
    """All of the net but one via got the new name: the two vias of one net are on two nets now."""
    now = {**BOTH, "items": [_via(NEW)["items"][0], BOTH["items"][1]]}
    said = _since(_net_board(), [BOTH, _via(OLD)], [now, _via(NEW)], lambda root: _rename(root, but=VIA_2))
    assert (said["new"], said["matched_by_renamed_net"]) == (2, 0)


def test_a_net_that_was_joined_to_one_of_the_pin_is_no_renamed_net() -> None:
    """The net without pads was there at the pin: the pads of the joined net are those of the old one."""
    root = _net_board()
    _rename(root, "EMPTY", only=(VIA_2,))
    before = {**BOTH, "items": [BOTH["items"][0], _via("EMPTY", VIA_2, x=1.0)["items"][0]]}
    now = {**BOTH, "items": [_via("EMPTY")["items"][0], before["items"][1]]}
    said = _since(root, [before, _via(OLD)], [now, _via("EMPTY")], lambda root: _rename(root, "EMPTY"))
    assert (said["new"], said["matched_by_renamed_net"]) == (2, 0)


def test_a_net_joined_to_one_no_pinned_warning_names_is_no_renamed_net() -> None:
    """The pin holds every net name of the board, not only those its warnings name."""
    said = _since(_net_board(), [_via(OLD)], [_via("EMPTY")], lambda root: _rename(root, "EMPTY"))
    assert (said["new"], said["matched_by_renamed_net"]) == (1, 0)


def test_a_net_that_got_other_pads_with_its_new_name_is_no_renamed_net() -> None:
    def joined(board: Path) -> None:
        _rename(board)
        _rename(board, old="GND")

    assert _since(_net_board(), [_via(OLD)], [_via(NEW)], joined)["new"] == 1


def test_a_net_without_a_pad_is_not_proven_to_be_renamed() -> None:
    board = _net_board()
    _rename(board, "GND", only=(PAD,))
    assert _since(board, [_via(OLD)], [_via(NEW)])["new"] == 1


def test_a_pad_whose_uuid_another_item_has_too_proves_no_renamed_net() -> None:
    assert _since(_net_board(_silk_text(PAD, 1, 1)), [_via(OLD)], [_via(NEW)])["new"] == 1


def test_two_warnings_that_fit_one_entry_stay_new() -> None:
    assert _since(_net_board(), [_via(OLD)], [_via(NEW), _via(NEW)])["new"] == 2
    assert _since(_net_board(), [_via(OLD), _via(OLD)], [_via(NEW)])["new"] == 1


def test_an_entry_a_warning_matched_by_its_words_is_not_matched_again() -> None:
    said = _since(_net_board(), [_via(OLD)], [_via(OLD, "bbbbbbbb-0000-4000-8000-000000000010"), _via(NEW)])
    assert (said["new"], said["known"], said["matched_by_renamed_net"]) == (1, 1, 0)


def test_an_error_is_never_matched_across_a_net_name(tmp_path: Path) -> None:
    board, path = _pin(tmp_path, _via(OLD))
    result = _grade(board, _via(NEW, severity="error"), baseline_path=path)
    assert result["verdict"] == "FAIL" and len(result["violations"]) == 1 and result["warnings_since_pin"]["matched_by_renamed_net"] == 0
    error = {"severity": "error"}
    said = _since(_net_board(), [_via(OLD, **error)], [_via(NEW, **error)])  # even if one reached the comparison
    assert (said["new"], said["matched_by_renamed_net"]) == (1, 0)


@pytest.mark.parametrize("when", ["pin", "now"])
def test_a_kind_whose_list_kicad_cut_is_not_matched_across_a_net_name(when: str) -> None:
    many = [{**_warning(n, kind="via_dangling"), "description": f"other {n}"} for n in range(198)]
    said = _since(_net_board(), [_via(OLD), *(many if when == "pin" else [])], [_via(NEW), *(many if when == "now" else [])])
    assert said["status"] == "partly_compared" and said["matched_by_renamed_net"] == 0


def test_a_matched_name_removes_no_doubt_of_the_comparison() -> None:
    root = _net_board()
    state = _state(root, [_via(OLD)])
    _rename(root)
    said = _compared(state, root, [_via(NEW)], {**RUN, "kicad_version": "10.0.8"})
    assert (said["status"], said["new"], said["matched_by_renamed_net"]) == ("partly_compared", 0, 1) and "10.0.8" in said["statement"]
    assert "1 of the known ones" in said["statement"]


@pytest.mark.parametrize("when", ["pin", "now"])
def test_nets_that_cannot_be_read_match_nothing_and_keep_the_comparison(monkeypatch, when: str) -> None:
    real, calls = known_warnings._names, []

    def names(root):
        calls.append(1)
        return known_warnings._NO_NAMES if len(calls) == (1 if when == "pin" else 2) else real(root)

    monkeypatch.setattr(known_warnings, "_names", names)
    said = _since(_net_board(), [_via(OLD), _warning(1)], [_via(NEW), _warning(1)])
    assert (said["status"], said["new"], said["known"]) == ("compared", 1, 1)
    monkeypatch.undo()
    root = parse_string('(kicad_pcb (via (net 7) (uuid "a")))')  # a net number nothing declares
    assert known_warnings._names(root) == known_warnings._NO_NAMES


def test_a_baseline_pinned_before_the_uuids_were_stored_matches_by_words_only() -> None:
    root = _net_board()
    state = _state(root, [_via(OLD), _warning(1)])
    del state["nets"]
    for item in (i for e in state["entries"] for i in e["items"]):
        item.pop("uuid", None)
        item.pop("net", None)
    state["digest"] = known_warnings._digest(state)
    _rename(root)
    said = _compared(state, root, [_via(NEW), _warning(1)])
    assert (said["status"], said["new"], said["known"], said["matched_by_renamed_net"]) == ("compared", 1, 1, 0)


# --------------------------------------------------------------------------- a moved footprint (issue 791)

OWN_LINE, OWN_TEXT, FOREIGN = (f"aaaaaaaa-0000-4000-8000-00000000000{n}" for n in (1, 2, 3))


def _footprint(root: SExp, reference: str) -> SExp:
    return next(f for f in root.children if not f.is_atom and f.name == "footprint" and raw_geometry.reference_of(f) == reference)


def _silk_line(uuid: str, start: tuple, end: tuple) -> SExp:
    return parse_string(f'(fp_line (start {start[0]} {start[1]}) (end {end[0]} {end[1]}) (stroke (width 0.12) (type solid)) (layer "F.SilkS") (uuid "{uuid}"))')


def _set_at(footprint: SExp, x: float, y: float, angle: float) -> None:
    at = raw_geometry.child(footprint, "at")
    write_layer.set_number(at, 0, x)
    write_layer.set_number(at, 1, y)
    if len(at.values) < 3:
        at.append(write_layer.number(angle))
    else:
        write_layer.set_number(at, 2, angle)


@pytest.mark.parametrize("how", ["move", "rotate", "flip"])
def test_the_warnings_of_a_moved_footprint_are_known_and_counted_apart_with_the_real_kicad_cli(tmp_path: Path, how: str) -> None:
    """The reported case: J1's own silkscreen on its own pads, and R1's line on a pad of J1."""
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")
    copy_fixture(PASS_BASE, tmp_path / "b")
    board = tmp_path / "b" / "verify_pass_base.kicad_pcb"
    root = write_layer.load(board)
    _footprint(root, "J1").append(_silk_line(OWN_LINE, (-1, 0), (1, 0)))
    _footprint(root, "J1").append(parse_string(
        f'(fp_text user "X" (at 0.5 0.3 0) (layer "F.SilkS") (uuid "{OWN_TEXT}") (effects (font (size 1 1) (thickness 0.15))))'))
    _footprint(root, "R1").append(_silk_line(FOREIGN, (-7.5, 3.27), (-5.5, 3.27)))  # R1 is at (148.5, 85.5): onto J1's pad 2
    write_layer.save(root, board)
    path = pin_baseline_file(board)["baseline_path"]

    root = write_layer.load(board)
    j1 = _footprint(root, "J1")
    if how == "flip":
        footprint_flip.flip(j1, footprint_flip.Layers.of(root), angle=90)
    else:
        _set_at(j1, *((141.1, 87.5, 0) if how == "move" else (141, 87.5, 5)))
    write_layer.save(root, board)
    result = verify_board(board, parity="not_applicable", parity_reason="fixture", baseline_path=path)

    def on(w: dict) -> set[str]:
        return {i["uuid"] for i in w["items"]}

    own = [w for w in result["warnings"] if w["type"].startswith("silk") and on(w) & {OWN_LINE, OWN_TEXT} and FOREIGN not in on(w)]
    assert len(own) >= 2 and not any("new_since_pin" in w for w in own), result["warnings"]
    said = result["warnings_since_pin"]
    assert said["matched_by_moved_item"] >= len(own) and "moved with their footprint" in said["statement"], said
    foreign = [w for w in result["warnings"] if FOREIGN in on(w)]
    assert len(foreign) == (0 if how == "flip" else 1), foreign  # flipped, J1's pad 2 is no longer under R1's line
    assert all(w["new_since_pin"] is True and w["new_because"] == "same objects, moved" for w in foreign), foreign


FP, FP_2 = "bbbbbbbb-0000-4000-8000-000000000001", "bbbbbbbb-0000-4000-8000-000000000002"
A, B, C = (f"cccccccc-0000-4000-8000-00000000000{n}" for n in (1, 2, 3))
CLOSE = "Silkscreen clearance (silk; actual {} mm)"


def _two_footprints(x: float = 10.0, angle: float = 0.0, side: str = "F.Cu", other_x: float = 20.0) -> SExp:
    """A and B are in the footprint at (x, 10), C is in the other one."""
    return parse_string(
        f'(kicad_pcb (footprint "X" (layer "{side}") (uuid "{FP}") (at {x} 10 {angle}) {_silk_line(A, (1, 0), (2, 0)).to_string()} {_silk_line(B, (0, 2), (1, 2)).to_string()})'
        f' (footprint "Y" (layer "F.Cu") (uuid "{FP_2}") (at {other_x} 10) {_silk_line(C, (1, 0), (2, 0)).to_string()}))')


def _silk(*items: tuple, description: str = "Silkscreen clearance", **changed) -> dict:
    """``items``: (uuid, x, y) or (uuid, x, y, words)."""
    return {"type": "silk_overlap", "severity": "warning", "description": description,
            "items": [{"uuid": u, "description": words[0] if words else f"Segment {u[-1]} on F.Silkscreen", "pos": {"x": x, "y": y}}
                      for u, x, y, *words in items], **changed}


OWN = [(A, 11.0, 10.0), (B, 10.0, 12.0)]
MOVED = [(A, 13.0, 10.0), (B, 12.0, 12.0)]  # the footprint at x 12
TURNED = [(A, 10.0, 9.0), (B, 12.0, 10.0)]  # turned by 90 at x 10
FLIPPED = [(A, 11.0, 10.0, "Segment 1 on B.Silkscreen"), (B, 10.0, 8.0, "Segment 2 on B.Silkscreen")]


def _moved_case(before: list[dict], now: list[dict], **board) -> tuple[dict, dict]:
    state = _state(_two_footprints(), before)
    return known_warnings.compare({known_warnings.KEY: state}, now, _cut(now), lambda: _two_footprints(**board), changed=[],
                                  unproven=False, run=RUN)


@pytest.mark.parametrize(("now", "board"), [
    (MOVED, {"x": 12.0}), (TURNED, {"angle": 90.0}), (FLIPPED, {"side": "B.Cu"}),
], ids=["moved", "turned", "flipped"])
def test_items_that_shifted_with_their_footprint_are_known(now: list, board: dict) -> None:
    new, said = _moved_case([_silk(*OWN)], [_silk(*now)], **board)
    assert new == {} and (said["matched_by_moved_item"], said["status"]) == (1, "compared"), said


@pytest.mark.parametrize(("now", "board"), [
    (MOVED, {}),  # the footprint did not move
    ([MOVED[0], (B, 10.0, 12.0)], {"x": 12.0}),  # one item did not shift with it
    (MOVED, {"x": 12.5}),  # shifted by another amount
    ([FLIPPED[0], (B, 10.0, 12.0, "Segment 2 on B.Silkscreen")], {"side": "B.Cu"}),  # not mirrored
    ([MOVED[0], (B, 12.0, 12.0, "Pad 2 on F.Cu")], {"x": 12.0}),  # other item words
    ([FLIPPED[0], (B, 10.0, 8.0, "Segment 2 on F.Silkscreen")], {"side": "B.Cu"}),  # the side of the words did not change
], ids=["footprint stayed", "one item stayed", "other amount", "not mirrored", "words", "side words"])
def test_items_that_did_not_shift_with_their_footprint_stay_new(now: list, board: dict) -> None:
    new, said = _moved_case([_silk(*OWN)], [_silk(*now)], **board)
    assert list(new) == [0] and said["matched_by_moved_item"] == 0


@pytest.mark.parametrize(("after", "words"), [
    ("0.10", "same objects as a pinned warning, moved; distance 0.12 before, 0.10 now"),
    ("0.12", "same objects as a pinned warning, moved; distance 0.12 before, 0.12 now"),
])
def test_two_footprints_that_moved_against_each_other_stay_new_with_the_words(after: str, words: str) -> None:
    new, said = _moved_case([_silk(OWN[0], (C, 21.0, 10.0), description=CLOSE.format("0.12"))],
                            [_silk(MOVED[0], (C, 21.0, 10.0), description=CLOSE.format(after))], x=12.0)
    assert new == {0: words} and (said["status"], said["new"], said["matched_by_moved_item"]) == ("compared", 1, 0), said
    assert "1 of the new ones name the same objects" in said["statement"]


def test_two_footprints_without_a_distance_say_only_that_they_moved() -> None:
    new, _said = _moved_case([_silk(OWN[0], (C, 21.0, 10.0))], [_silk(MOVED[0], (C, 21.0, 10.0))], x=12.0)
    assert new == {0: "same objects, moved"}


def test_a_smaller_distance_in_one_moved_footprint_stays_new() -> None:
    new, said = _moved_case([_silk(*OWN, description=CLOSE.format("0.12"))], [_silk(*MOVED, description=CLOSE.format("0.10"))], x=12.0)
    assert new == {0: "same objects as a pinned warning, moved; distance 0.12 before, 0.10 now"} and said["matched_by_moved_item"] == 0


def test_a_really_new_warning_beside_moved_ones_is_still_new() -> None:
    fresh = _silk(MOVED[0], MOVED[1], type="silk_over_copper")
    new, said = _moved_case([_silk(*OWN)], [_silk(*MOVED), fresh], x=12.0)
    assert new == {1: None} and (said["known"], said["matched_by_moved_item"]) == (1, 1)


@pytest.mark.parametrize(("before", "now"), [
    ([_silk(*OWN)], [_silk(*MOVED), _silk(*MOVED)]),
    ([_silk(*OWN), _silk(*OWN)], [_silk(*MOVED)]),
    ([_silk(*OWN, type="silk_over_copper")], [_silk(*MOVED)]),
    ([_silk(*OWN)], [_silk(*MOVED, description="other words")]),
    ([_silk(*OWN, severity="error")], [_silk(*MOVED, severity="error")]),
], ids=["two now", "two at the pin", "type", "own words", "error"])
def test_a_moved_warning_that_is_not_the_one_of_the_pin_stays_new(before: list, now: list) -> None:
    new, said = _moved_case(before, now, x=12.0)
    assert len(new) == len(now) and said["matched_by_moved_item"] == 0


@pytest.mark.parametrize("when", ["pin", "now"])
def test_a_kind_whose_list_kicad_cut_is_not_matched_by_a_move(when: str) -> None:
    many = [{**_warning(n), "description": f"other {n}"} for n in range(198)]
    new, said = _moved_case([_silk(*OWN), *(many if when == "pin" else [])], [_silk(*MOVED), *(many if when == "now" else [])], x=12.0)
    assert 0 in new and said["matched_by_moved_item"] == 0


def test_a_pin_without_footprint_places_gives_the_old_answer_and_says_to_pin_again() -> None:
    state = _state(_two_footprints(), [_silk(*OWN)])
    del state["footprints"]
    state["digest"] = known_warnings._digest(state)
    said = _compared(state, _two_footprints(x=12.0), [_silk(*MOVED)])
    assert (said["status"], said["new"], said["matched_by_moved_item"]) == ("compared", 1, 0)
    assert "has to be pinned again" in said["statement"]
    assert "pinned again" not in _compared(state, _two_footprints(), [_silk(*OWN)])["statement"]


def test_the_match_by_a_move_leaves_the_verdict_and_every_warning(tmp_path: Path, monkeypatch) -> None:
    board = _write_board_dir(tmp_path)
    root = write_layer.load(board)
    for child in _two_footprints().children:
        root.append(child)
    write_layer.save(root, board)
    path = pin_baseline_file(board, drc=_FakeDrc(_report(violations=[_silk(*OWN)])))["baseline_path"]
    root = write_layer.load(board)
    _set_at(next(f for f in root.children if not f.is_atom and f.name == "footprint" and FP in f.to_string()), 12, 10, 0)
    write_layer.save(root, board)
    with_match = _grade(board, _silk(*MOVED), baseline_path=path)
    monkeypatch.setattr(known_warnings, "_moved", lambda *_a: (set(), {}))
    without = _grade(board, _silk(*MOVED), baseline_path=path)
    assert with_match["warnings_since_pin"]["new"] == 0 and without["warnings_since_pin"]["new"] == 1
    for key in ("verdict", "incomplete_reasons", "violations", "unconnected"):
        assert with_match.get(key) == without.get(key), key
    assert len(with_match["warnings"]) == len(without["warnings"]) == 1


@pytest.mark.parametrize("pairs", [1, 30, 3000])
def test_the_short_answer_keeps_the_count_and_the_words_also_with_many_warnings(tmp_path: Path, pairs: int) -> None:
    """Issue 791 under the size limit of issue 792: ``pairs`` warnings between the two footprints that moved against each other."""
    words = "same objects, moved"
    new = [{**_silk((A, 1.0, 1.0), (C, 2.0, float(n))), "new_since_pin": True, "new_because": words} for n in range(pairs)]
    moved = {"status": "compared", "new": pairs, "known": 1, "matched_by_moved_item": 1, "reasons": [],
             "statement": f"{pairs} of them.{known_warnings._said_still_new(pairs)}"}
    result = {"verdict": "PASS", "incomplete_reasons": [], "notes": [], "runs": 3, "warnings_since_pin": moved, "warnings": [*new, _warning(1)]}
    answer = gate.tool_answer(result, {}, detail=False, project=tmp_path)
    assert answer["warnings_since_pin"]["matched_by_moved_item"] == 1
    assert f"{pairs} of the new ones name the same objects as a pinned warning, moved" in answer["warnings_since_pin"]["statement"]
    if pairs == 1:
        assert answer["warnings_new"][0]["new_because"] == words
    else:
        [group] = answer["warnings_new_grouped"]
        assert group["new_because"] == [{"words": words, "count": pairs}]


def test_a_group_counts_the_words_and_says_how_many_it_left_out() -> None:
    new = [{**_warning(n), "new_since_pin": True, "new_because": f"words {n}"} for n in range(21)]
    short = shape_for_display({"verdict": "PASS", "incomplete_reasons": [], "warnings": new, "runs": 3}, detail=False)
    [group] = short["warnings_new_grouped"]
    assert len(group["new_because"]) == gate.MAX_WORDS_PER_GROUP and group["new_because_left_out"] == 16 and short["warnings_cut"] is True


@pytest.mark.parametrize("changed", [
    {"type": "assertion_failure"}, {"type": "lib_footprint_mismatch"}, {"type": "silk_edge_clearance"},
], ids=["assertion", "library", "edge"])
def test_only_a_silkscreen_pair_is_known_after_a_move(changed: dict) -> None:
    """Review 1: a warning of another kind may have a party it does not name (a rule area), so a move can make it new."""
    for count in (1, 2):
        new, said = _moved_case([_silk(*OWN[:count], **changed)], [_silk(*MOVED[:count], **changed)], x=12.0)
        assert new == {0: "same objects, moved"} and said["matched_by_moved_item"] == 0


def test_a_silkscreen_warning_with_one_item_is_not_known_after_a_move() -> None:
    new, _said = _moved_case([_silk(OWN[0])], [_silk(MOVED[0])], x=12.0)
    assert new == {0: "same objects, moved"}


def test_two_footprints_shifted_alike_are_not_one_footprint() -> None:
    new, said = _moved_case([_silk(OWN[0], (C, 21.0, 10.0))], [_silk(MOVED[0], (C, 23.0, 10.0))], x=12.0, other_x=22.0)
    assert new == {0: "same objects, moved"} and said["matched_by_moved_item"] == 0


def test_a_distance_that_changed_with_nothing_moved_does_not_say_moved() -> None:
    new, _said = _moved_case([_silk(*OWN, description=CLOSE.format("0.12"))], [_silk(*OWN, description=CLOSE.format("0.10"))])
    assert new == {0: None}


def test_footprints_that_share_a_uuid_are_no_owner() -> None:
    root = _two_footprints()
    root.append(parse_string(f'(footprint "Z" (layer "F.Cu") (uuid "{FP}") (at 0 0))'))
    names = known_warnings._names(root)
    assert known_warnings._as_one(FP) not in names.places and known_warnings._as_one(A) not in names.owner
    assert known_warnings._as_one(FP_2) in names.places


@pytest.mark.parametrize(("then_at", "now_at", "then", "now", "known"), [
    (0.0, 37.0, "Rectangle", "Polygon", True),
    (37.0, 0.0, "Polygon", "Rectangle", True),
    (0.0, 90.0, "Rectangle", "Polygon", False),
], ids=["off the grid", "back", "on the grid"])
def test_kicad_names_a_rectangle_off_the_grid_a_polygon(then_at: float, now_at: float, then: str, now: str, known: bool) -> None:
    def at(angle: float, shape: str) -> dict:
        points = [raw_geometry.place((10.0, 10.0), angle, local) for local in ((1, 0), (0, 2))]
        return _silk(*((u, x, y, f"{words} of X on F.Silkscreen") for u, (x, y), words in zip((A, B), points, (shape, "Segment"), strict=True)))

    state = _state(_two_footprints(angle=then_at), [at(then_at, then)])
    new, _said = known_warnings.compare({known_warnings.KEY: state}, [at(now_at, now)], [], lambda: _two_footprints(angle=now_at),
                                        changed=[], unproven=False, run=RUN)
    assert (new == {}) is known


@pytest.mark.parametrize("how", ["rotate", "flip"])
def test_a_rectangle_turned_off_the_grid_stays_known_with_the_real_kicad_cli(tmp_path: Path, how: str) -> None:
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")
    copy_fixture(PASS_BASE, tmp_path / "b")
    board = tmp_path / "b" / "verify_pass_base.kicad_pcb"
    root = write_layer.load(board)
    _footprint(root, "J1").append(parse_string(
        f'(fp_rect (start 0.9 0.6) (end -1.2 -0.4) (stroke (width 0.12) (type solid)) (fill no) (layer "F.SilkS") (uuid "{OWN_LINE}"))'))
    write_layer.save(root, board)
    path = pin_baseline_file(board)["baseline_path"]
    root = write_layer.load(board)
    if how == "flip":
        footprint_flip.flip(_footprint(root, "J1"), footprint_flip.Layers.of(root), angle=37)
    else:
        _set_at(_footprint(root, "J1"), 141, 87.5, 37)
    write_layer.save(root, board)
    result = verify_board(board, parity="not_applicable", parity_reason="fixture", baseline_path=path)
    own = [w for w in result["warnings"] if any(i["uuid"] == OWN_LINE for i in w["items"])]
    assert own and any("Polygon of J1" in i["description"] for w in own for i in w["items"]), result["warnings"]
    assert not any("new_since_pin" in w for w in own), own


@pytest.mark.parametrize(("corner", "now_rect", "known"), [
    ((1, 2), (0, 0, 1, 2), True),
    ((1.5, 2), (0, 0, 1, 2), False),  # not at a corner of the rectangle
    ((1, 2), (0, 0, 1, 3), False),  # the rectangle was changed
    ((1, 2), None, False),  # no rectangle any more
    ((1, 0), (0, 0, 1, 3), False),  # changed, the position is a corner of both: only the comparison of the two tells
], ids=["another corner", "no corner", "changed", "gone", "changed at a corner"])
def test_a_rectangle_is_the_same_one_at_any_of_its_corners(corner: tuple, now_rect: tuple | None, known: bool) -> None:
    places = {"f": (10.0, 10.0, 0.0, "front")}, {"f": (12.0, 10.0, 0.0, "front")}

    def item(x: float, y: float, rect: tuple | None) -> dict:
        return {"u": {"owner": "f", "description": "Rectangle of X", "pos": {"x": x, "y": y}, **({"rect": rect} if rect else {})}}

    assert known_warnings._carried(item(10, 10, (0, 0, 1, 2)), item(12 + corner[0], 10 + corner[1], now_rect), *places) is known


def test_a_pinned_position_off_the_rectangle_is_not_carried() -> None:
    places = {"f": (10.0, 10.0, 0.0, "front")}, {"f": (12.0, 10.0, 0.0, "front")}

    def item(x: float) -> dict:
        return {"u": {"owner": "f", "description": "Rectangle of X", "pos": {"x": x, "y": 10.0}, "rect": (0, 0, 1, 2)}}

    assert known_warnings._carried(item(10.5), item(12.0), *places) is False
