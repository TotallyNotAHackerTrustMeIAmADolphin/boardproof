"""What a schematic parity finding does to the verdict (issue 592), against the real kicad-cli.

KiCad grades every parity finding as ``warning`` by default, so a board that contradicts its schematic
got a PASS. No report here is invented: each board is changed through the S-expression API, refilled and
saved by kicad-cli, pinned and graded. ``_grade`` is the whole gate; ``_grade_once`` gives the gate's three
runs the one real report of the refill that wrote the board, to save time.

The start is ``_hierarchical_pass_board``: R1, J1 and D1 on the nets VCC, GND and LED_ANODE. Its board
says LED_ANODE and its schematic /LED/LED_ANODE, with the same pads: a renamed net, and a PASS.
"""

from __future__ import annotations

import copy
import json
import shutil
import uuid
from collections import Counter
from pathlib import Path
from typing import Any, Callable

import pytest

from boardproof import kicad_cli, schematic_parity, write_layer
from boardproof.verify_board import kicad_refill_in_place, pin_baseline_file, verify_board
from tests._fixture_copy import copy_fixture
from tests.test_verify_board_netlist_guard import RUNG1_INPUT, _hierarchical_pass_board

Change = Callable[[Any, Path], None]


# --- changing the board --------------------------------------------------------------------


@pytest.fixture(scope="module")
def base(tmp_path_factory) -> Path:
    return _hierarchical_pass_board(tmp_path_factory.mktemp("parity"))


def _reference(footprint: Any) -> Any:
    return next(p for p in footprint.find_children("property") if p.get_string(0) == "Reference")


def _footprint(root: Any, ref: str) -> Any:
    return next(f for f in root.find_children("footprint") if _reference(f).get_string(1) == ref)


def rename(**names: str) -> Change:
    """Give nets other names on every pad, track and zone; no copper moves."""

    def walk(node: Any) -> None:
        for child in node.children:
            if getattr(child, "name", None) in ("net", "net_name") and child.get_string(0) in names:
                write_layer.set_string(child, 0, names[child.get_string(0)])
            walk(child)

    return lambda root, _pcb: walk(root)


SAME_NAMES = rename(LED_ANODE="/LED/LED_ANODE")  # the board without its renamed net: no parity finding at all


def turn(ref: str) -> Change:
    """Exchange the pad numbers 1 and 2: the part sits the wrong way round on unchanged copper."""

    def change(root: Any, _pcb: Path) -> None:
        for pad in _footprint(root, ref).find_children("pad"):
            write_layer.set_string(pad, 0, {"1": "2", "2": "1"}[pad.get_string(0)])

    return change


def remove(ref: str) -> Change:
    return lambda root, _pcb: root.children.remove(_footprint(root, ref))


def add(ref: str, *, x: float = 170.0, attr: str | None = None, net: str | None = None) -> Change:
    """A copy of R1 under ``ref``, apart from the board's copper, its pads on ``net`` or on none."""

    def fresh(node: Any) -> None:
        for child in node.children:
            if getattr(child, "name", None) == "uuid":
                write_layer.set_string(child, 0, str(uuid.uuid4()))
            fresh(child)

    def change(root: Any, _pcb: Path) -> None:
        from kicad_tools.sexp import SExp

        part = copy.deepcopy(_footprint(root, "R1"))
        fresh(part)
        # KiCad saves footprints in the order of their uuids and compares the first one of a reference: keep the copy last.
        write_layer.set_string(part.find("uuid"), 0, "ffffffff" + str(uuid.uuid4())[8:])
        write_layer.set_string(_reference(part), 1, ref)
        write_layer.set_number(part.find("at"), 0, x)
        for pad in part.find_children("pad"):
            if net is None:
                pad.children.remove(pad.find("net"))
            else:
                write_layer.set_string(pad.find("net"), 0, net)
        if attr:
            part.children.append(SExp.list("attr", write_layer.symbol(attr)))
        root.children.append(part)

    return change


def project(edit: Callable[[dict], None]) -> Change:
    def change(_root: Any, pcb: Path) -> None:
        path = pcb.with_suffix(".kicad_pro")
        data = json.loads(path.read_text(encoding="utf-8"))
        edit(data)
        write_layer.save_project(data, path)

    return change


def severity(**levels: str) -> Change:
    return project(lambda d: d["board"]["design_settings"].setdefault("rule_severities", {}).update(levels))


def supply_class(*patterns: str) -> Change:
    """A net class with 1.5 mm clearance, more than the board has, for the nets of ``patterns``."""

    def edit(data: dict) -> None:
        settings = data["net_settings"]
        settings["classes"].append({**settings["classes"][0], "name": "SUPPLY", "clearance": 1.5, "priority": 0})
        settings["netclass_patterns"] = [{"netclass": "SUPPLY", "pattern": p} for p in patterns]

    return project(edit)


def custom_rule(body: str) -> Change:
    return lambda _root, pcb: pcb.with_suffix(".kicad_dru").write_text(f"(version 1)\n{body}\n", encoding="utf-8")


def _write(base: Path, tmp_path: Path, *changes: Change) -> Path:
    folder = tmp_path / "board"
    copy_fixture(base.parent, folder)
    pcb = folder / base.name
    root = write_layer.load(pcb)
    for change in changes:
        change(root, pcb)
    write_layer.save(root, pcb)
    return pcb


def _changed(base: Path, tmp_path: Path, *changes: Change) -> Path:
    pcb = _write(base, tmp_path, *changes)
    kicad_cli.refill_and_save(pcb)
    return pcb


def _grade(pcb: Path) -> dict:
    """The whole gate, as the tool runs it."""
    return verify_board(pcb, parity="required", baseline_path=pin_baseline_file(pcb)["baseline_path"])


def _grade_once(base: Path, tmp_path: Path, *changes: Change) -> dict:
    """The gate on real reports, each made once: the refill with parity that saves the board, and the stored fill."""
    pcb = _write(base, tmp_path, *changes)
    refilled = kicad_cli.refill_and_save(pcb, schematic_parity=True)
    stored = kicad_cli.run_drc(pcb, refill_zones=False, schematic_parity=False)

    def drc(board: Path, *, refill_zones: bool, schematic_parity: bool) -> dict:
        if board.read_bytes() != pcb.read_bytes():  # the board under the schematic's names: another board
            return kicad_cli.run_drc(board, refill_zones=refill_zones, schematic_parity=schematic_parity)
        assert refill_zones == schematic_parity
        return refilled if refill_zones else stored

    pinned = pin_baseline_file(pcb, drc=drc)["baseline_path"]
    return verify_board(pcb, parity="required", baseline_path=pinned, drc=drc, refill=kicad_refill_in_place)


def _kinds(result: dict, key: str) -> Counter:
    return Counter(v["type"] for v in result[key] if v["type"] in schematic_parity.KINDS)


# --- a contradiction is a FAIL -------------------------------------------------------------


@pytest.mark.parametrize(
    "changes, kinds",
    [
        pytest.param([remove("R1")], {"missing_footprint": 1}, id="part-missing"),
        pytest.param([add("H1")], {"extra_footprint": 1}, id="part-extra"),
        pytest.param([add("R1")], {"duplicate_footprints": 1}, id="part-twice"),
        pytest.param([turn("D1")], {"net_conflict": 2}, id="led-reversed"),
        pytest.param([turn("J1")], {"net_conflict": 2}, id="supply-reversed"),
        # Only the names differ: every pad is still joined to the same pads. But a net class or a rule for
        # VCC now judges the copper of GND, so it is no rename (the manager's decision, point 3).
        pytest.param([rename(VCC="GND", GND="VCC")], {"net_conflict": 4}, id="names-swapped"),
    ],
)
def test_a_board_that_contradicts_its_schematic_fails(base: Path, tmp_path: Path, changes, kinds) -> None:
    result = _grade(_changed(base, tmp_path, SAME_NAMES, *changes))

    assert result["verdict"] == "FAIL", (result["incomplete_reasons"], result["warnings"])
    assert _kinds(result, "violations") == kinds
    assert not _kinds(result, "warnings")
    # KiCad lists every wrong pad, and nothing may say it does not; only the pads of a second R1 it leaves out.
    unlisted = [r for r in result["incomplete_reasons"] if "KiCad does not list them: R1.1 is on no net" in r]
    assert result["incomplete_reasons"] == unlisted and len(unlisted) == ("duplicate_footprints" in kinds)
    assert {v["severity"] for v in result["violations"]} == {"warning"}  # KiCad's own grade stays visible
    assert result["unstable"] is False  # each of the three runs asks for parity, the saving refill too (issue 596)


def test_an_empty_board_fails(tmp_path: Path) -> None:
    """The board rung 1 starts from: no part on it, 13 in the schematic. It was a PASS."""
    source = RUNG1_INPUT.parents[1] / "project"
    copy_fixture(source, tmp_path / "empty")

    result = _grade(tmp_path / "empty" / "rung1_usbc_attiny1616.kicad_pcb")

    assert result["verdict"] == "FAIL"
    assert _kinds(result, "violations") == {"missing_footprint": 13}
    assert result["unstable"] is False  # no stored fill here: the run that saves is another one than above (issue 596)


# --- what KiCad does not report is not a PASS ----------------------------------------------


@pytest.mark.parametrize(
    "kind, change",
    [
        ("net_conflict", turn("D1")),
        ("missing_footprint", remove("R1")),
        ("extra_footprint", add("H1")),
        ("duplicate_footprints", add("R1")),
    ],
)
def test_a_deciding_kind_set_to_ignore_is_incomplete(base: Path, tmp_path: Path, kind: str, change: Change) -> None:
    result = _grade_once(base, tmp_path, SAME_NAMES, change, severity(**{kind: "ignore"}))

    assert result["verdict"] == "INCOMPLETE"
    assert any(kind in r and "ignore" in r and "parity" in r for r in result["incomplete_reasons"])


def test_a_list_cut_at_kicads_limit_is_incomplete(base: Path, tmp_path: Path) -> None:
    """KiCad stops at 199 findings per kind and says nothing: 210 extra parts are 199 in the report."""
    result = _grade_once(base, tmp_path, *[add(f"X{i}", x=170 + 3 * i) for i in range(210)])

    assert result["verdict"] == "FAIL" and result["list_complete"] is False
    assert _kinds(result, "violations")["extra_footprint"] == 199
    assert any("truncated" in r and "extra_footprint" in r for r in result["incomplete_reasons"])


# --- boards that keep their PASS -----------------------------------------------------------


def test_a_renamed_net_with_the_same_pads_stays_a_pass_and_is_named(base: Path, tmp_path: Path) -> None:
    pcb = _changed(base, tmp_path, rename(VCC="VBUS"))
    pinned = pin_baseline_file(pcb)["baseline_path"]
    before = {f: f.read_bytes() for f in pcb.parent.rglob("*") if f.is_file()}
    result = verify_board(pcb, parity="required", baseline_path=pinned)

    assert before == {f: f.read_bytes() for f in pcb.parent.rglob("*") if f.is_file()}  # only a scratch copy is renamed
    assert result["verdict"] == "PASS", (result["violations"], result["incomplete_reasons"])
    assert result["parity"]["renamed_nets"] == [
        {"board_net": "LED_ANODE", "schematic_net": "/LED/LED_ANODE", "pads": ["D1.2", "R1.2"]},
        {"board_net": "VBUS", "schematic_net": "VCC", "pads": ["J1.1", "R1.1"]},
    ]
    assert _kinds(result, "warnings") == {"net_conflict": 4}
    assert any("VBUS" in n and "VCC" in n and "same pads" in n for n in result["notes"])


@pytest.mark.parametrize("net", [None, "VBUS"], ids=["no-net", "on-the-renamed-net"])
def test_a_board_only_part_costs_nothing(base: Path, tmp_path: Path, net: str | None) -> None:
    """A mounting hole or logo marked "not in schematic": KiCad does not compare it. ``net``: also with its pads on a renamed net
    (GND keeps no open item: the pads of the added part sit on their own net name only where asked)."""
    changes = [rename(VCC="VBUS"), add("H1", attr="board_only", net=net)]
    result = _grade_once(base, tmp_path, *changes)

    # The added pads are not wired, so the board with a net on them has open items; no parity finding decides.
    assert not _kinds(result, "violations")
    assert [r["board_net"] for r in result["parity"]["renamed_nets"]] == ["LED_ANODE", "VBUS"]
    if net is None:
        assert result["verdict"] == "PASS", (result["violations"], result["incomplete_reasons"])


def test_the_other_parity_kinds_stay_warnings_and_are_named(base: Path, tmp_path: Path) -> None:
    def value(root: Any, _pcb: Path) -> None:
        prop = next(p for p in _footprint(root, "R1").find_children("property") if p.get_string(0) == "Value")
        write_layer.set_string(prop, 1, "10k")

    result = _grade_once(base, tmp_path, value)

    assert result["verdict"] == "PASS", (result["violations"], result["incomplete_reasons"])
    assert _kinds(result, "warnings")["footprint_symbol_mismatch"] == 1
    assert any("footprint_symbol_mismatch" in n and "do not decide" in n for n in result["notes"])


# --- a rename that changes the rules ---------------------------------------------------------


def _rules_judge_the_name(result: dict, *words: str) -> None:
    assert result["verdict"] == "INCOMPLETE", (result["verdict"], result["violations"])
    reasons = [r for r in result["incomplete_reasons"] if "VBUS" in r]
    assert reasons and all(w in reasons[0] for w in words), result["incomplete_reasons"]


def test_a_rename_out_of_a_net_class_is_no_pass(base: Path, tmp_path: Path) -> None:
    """With the class on VCC the board has clearance errors; renamed to VBUS KiCad finds none."""
    honest = _grade_once(base, tmp_path / "a", supply_class("VCC"))
    assert honest["verdict"] == "FAIL" and {v["type"] for v in honest["violations"]} == {"clearance"}

    result = _grade_once(base, tmp_path / "b", supply_class("VCC"), rename(VCC="VBUS"))

    assert result["violations"] == []
    _rules_judge_the_name(result, "net class", "VCC", "SUPPLY")


def test_a_rename_inside_one_net_class_keeps_its_verdict(base: Path, tmp_path: Path) -> None:
    result = _grade_once(base, tmp_path, supply_class("VCC", "VBUS"), rename(VCC="VBUS"))

    assert result["verdict"] == "FAIL" and {v["type"] for v in result["violations"]} == {"clearance"}
    assert not any("VBUS" in r for r in result["incomplete_reasons"])


def test_a_rename_out_of_a_custom_rule_is_no_pass(base: Path, tmp_path: Path) -> None:
    rule = custom_rule("(rule \"supply\" (condition \"A.NetName == 'VCC'\") (constraint clearance (min 1.5mm)))")
    result = _grade_once(base, tmp_path, rule, rename(VCC="VBUS"))

    assert result["violations"] == []
    _rules_judge_the_name(result, "rule", "supply")


def test_a_custom_rule_that_reads_no_net_name_costs_nothing(base: Path, tmp_path: Path) -> None:
    rule = custom_rule(
        "(rule \"vias\" (condition \"A.Type == 'Via' && !A.hasNetclass('HV')\") (constraint hole_size (min 0.2mm)))"
    )
    result = _grade_once(base, tmp_path, rule, rename(VCC="VBUS"))

    assert result["verdict"] == "PASS", (result["violations"], result["incomplete_reasons"])


def test_a_rename_out_of_an_assertion_is_no_pass(base: Path, tmp_path: Path) -> None:
    """A rule can read the name in its assertion too (review 1, B1): 2 errors as VCC, none as VBUS."""
    rule = custom_rule(
        "(rule \"wide\" (condition \"A.Type == 'Track'\") (constraint assertion \"A.NetName != 'VCC' || A.Width >= 2mm\"))"
    )
    honest = _grade_once(base, tmp_path / "a", rule)
    assert honest["verdict"] == "FAIL" and _count(honest, "assertion_failure") == 2

    result = _grade_once(base, tmp_path / "b", rule, rename(VCC="VBUS"))

    assert result["violations"] == []
    _rules_judge_the_name(result, "rule", "wide")


def test_a_rename_that_makes_a_differential_pair_is_no_pass(base: Path, tmp_path: Path) -> None:
    """KiCad pairs nets by the end of their names and allows the pair gap between the two, here less than the
    clearance: of the board's 5 clearance errors 3 are left. Only KiCad's run under the schematic's names sees it."""

    def edit(data: dict) -> None:
        data["net_settings"]["classes"][0].update(clearance=1.0, diff_pair_gap=0.1)

    honest = _grade_once(base, tmp_path / "a", project(edit))
    result = _grade_once(base, tmp_path / "b", project(edit), rename(VCC="S_P", GND="S_N"))

    assert _count(honest, "clearance") > _count(result, "clearance")
    assert any("S_P" in r and "more errors on the same copper" in r and "clearance" in r for r in result["incomplete_reasons"])


def test_a_rename_that_hides_a_short_is_no_pass(base: Path, tmp_path: Path) -> None:
    """KiCad lets copper touch a pad of type ``free`` whose net is called ``unconnected-(...`` (review 1, B2).
    A GND track runs into J1.1: a short as VCC, nothing under the other name."""

    def short(root: Any, _pcb: Path) -> None:
        pad = _pad(root, "J1", "1")
        _set_pintype(pad, "free")
        root.children.append(_track(root, "GND", "B.Cu", (141, 88.77), (141, 87.1)))

    honest = _grade_once(base, tmp_path / "a", SAME_NAMES, short)
    assert _count(honest, "shorting_items")

    result = _grade_once(base, tmp_path / "b", SAME_NAMES, short, rename(VCC="unconnected-(J1-A-Pad1)"))

    assert not _count(result, "shorting_items")
    assert result["verdict"] == "INCOMPLETE", (result["verdict"], result["violations"])
    assert any("shorting_items" in r and "same copper" in r for r in result["incomplete_reasons"])


def test_a_renamed_net_and_a_custom_rule_each_get_their_own_run(base: Path, tmp_path: Path) -> None:
    """The run for shorts (issue 591) and the run under the schematic's names share the scratch copy's function only."""
    result = _grade(_changed(base, tmp_path, custom_rule("(rule \"plain\" (constraint clearance (min 0.2mm)))")))

    assert (result["verdict"], result["incomplete_reasons"]) == ("PASS", [])
    assert [r["board_net"] for r in result["parity"]["renamed_nets"]] == ["LED_ANODE"]
    kinds = Counter(run["kind"] for run in result["progress"]["runs"])
    assert kinds["DRC under the schematic's net names, no refill"] == 1
    assert kinds["DRC for shorts at any clearance and for a .kicad_dru that KiCad ignores"] == 1
    assert sum(kinds.values()) == result["progress"]["planned_runs"]


def test_an_error_of_the_stored_fill_is_not_blamed_on_the_name(base: Path, tmp_path: Path) -> None:
    """A track through the stored fill of the zone: an error under either name, gone only after a refill."""

    def through_the_fill(root: Any, _pcb: Path) -> None:
        root.children.append(_track(root, "LED_ANODE", "F.Cu", (157.27, 87.5), (157.27, 93)))

    result = _grade(_write(base, tmp_path, through_the_fill))  # not refilled

    assert result["verdict"] == "FAIL" and [v.get("stored_fill_only") for v in result["violations"]] == [True]
    assert [r["board_net"] for r in result["parity"]["renamed_nets"]] == ["LED_ANODE"]
    assert not any("same copper" in r for r in result["incomplete_reasons"])


def test_a_rename_that_hides_an_open_item_is_no_pass(base: Path, tmp_path: Path) -> None:
    """A loose track still called VCC: open as long as the pads are on VCC, an unused net beside VBUS."""

    def loose(root: Any, _pcb: Path) -> None:
        root.children.append(_track(root, "VCC", "F.Cu", (145, 95), (150, 95)))

    result = _grade_once(base, tmp_path, SAME_NAMES, rename(VCC="VBUS"), loose)

    assert result["unconnected"] == [] and result["violations"] == []
    assert result["verdict"] == "INCOMPLETE", result["verdict"]
    assert any("unconnected_items" in r and "same copper" in r for r in result["incomplete_reasons"])


def test_a_class_that_cannot_be_compared_is_no_pass(base: Path, tmp_path: Path) -> None:
    """A net class pattern boardproof does not read (an inline flag) proves nothing about the two names."""

    def edit(data: dict) -> None:
        data["net_settings"]["netclass_patterns"] = [{"netclass": "Default", "pattern": "(?i)led.*"}]

    result = _grade_once(base, tmp_path, project(edit))

    assert result["verdict"] == "INCOMPLETE", (result["verdict"], result["violations"])
    assert any("could not be compared" in r and "LED_ANODE" in r for r in result["incomplete_reasons"])


def _track(root: Any, net: str, layer: str, start: tuple, end: tuple) -> Any:
    track = copy.deepcopy(root.find_children("segment")[0])
    for tag, at in (("start", start), ("end", end)):
        for index, value in enumerate(at):
            write_layer.set_number(track.find(tag), index, value)
    write_layer.set_string(track.find("layer"), 0, layer)
    write_layer.set_string(track.find("net"), 0, net)
    write_layer.set_string(track.find("uuid"), 0, str(uuid.uuid4()))
    return track


def _count(result: dict, kind: str) -> int:
    return sum(v["type"] == kind for v in result["violations"])


def _pad(root: Any, ref: str, number: str) -> Any:
    return next(p for p in _footprint(root, ref).find_children("pad") if p.get_string(0) == number)


def _set_pintype(pad: Any, kind: str) -> None:
    from kicad_tools.sexp import SExp

    old = pad.find("pintype")
    if old is not None:
        pad.children.remove(old)
    pad.children.insert(pad.children.index(pad.find("uuid")), SExp.list("pintype", write_layer.string(kind)))


# --- what KiCad leaves out -------------------------------------------------------------------


@pytest.mark.parametrize("alone", [True, False], ids=["wrong-net", "whole-net-renamed"])
def test_a_wrong_net_kicad_does_not_list_is_no_silent_pass(base: Path, tmp_path: Path, alone: bool) -> None:
    """KiCad skips a pad of type ``no_connect`` whose net begins with the schematic's name and ``_`` (review 1, B3)."""

    def stale(root: Any, _pcb: Path) -> None:
        for ref, number in [("D1", "1")] if alone else [("D1", "1"), ("J1", "2")]:
            _set_pintype(_pad(root, ref, number), "passive+no_connect")
        if alone:
            write_layer.set_string(_pad(root, "D1", "1").find("net"), 0, "GND_ISO")
        else:
            rename(GND="GND_ISO")(root, _pcb)

    result = _grade_once(base, tmp_path, SAME_NAMES, stale)

    assert not _kinds(result, "warnings")["net_conflict"]  # KiCad says nothing
    if alone:
        assert result["verdict"] != "PASS"
        assert any("D1.1 is on GND_ISO, in the schematic on GND" in r for r in result["incomplete_reasons"])
    else:
        assert [r["board_net"] for r in result["parity"]["renamed_nets"]] == ["GND_ISO"]


def test_a_second_board_only_part_of_the_same_name_costs_nothing(base: Path, tmp_path: Path) -> None:
    """KiCad compares the first R1 only, also beside a renamed net (review 1, B5)."""
    result = _grade_once(base, tmp_path, add("R1", attr="board_only"))

    assert result["verdict"] == "PASS", (result["violations"], result["incomplete_reasons"])
    assert [r["board_net"] for r in result["parity"]["renamed_nets"]] == ["LED_ANODE"]


def test_a_pin_without_a_pad_fails(base: Path, tmp_path: Path) -> None:
    """KiCad lists it on the footprint, not on a pad."""

    def no_pad(root: Any, _pcb: Path) -> None:
        _footprint(root, "D1").children.remove(_pad(root, "D1", "1"))

    result = _grade_once(base, tmp_path, SAME_NAMES, no_pad)

    assert result["verdict"] == "FAIL" and _kinds(result, "violations") == {"net_conflict": 1}


def test_an_excluded_finding_still_decides(base: Path, tmp_path: Path) -> None:
    nobody = "00000000-0000-0000-0000-000000000000"
    exclude = project(
        lambda d: d["board"]["design_settings"].update(drc_exclusions=[f"missing_footprint|0|0|{nobody}|{nobody}"])
    )
    result = _grade_once(base, tmp_path, SAME_NAMES, remove("R1"), exclude)

    assert result["verdict"] == "FAIL"
    assert [v.get("excluded") for v in result["violations"] if v["type"] == "missing_footprint"] == [True]


def test_a_kind_the_project_raises_to_error_fails_and_no_note_denies_it(base: Path, tmp_path: Path) -> None:
    def value(root: Any, _pcb: Path) -> None:
        prop = next(p for p in _footprint(root, "R1").find_children("property") if p.get_string(0) == "Value")
        write_layer.set_string(prop, 1, "10k")

    raised = severity(footprint_symbol_mismatch="error", net_conflict="error")
    result = _grade_once(base, tmp_path, value, raised)

    assert result["verdict"] == "FAIL"
    assert _kinds(result, "violations") == {"footprint_symbol_mismatch": 1, "net_conflict": 2}
    assert not any("do not decide" in n for n in result["notes"])
    assert any("LED_ANODE" in n and "raises net_conflict" in n for n in result["notes"])


@pytest.mark.parametrize("failure", ["error", "no list", "cut"])
def test_a_run_under_the_schematics_names_that_fails_is_incomplete(base: Path, tmp_path: Path, failure: str) -> None:
    pcb = _changed(base, tmp_path)
    ran: list[tuple[str, dict]] = []

    def drc(board: Path, **flags: bool) -> dict:
        if board.read_bytes() == pcb.read_bytes():
            return kicad_cli.run_drc(board, **flags)
        ran.append((board.name, flags))
        if failure == "error":
            raise kicad_cli.KicadCliError("kicad-cli timed out")
        if failure == "no list":
            return {"violations": []}
        return {"violations": [{"type": "silk_overlap", "severity": "warning"}] * 199, "unconnected_items": []}

    pinned = pin_baseline_file(pcb)["baseline_path"]
    result = verify_board(pcb, parity="required", baseline_path=pinned, drc=drc, refill=kicad_refill_in_place)

    # once, on the copper of the file: no new fill
    assert ran == [(pcb.name, {"refill_zones": False, "schematic_parity": False})]
    assert result["verdict"] == "INCOMPLETE", (result["verdict"], result["violations"])
    assert any("could not be graded with the schematic's net names" in r for r in result["incomplete_reasons"])


def test_the_extra_run_is_made_only_for_a_renamed_net(base: Path, tmp_path: Path) -> None:
    def extra(result: dict) -> int:
        assert result["verdict"] == "PASS" and result["progress"]["planned_runs"] == len(result["progress"]["runs"])
        return sum("schematic's net names" in run["kind"] for run in result["progress"]["runs"])

    assert extra(_grade_once(base, tmp_path / "a")) == 1
    assert extra(_grade_once(base, tmp_path / "b", SAME_NAMES)) == 0


# --- a comparison that cannot be made ----------------------------------------------------------


def test_a_net_conflict_that_cannot_be_compared_is_incomplete(base: Path, tmp_path: Path, monkeypatch) -> None:
    pcb = _changed(base, tmp_path)

    def broken(*_args: Any, **_kwargs: Any) -> None:
        raise kicad_cli.KicadCliError("kicad-cli sch export netlist exited 3")

    monkeypatch.setattr(schematic_parity, "schematic_nets", broken)
    result = _grade(pcb)

    assert result["verdict"] == "INCOMPLETE" and result["violations"] == []
    assert any("net_conflict" in r and "exited 3" in r for r in result["incomplete_reasons"])


def test_a_uuid_used_twice_names_no_pad(base: Path, tmp_path: Path) -> None:
    def twice(root: Any, _pcb: Path) -> None:
        same = _pad(root, "D1", "2").find("uuid").get_string(0)
        write_layer.set_string(_pad(root, "R1", "2").find("uuid"), 0, same)

    pcb = _write(base, tmp_path, twice)  # not saved by KiCad, which would give one of them a new uuid
    result = _grade(pcb)

    assert result["verdict"] == "INCOMPLETE", (result["verdict"], result["violations"])
    assert any("net_conflict" in r and "uuid" in r for r in result["incomplete_reasons"])


def test_the_netlist_comes_from_untouched_sheets(base: Path, tmp_path: Path, monkeypatch) -> None:
    """The netlist guard rewrites the sub-sheets of its copy (``sch upgrade``); the comparison reads another one."""
    pcb = _changed(base, tmp_path)
    real, seen = schematic_parity.schematic_nets, []

    def watched(root_sheet: Path, *rest: Any):
        seen.append(all(s.read_bytes() == (pcb.parent / s.name).read_bytes() for s in root_sheet.parent.glob("*.kicad_sch")))
        return real(root_sheet, *rest)

    monkeypatch.setattr(schematic_parity, "schematic_nets", watched)

    assert _grade(pcb)["verdict"] == "PASS"
    assert seen == [True]


def test_a_pad_kicad_cannot_name_is_incomplete(base: Path, tmp_path: Path) -> None:
    """A pad without a uuid gets another one in every run, so its finding cannot be matched to a pad."""
    pcb = _changed(base, tmp_path)
    root = write_layer.load(pcb)
    pad = next(p for p in _footprint(root, "D1").find_children("pad") if p.get_string(0) == "2")
    pad.children.remove(pad.find("uuid"))
    write_layer.save(root, pcb)

    result = _grade(pcb)

    assert result["verdict"] == "INCOMPLETE", (result["verdict"], result["violations"])
    assert any("net_conflict" in r and "uuid" in r for r in result["incomplete_reasons"])


def test_pads_without_uuids_are_not_said_to_be_unlisted(base: Path, tmp_path: Path) -> None:
    def nameless(root: Any, _pcb: Path) -> None:
        for footprint in root.find_children("footprint"):
            for pad in footprint.find_children("pad"):
                pad.children.remove(pad.find("uuid"))

    result = _grade(_write(base, tmp_path, SAME_NAMES, turn("D1"), nameless))

    assert result["verdict"] == "INCOMPLETE", (result["verdict"], result["violations"])
    assert not any("does not list" in r for r in result["incomplete_reasons"])
    assert any("D1.1 is on LED_ANODE" in r.replace("/LED/", "") and "matched" in r for r in result["incomplete_reasons"])
    assert any(": 2 net_conflict finding(s)" in r for r in result["incomplete_reasons"])  # not once per run


def test_a_declared_missing_schematic_is_not_judged(base: Path, tmp_path: Path) -> None:
    pcb = _changed(base, tmp_path, remove("R1"), severity(missing_footprint="ignore"))
    for sheet in pcb.parent.glob("*.kicad_sch"):
        sheet.unlink()
    shutil.rmtree(pcb.parent / ".boardproof", ignore_errors=True)

    result = verify_board(pcb, parity="not_applicable", parity_reason="no schematic", baseline=pin_baseline_file(pcb))

    assert not any("parity" in r for r in result["incomplete_reasons"])
    assert result["parity"] == {"status": "not_applicable", "reason": "no schematic"}
