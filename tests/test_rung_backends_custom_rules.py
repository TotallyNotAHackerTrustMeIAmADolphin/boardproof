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


@pytest.mark.parametrize("rules, loaded", [
    ("(rule broken (constraint track_width (min 0.1mm))\n", True),
    (_rule("x", "track_width", "A.NetName == 'GND'"), RuntimeError("kicad-cli missing")),
])
def test_a_rules_file_kicad_does_not_load_leaves_the_count_unjudged(tmp_path, monkeypatch, rules, loaded):
    out = _run(tmp_path, rules, monkeypatch, loaded=loaded)
    assert out["status"] == "failure" and out["cause"] == "router-failure"
    assert out["facts"]["under_width_check"]["ran"] is False
    assert ".kicad_dru" in out["facts"]["under_width_check"]["error"]


@pytest.mark.parametrize("condition", ["B.NetName == 'VBUS'"])
def test_a_width_rule_naming_b_may_match_a_one_item_check(tmp_path, monkeypatch, condition):
    """KiCad evaluates track_width with no B item: every B field is undefined and both == and != on it
    are false, so !(B.NetName != 'GND') applies. A condition naming B is therefore kept as may-match."""
    out = _run(tmp_path, _rule("b only", "track_width", condition), monkeypatch)
    assert out["facts"]["under_width_check"]["may_be_overridden"] == 38


# issue 388: a raising width or clearance rule that may match makes the count incomplete, rule named
@pytest.mark.parametrize("kind, condition, layer", [
    ("track_width", "A.NetName == 'VBUS'", None),
])
def test_a_raising_rule_that_may_match_makes_the_count_incomplete(tmp_path, monkeypatch, kind, condition, layer):
    out = _run(tmp_path, _rule("wide", kind, condition, layer, value="5mm"), monkeypatch)
    check = out["facts"]["under_width_check"]
    assert check["incomplete"] is True and check["incomplete_rules"] == ["wide"]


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
