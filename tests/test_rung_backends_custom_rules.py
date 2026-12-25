"""Issue 377: the under-width and forced-neck count names the items a ``.kicad_dru`` rule may change.

The count judges against net classes and board minimums only. A custom rule with a
``track_width``, ``clearance``, ``via_diameter`` or ``hole_size`` (KiCad's via drill) constraint
whose condition may match an item's net marks that item with ``may_be_overridden_by``; a rules
file KiCad does not load (``dru.parse`` problems, ``dru.load_probe`` not True) leaves the count
unjudged (P9). The replay is ticket 04's rung-1 Freerouting delivery (``tests/fixtures/uw/r1fr``),
copied into ``tmp_path``; the rules file is written there through ``write_layer``.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from boardproof import dru, rung_backends, write_layer
from tests._fixture_copy import copy_fixture

TICKET04 = Path(__file__).resolve().parent / "fixtures" / "uw" / "r1fr"
BOARD_NAME = "rung1_usbc_attiny1616.kicad_pcb"


def _run(tmp_path: Path, rules: str | None, monkeypatch, loaded=True) -> dict:
    source = tmp_path / "input"
    copy_fixture(TICKET04 / "in", source)
    board = source / BOARD_NAME
    if rules is not None:
        write_layer.save_bytes(rules.encode("utf-8"), board.with_suffix(".kicad_dru"), verify=lambda _p: None)
    probes: list = []

    def probe(pcb, text, drc, **kw):
        probes.append(text)
        if isinstance(loaded, Exception):
            raise loaded
        return {"loaded": loaded, "reason": "stub"}

    monkeypatch.setattr(dru, "load_probe", probe)
    facts = json.loads((TICKET04 / "attempt0.json").read_text(encoding="utf-8"))["router_facts"]

    def backend(b, params, timeout_s, log):
        shutil.copyfile(TICKET04 / "out" / BOARD_NAME, b)
        return {"status": "ok", "cause": None, "facts": dict(facts)}

    out = rung_backends.with_under_width_check(backend)(board, {}, 60, tmp_path / "log")
    out["probes"] = probes
    return out


def _rule(name: str, kind: str, condition: str | None = None, layer: str | None = None, value: str = "0.1mm") -> str:
    cond = f' (condition "{condition}")' if condition else ""
    lay = f" (layer {layer})" if layer else ""
    return f'(version 1)\n(rule "{name}"{lay} (constraint {kind} (min {value})){cond})\n'


def test_without_a_rules_file_the_output_is_as_today(tmp_path, monkeypatch):
    out = _run(tmp_path, None, monkeypatch)
    items = out["facts"]["delivered_below_requested"]
    assert len(items) == 38 and not any("may_be_overridden_by" in i for i in items)
    assert "may_be_overridden" not in out["facts"]["under_width_check"]
    assert out["probes"] == []  # no rules file, no extra DRC run


def test_a_matching_width_rule_marks_the_items_of_its_net(tmp_path, monkeypatch):
    out = _run(tmp_path, _rule("vbus wide", "track_width", "A.NetName == 'VBUS'"), monkeypatch)
    items = out["facts"]["delivered_below_requested"]
    marked = [i for i in items if "may_be_overridden_by" in i]
    assert {i["net"] for i in marked} == {"VBUS"} and len(marked) == 6
    assert all(i["may_be_overridden_by"] == ["vbus wide"] for i in marked)
    assert out["facts"]["under_width_check"]["may_be_overridden"] == 6
    assert out["status"] == "ok"


def test_a_net_class_condition_and_a_layer_rule_mark_too(tmp_path, monkeypatch):
    out = _run(tmp_path, _rule("power", "clearance", "A.NetClass == 'Power'"), monkeypatch)
    assert out["facts"]["under_width_check"]["may_be_overridden"] == 38
    out = _run(tmp_path / "l", _rule("outer", "track_width", "A.NetName == 'nothing'", layer="outer"), monkeypatch)
    assert out["facts"]["under_width_check"]["may_be_overridden"] == 38


def test_a_non_matching_rule_changes_nothing(tmp_path, monkeypatch):
    plain = _run(tmp_path / "a", None, monkeypatch)["facts"]["delivered_below_requested"]
    out = _run(tmp_path / "b", _rule("gnd", "track_width", "A.NetName == 'GND'"), monkeypatch)
    assert out["facts"]["delivered_below_requested"] == plain
    assert out["facts"]["under_width_check"]["may_be_overridden"] == 0


def test_a_rule_of_another_constraint_type_changes_nothing(tmp_path, monkeypatch):
    out = _run(tmp_path, _rule("vbus via", "via_diameter", "A.NetName == 'VBUS'"), monkeypatch)
    assert out["facts"]["under_width_check"]["may_be_overridden"] == 0


@pytest.mark.parametrize("rules, loaded", [
    ("(rule broken (constraint track_width (min 0.1mm))\n", True),  # no version line: KiCad drops the file
    (_rule("x", "track_width", "A.NetName == 'GND'"), False),
    (_rule("x", "track_width", "A.NetName == 'GND'"), None),
    (_rule("x", "track_width", "A.NetName == 'GND'"), RuntimeError("kicad-cli missing")),
])
def test_a_rules_file_kicad_does_not_load_leaves_the_count_unjudged(tmp_path, monkeypatch, rules, loaded):
    out = _run(tmp_path, rules, monkeypatch, loaded=loaded)
    assert out["status"] == "failure" and out["cause"] == "router-failure"
    assert out["facts"]["under_width_check"]["ran"] is False
    assert ".kicad_dru" in out["facts"]["under_width_check"]["error"]


@pytest.mark.parametrize("condition", ["B.NetName == 'VBUS'", "!(B.NetName != 'GND')"])
def test_a_width_rule_naming_b_may_match_a_one_item_check(tmp_path, monkeypatch, condition):
    """KiCad evaluates track_width with no B item: every B field is undefined and both == and != on it
    are false, so !(B.NetName != 'GND') applies. A condition naming B is therefore kept as may-match."""
    out = _run(tmp_path, _rule("b only", "track_width", condition), monkeypatch)
    assert out["facts"]["under_width_check"]["may_be_overridden"] == 38


def test_a_clearance_rule_on_a_neighbour_marks_the_item(tmp_path, monkeypatch):
    out = _run(tmp_path, _rule("near gnd", "clearance", "B.NetName == 'GND'"), monkeypatch)
    assert out["facts"]["under_width_check"]["may_be_overridden"] == 38


def test_a_layer_rule_of_another_constraint_type_changes_nothing(tmp_path, monkeypatch):
    out = _run(tmp_path, _rule("outer via", "via_diameter", layer="outer"), monkeypatch)
    assert out["facts"]["under_width_check"]["may_be_overridden"] == 0


def test_a_clearance_rule_naming_only_the_neighbour_in_a_marks_the_item(tmp_path, monkeypatch):
    """Clearance pairs the item with a neighbour in either order: A may be the GND neighbour."""
    out = _run(tmp_path, _rule("gnd side", "clearance", "A.NetName == 'GND'"), monkeypatch)
    assert out["facts"]["under_width_check"]["may_be_overridden"] == 38


def test_a_clearance_rule_on_a_neighbour_without_a_net_marks_the_item(tmp_path, monkeypatch):
    out = _run(tmp_path, _rule("no net", "clearance", "B.NetName == ''"), monkeypatch)
    assert out["facts"]["under_width_check"]["may_be_overridden"] == 38


def _run_report(tmp_path: Path, rules: str | None, monkeypatch, plan: list | None = None) -> dict:
    from boardproof import rung_runner

    source = tmp_path / "input"
    copy_fixture(TICKET04 / "in", source)
    board = source / BOARD_NAME
    if rules is not None:
        write_layer.save_bytes(rules.encode("utf-8"), board.with_suffix(".kicad_dru"), verify=lambda _p: None)
    monkeypatch.setattr(dru, "load_probe", lambda *a, **k: {"loaded": True, "reason": "stub"})

    def backend(b, params, timeout_s, log):
        shutil.copyfile(TICKET04 / "out" / BOARD_NAME, b)
        return {"status": "ok", "cause": None, "facts": {}}

    plan = plan or rung_runner.load_protocol()["backends"]["freerouting"]["plan"][:1]
    return rung_runner.run_rung(
        rung="issue377", backend_name="freerouting", board=board,
        rule_files=[board.with_suffix(".kicad_pro")], plan=plan,
        backend=rung_backends.with_under_width_check(backend),
        gate=lambda b: {"verdict": "PASS", "unconnected": [], "violations": [], "warnings": [],
                        "unstable": False, "incomplete_reasons": []},
        baseline={"rules": "pinned"}, tool_versions={}, runs_root=tmp_path / "runs",
        repo_state=lambda: {"commit": "abc123", "dirty": False},
        protocol=rung_runner.load_protocol(), invariants=lambda b: {},
    )


def test_the_run_report_counts_the_marked_items_separately(tmp_path, monkeypatch):
    report = _run_report(tmp_path / "a", _rule("vbus wide", "track_width", "A.NetName == 'VBUS'"), monkeypatch)
    assert report["may_be_overridden_count"] == 6
    assert "may_be_overridden_count" not in _run_report(tmp_path / "b", None, monkeypatch)


# issue 388: a raising width or clearance rule that may match makes the count incomplete, rule named
@pytest.mark.parametrize("kind, condition, layer", [
    ("track_width", "A.NetName == 'VBUS'", None),  # condition may match
    ("track_width", None, None),  # unconditioned
    ("track_width", "A.NetName == 'nothing'", "outer"),  # layer rule
    ("track_width", "B.NetName == 'GND'", None),  # one-item condition naming B
    ("clearance", "A.NetName == 'VBUS'", None),
    ("via_diameter", None, None),  # issue 388 review F1: every dimension the count compares
    ("via_drill", None, None),
    ("hole_size", None, None),
])
def test_a_raising_rule_that_may_match_makes_the_count_incomplete(tmp_path, monkeypatch, kind, condition, layer):
    out = _run(tmp_path, _rule("wide", kind, condition, layer, value="5mm"), monkeypatch)
    check = out["facts"]["under_width_check"]
    assert check["incomplete"] is True and check["incomplete_rules"] == ["wide"]


@pytest.mark.parametrize("rules", [
    _rule("lower", "track_width", "A.NetName == 'VBUS'"),  # lowers: 0.1mm
    _rule("never", "track_width", "A.NetName == 'nothing'", value="5mm"),  # certainly false
    _rule("via", "via_diameter", value="0.01mm"),  # a via rule that lowers
    _rule("ann", "annular_width", value="5mm"),  # a constraint type the count does not compare
])
def test_a_lowering_or_certainly_false_rule_leaves_the_count_complete(tmp_path, monkeypatch, rules):
    check = _run(tmp_path, rules, monkeypatch)["facts"]["under_width_check"]
    assert "incomplete" not in check and "incomplete_rules" not in check


def test_the_run_report_names_the_rules_that_make_the_count_incomplete(tmp_path, monkeypatch):
    report = _run_report(tmp_path / "a", _rule("wide", "track_width", value="5mm"), monkeypatch)
    assert report["under_width_incomplete_rules"] == ["wide"]
    assert "under_width_incomplete_rules" not in _run_report(tmp_path / "b", None, monkeypatch)


def test_the_run_report_names_a_rule_once_across_attempts(tmp_path, monkeypatch):
    from boardproof import rung_runner

    plan = rung_runner.load_protocol()["backends"]["freerouting"]["plan"][:1] * 2
    report = _run_report(tmp_path, _rule("wide", "track_width", value="5mm"), monkeypatch, plan=plan)
    assert report["attempts_run"] == 2 and report["under_width_incomplete_rules"] == ["wide"]


def test_a_rule_with_no_minimum_to_compare_against_makes_the_count_incomplete(tmp_path, monkeypatch):
    real, mark = rung_backends._requirement, rung_backends.mark_rule_dependent
    marking = []

    def no_clearance(data, net, class_key, rule_key):  # only the rule comparison finds no minimum
        if marking and class_key == "clearance":
            raise rung_backends.UnderWidthCheckError("no clearance defined")
        return real(data, net, class_key, rule_key)

    def marked(*a):
        marking.append(1)
        return mark(*a)

    monkeypatch.setattr(rung_backends, "_requirement", no_clearance)
    monkeypatch.setattr(rung_backends, "mark_rule_dependent", marked)
    check = _run(tmp_path, _rule("gap", "clearance", value="0.01mm"), monkeypatch)["facts"]["under_width_check"]
    assert check.get("incomplete_rules") == ["gap"], check


def test_a_via_rule_above_the_micro_via_minimum_makes_the_count_incomplete(tmp_path, monkeypatch):
    """The count may judge a via as a micro via (0.3 mm here, the via asks 0.45 mm): the smaller minimum is compared."""
    check = _run(tmp_path, _rule("mid", "via_diameter", value="0.4mm"), monkeypatch)["facts"]["under_width_check"]
    assert check["incomplete_rules"] == ["mid"]


def test_a_minimum_that_is_not_read_makes_the_count_incomplete(tmp_path, monkeypatch):  # issue 571
    """KiCad asks 0.2 mm; read as its first length the rule seemed to lower the minimum."""
    out = _run(tmp_path, _rule("sum", "track_width", value="0.1mm + 0.1mm"), monkeypatch)
    check = out["facts"]["under_width_check"]
    assert check["incomplete"] is True and check["incomplete_rules"] == ["sum"]
