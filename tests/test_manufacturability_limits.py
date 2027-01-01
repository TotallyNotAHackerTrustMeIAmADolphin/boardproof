"""Every limit of a manufacturer is judged somehow (issue 864)."""

from __future__ import annotations

import dataclasses
import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp

from boardproof import fab_rules, gerber_openings, owner_report, pre_order_check, write_layer
from boardproof.manufacturing_profiles import eurocircuits_class
from boardproof.manufacturing_profiles import fab_measure
from boardproof.manufacturing_profiles.compare import FIELD_JUDGEMENT, compare_to_profile
from boardproof.manufacturing_profiles.registry import get_design_rules
from boardproof.manufacturing_profiles.models import CANONICAL_FROM_FAB_FIELD, FabDesignRules
from boardproof.toolsets import routing, verification
from tests.test_config_id_threading import _routing_tools
from tests.test_fab_export import _project
from tests.test_manufacturability_floor import _all_above_floor
from tests.test_order_audit_860 import _copper
from tests.test_pre_order_check import _set_project

JLC = get_design_rules("jlcpcb")
_HOW = {"board_rule", "measured", "not_checked", "not_a_limit"}


def test_every_field_of_the_fab_rules_is_judged() -> None:
    fields = {f.name for f in dataclasses.fields(FabDesignRules)}
    assert fields - set(FIELD_JUDGEMENT) == set(), "a new limit: say in compare.FIELD_JUDGEMENT how it is judged"
    assert set(FIELD_JUDGEMENT) - fields == set(), "FIELD_JUDGEMENT names a field that is gone"
    for field, (how, detail) in FIELD_JUDGEMENT.items():
        assert how in _HOW and detail, field


def test_a_field_said_to_be_compared_with_a_board_rule_is() -> None:
    said = {(detail, field) for field, (how, detail) in FIELD_JUDGEMENT.items() if how == "board_rule"}
    assert said == set(CANONICAL_FROM_FAB_FIELD.items())


# --- the places that judged with a weight or layer count other than the board's (the manager's points)


def _board(tmp_path: Path, front_mm: float | None = None) -> Path:
    pcb = _project(tmp_path)
    if front_mm is not None:
        _copper(pcb, front_mm)
    return pcb


def test_the_owner_section_of_verify_board_judges_with_the_stated_weight(tmp_path: Path) -> None:
    root = write_layer.load(_board(tmp_path, 0.07))
    assert owner_report.own_layers(root) == (2, 2.0, None)


def test_the_owner_section_names_the_weight_it_took(tmp_path: Path) -> None:
    pcb = _board(tmp_path, 0.07)
    said = " ".join(owner_report.fab_entries(pcb, "jlcpcb", owner_report.own_layers, assumed=True))
    assert "2 oz copper" in said and "1 oz copper" not in said


def test_the_krt_grade_judges_with_the_stated_weight(tmp_path: Path) -> None:
    got = routing._krt_manufacturability(_board(tmp_path, 0.07), {}, "jlcpcb", 2)
    assert got.get("fab_config_id") == "2layer_2oz", got


@pytest.mark.parametrize("call", ["manufacturability", "choice", "geometry"])
def test_a_config_id_for_more_layers_than_the_board_has_is_refused(tmp_path: Path, call: str) -> None:
    pcb = _board(tmp_path)
    if call == "manufacturability":
        got = verification._manufacturability(pcb, "jlcpcb", None, None, "4layer_1oz")
        assert got["status"] == "incomplete" and "4layer_1oz" in got["reason"], got
    elif call == "choice":
        with pytest.raises(LookupError, match="4layer_1oz"):
            pre_order_check._fab_choice(write_layer.load(pcb), None, None, "4layer_1oz")
    else:
        got = verification._resolve_rules(pcb, {}, "jlcpcb", None, None, True, "4layer_1oz")
        assert "4layer_1oz" in got.get("error", ""), got


def test_eurocircuits_class_reads_a_stated_35_um_on_18_um_base_copper_as_the_check_does(tmp_path: Path) -> None:
    pcb = _project(tmp_path)
    _copper(pcb, 0.035)
    root = write_layer.load(pcb)
    board = eurocircuits_class._Board()
    eurocircuits_class._stackup(board, root.find("setup"), "18um")
    assert board.unread == []
    _copper(pcb, 0.07)
    board = eurocircuits_class._Board()
    eurocircuits_class._stackup(board, write_layer.load(pcb).find("setup"), "18um")
    assert any("thicker" in why for why in board.unread)


# --- board size


def _outline(pcb: Path, width: float, height: float) -> None:
    """Replace the outline by a rectangle of this size (through the write layer)."""
    root = write_layer.load(pcb)
    for node in [c for c in root.children if not c.is_atom and c.name.startswith("gr_") and c.find("layer") is not None
                 and str(c.find("layer").values[0]) == "Edge.Cuts"]:
        root.remove(node)
    root.append(SExp.list("gr_rect", SExp.list("start", 100.0, 100.0), SExp.list("end", 100.0 + width, 100.0 + height),
                          SExp.list("stroke", SExp.list("width", 0.1), SExp.list("type", "default")),
                          SExp.list("layer", "Edge.Cuts")))
    write_layer.save(root, pcb)


def _measured(pcb: Path, check: str, maker: str = "jlcpcb", config: str | None = None) -> tuple[str, dict]:
    got = compare_to_profile(pcb, maker, config_id=config)
    return got["measured_limits"][check], got


@pytest.mark.parametrize(("width", "height", "verdict"), [
    (3.0, 3.0, "ok"), (2.9, 40.0, "outside_fab_limits"), (670.0, 600.0, "ok"), (600.0, 670.0, "ok"),
    (670.1, 600.0, "outside_fab_limits"), (100.0, 601.0, "ok"), (650.0, 601.0, "outside_fab_limits"),
])
def test_board_size_against_the_fab(tmp_path: Path, width: float, height: float, verdict: str) -> None:
    pcb = _project(tmp_path)
    _outline(pcb, width, height)
    found, got = _measured(pcb, "board_size")
    assert found == verdict, got["measured_findings"]
    assert verdict == "ok" or got["meets_fab_floor"] is False


def test_an_outline_that_cannot_be_read_is_not_a_pass(tmp_path: Path) -> None:
    pcb = _project(tmp_path)
    root = write_layer.load(pcb)
    for node in [c for c in root.children if not c.is_atom and c.name.startswith("gr_") and c.find("layer") is not None
                 and str(c.find("layer").values[0]) == "Edge.Cuts"]:
        root.remove(node)
    write_layer.save(root, pcb)
    found, got = _measured(pcb, "board_size")
    assert found == "not_proven" and got["meets_fab_floor"] is not True and got["measured_findings"][0]["check"] == "board_size", got


def test_a_board_that_is_no_file_is_not_a_pass(tmp_path: Path) -> None:
    measured = fab_measure.measure(tmp_path / "none.kicad_pcb", None, JLC)
    assert {v for v, _ in measured.values()} == {"not_proven"}


def test_every_field_said_to_be_measured_has_its_check() -> None:
    said = {detail for how, detail in FIELD_JUDGEMENT.values() if how == "measured"}
    assert said <= set(fab_measure.CHECKS)


def test_the_owner_section_says_a_board_beyond_the_fab_size(tmp_path: Path) -> None:
    pcb = _project(tmp_path)
    _outline(pcb, 700.0, 100.0)
    said = owner_report.pre_order_section(owner_report.fab_entries(pcb, "jlcpcb", owner_report.own_layers))
    assert any("Beyond the limits" in e and "board size" in e for e in said["entries"]), said


# --- holes and vias


def _footprint(pcb: Path, kind: str, *drill: float | str) -> None:
    """A footprint with one pad of ``kind`` and this drill."""
    root = write_layer.load(pcb)
    size = max(float(d) for d in drill if d != "oval") + 1.0
    pad = SExp.list("pad", "" if kind == "np_thru_hole" else "1", kind, "circle", SExp.list("at", 0.0, 0.0),
                    SExp.list("size", size, size), SExp.list("drill", *drill), SExp.list("layers", "*.Cu", "*.Mask"))
    root.append(SExp.list("footprint", "test:hole", SExp.list("layer", "F.Cu"), SExp.list("at", 110.0, 110.0),
                          SExp.list("property", "Reference", "H9"), pad))
    write_layer.save(root, pcb)


@pytest.mark.parametrize(("drill", "verdict"), [((0.5,), "ok"), ((0.49,), "outside_fab_limits"), (("oval", 2.0, 0.49), "outside_fab_limits")])
def test_non_plated_holes_against_the_smallest_drill(tmp_path: Path, drill: tuple, verdict: str) -> None:
    pcb = _project(tmp_path)
    _footprint(pcb, "np_thru_hole", *drill)
    found, got = _measured(pcb, "npth_drill")
    assert found == verdict, got["measured_findings"]


@pytest.mark.parametrize(("drill", "verdict"), [((6.3,), "ok"), ((6.4,), "outside_fab_limits"), (("oval", 4.0, 7.0), "not_proven"),
                                               (("oval", 1.0, 8.0), "ok")])  # issue 914: a plated slot the fab's slot figures cover
def test_the_largest_plated_drill(tmp_path: Path, drill: tuple, verdict: str) -> None:
    pcb = _project(tmp_path)
    _footprint(pcb, "thru_hole", *drill)
    found, got = _measured(pcb, "pth_drill_max")
    assert found == verdict, got["measured_findings"]


def _via(pcb: Path, x: float, *words: str, drill: float = 0.3, layers: tuple = ("F.Cu", "B.Cu")) -> None:
    root = write_layer.load(pcb)
    root.append(SExp.list("via", *words, SExp.list("at", x, 120.0), SExp.list("size", drill + 0.3), SExp.list("drill", drill),
                          SExp.list("layers", *layers), SExp.list("net", "GND")))
    write_layer.save(root, pcb)


# JLCPCB: 0.2 mm edge to edge; holes of 0.3 mm
@pytest.mark.parametrize(("second", "verdict"), [(0.5, "ok"), (0.49, "outside_fab_limits"), (0.0, "ok")])
def test_via_holes_apart(tmp_path: Path, second: float, verdict: str) -> None:
    pcb = _project(tmp_path)
    _via(pcb, 150.0)
    _via(pcb, 150.0 + second)
    found, got = _measured(pcb, "via_hole_to_hole")
    assert found == verdict, got["measured_findings"]


@pytest.mark.parametrize("kind", [("blind",), ("micro",), ("buried",), ()])
def test_a_via_that_does_not_go_through_the_board_is_not_proven(tmp_path: Path, kind: tuple) -> None:
    pcb = _project(tmp_path)
    _via(pcb, 150.0, *kind)
    found, got = _measured(pcb, "via_types")
    assert found == ("not_proven" if kind else "ok"), got["measured_findings"]
    if kind:
        assert kind[0] in got["measured_findings"][0]["detail"] and got["meets_fab_floor"] is not True


# --- solder mask bridge: JLCPCB 0.1 mm


@pytest.mark.parametrize(("strip", "verdict"), [(0.1, "ok"), (0.08, "outside_fab_limits"), (-0.1, "ok")])
def test_the_strip_of_mask_between_two_openings(tmp_path: Path, strip: float, verdict: str) -> None:
    pcb = _project(tmp_path)
    root = write_layer.load(pcb)
    # two 1 mm openings on their own, their edges ``strip`` apart (below 0: they run into each other)
    pads = [SExp.list("pad", str(n), "smd", "rect", SExp.list("at", at, 0.0), SExp.list("size", 1.0, 1.0),
                      SExp.list("layers", "F.Cu", "F.Mask"), SExp.list("solder_mask_margin", 0.0)) for n, at in ((1, 0.0), (2, 1.0 + strip))]
    root.append(SExp.list("footprint", "test:pads", SExp.list("layer", "F.Cu"), SExp.list("at", 200.0, 200.0),
                          SExp.list("property", "Reference", "P9"), *pads))
    write_layer.save(root, pcb)
    found, got = _measured(pcb, "mask_dam")
    assert found == verdict, got["measured_findings"]


# --- review round 1 (ticket 864)


def test_a_board_in_the_old_module_form_is_not_measured_as_clean(tmp_path: Path) -> None:
    pcb = _project(tmp_path)
    root = write_layer.load(pcb)
    root.append(SExp.list("module", "test:old", SExp.list("layer", "F.Cu"), SExp.list("at", 110.0, 110.0)))
    measured = fab_measure.measure(pcb, root, JLC)
    assert {v for v, _ in measured.values()} == {"not_proven"}


def test_the_order_line_names_a_broken_limit(tmp_path: Path) -> None:
    pcb = _project(tmp_path)
    _outline(pcb, 700.0, 100.0)
    item = pre_order_check._fab_limits(pcb, "jlcpcb", lambda: (2, 1.0, None), None)
    order, _, _ = pre_order_check._order({"fab_limits": item}, "PASS")
    assert item["state"] == "findings" and order.startswith("not yet") and "board size" in order, order
    _via(pcb, 150.0, "blind")
    _outline(pcb, 40.0, 30.0)
    item = pre_order_check._fab_limits(pcb, "jlcpcb", lambda: (2, 1.0, None), None)
    order, _, not_known = pre_order_check._order({"fab_limits": item}, "PASS")
    assert item["state"] == "incomplete" and any("via" in n for n in not_known), (order, not_known)


def test_a_limit_the_fab_does_not_publish_is_named_to_the_owner(tmp_path: Path) -> None:
    pcb = _project(tmp_path)
    _copper(pcb, 0.07)
    said = owner_report.pre_order_section(owner_report.fab_entries(pcb, "jlcpcb", owner_report.own_layers))
    assert any("publishes no figure" in e and "solder mask" in e for e in said["not_known"]), said


def test_what_is_not_proven_is_said_to_the_owner_and_keeps_the_floor_from_being_met(tmp_path: Path) -> None:
    pcb = _project(tmp_path)
    _outline(pcb, 40.0, 30.0)
    _via(pcb, 150.0, "blind", drill=0.5)
    said = owner_report.pre_order_section(owner_report.fab_entries(pcb, "jlcpcb", owner_report.own_layers))
    assert any("Not proven" in e and "via kinds" in e for e in said["not_known"]), said
    got = compare_to_profile(pcb, "jlcpcb", board_result=_all_above_floor())
    assert got["below_fab_floor"] == [] and got["meets_fab_floor"] is None, got


def test_the_two_readings_of_the_outline_must_agree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _project(tmp_path)
    _outline(pcb, 40.0, 30.0)
    monkeypatch.setattr(fab_measure, "_plot_centres", lambda _pcb: [(100.0, 100.0), (150.0, 130.0)])
    assert _measured(pcb, "board_size")[0] == "not_proven"


def test_a_second_drill_is_not_passed_over(tmp_path: Path) -> None:
    pcb = _project(tmp_path)
    root = write_layer.load(pcb)
    root.append(SExp.list("via", SExp.list("at", 150.0, 120.0), SExp.list("size", 0.6), SExp.list("drill", 0.3),
                          SExp.list("backdrill", SExp.list("size", 8.0)), SExp.list("layers", "F.Cu", "B.Cu")))
    assert fab_measure.measure(pcb, root, JLC)["pth_drill_max"][0] == "not_proven"


def test_a_small_second_board_piece_is_held_to_the_smallest_size(tmp_path: Path) -> None:
    pcb = _project(tmp_path)
    _outline(pcb, 40.0, 30.0)
    root = write_layer.load(pcb)
    root.append(SExp.list("gr_rect", SExp.list("start", 200.0, 100.0), SExp.list("end", 202.0, 130.0),
                          SExp.list("stroke", SExp.list("width", 0.1), SExp.list("type", "default")),
                          SExp.list("layer", "Edge.Cuts")))
    write_layer.save(root, pcb)
    assert _measured(pcb, "board_size")[0] == "outside_fab_limits"


def test_the_router_refuses_before_routing_for_copper_no_figure_covers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _project(tmp_path)
    _copper(pcb, 0.105)  # 3 oz: JLCPCB has no figures for it
    k = routing.krt_backend
    monkeypatch.setattr(k, "check_availability", lambda: {"status": "complete"})
    monkeypatch.setattr(routing, "_propose_with_kicad_routing_tools", lambda *_a, **_k: {"status": "routed anyway"})
    got = _routing_tools()["propose_route_with_retry"](str(pcb), backend="kicad_routing_tools", escalation="fab",
                                                       manufacturer="jlcpcb")
    assert "nothing routed" in str(got.get("reason")), got


# --- the manager's four points


def test_a_thin_strip_of_mask_is_a_small_point_and_never_not_yet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _project(tmp_path)
    measured = {"mask_dam": ("outside_fab_limits", "1 strip(s): F.Mask at (1.000, 2.000): 0.050 mm")}
    monkeypatch.setattr(fab_measure, "measure", lambda *_a: measured)
    item = pre_order_check._fab_limits(pcb, "jlcpcb", lambda: (2, 1.0, None), None)
    order, less, _ = pre_order_check._order({"fab_limits": item}, "PASS")
    assert not order.startswith("not yet") and any("(1.000, 2.000)" in entry for entry in less), (order, less)
    said = owner_report.pre_order_section(owner_report.fab_entries(pcb, "jlcpcb", owner_report.own_layers))
    assert any("(1.000, 2.000)" in e for e in said["small_or_to_judge"]) and not any("(1.000, 2.000)" in e for e in said["entries"])
    again = owner_report._item_sentences("fab_limits", item, True, owner_report.fab_entries(pcb, "jlcpcb", owner_report.own_layers))
    assert again == [], again


def test_a_blind_via_sends_the_owner_to_the_manufacturer(tmp_path: Path) -> None:
    pcb = _project(tmp_path)
    _via(pcb, 150.0, "blind")
    assert "ask the manufacturer" in fab_measure.measure(pcb, write_layer.load(pcb), JLC)["via_types"][1]


def test_the_proposed_fab_rules_take_the_stated_copper_weight(tmp_path: Path) -> None:
    pcb = _project(tmp_path)
    _copper(pcb, 0.07)
    assert fab_rules.propose_fab_rules(pcb, "jlcpcb")["config_id"] == "2layer_2oz"
    assert fab_rules.check_fab_rules(pcb, "jlcpcb", copper_weight_oz=1.0)["status"] == "error"
    refused = fab_rules.propose_fab_rules(pcb, "jlcpcb", copper_weight_oz=1.0)
    assert refused["status"] == "error" and "below" in refused["reason"], refused


def test_one_plot_serves_every_measured_check_of_a_board(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _project(tmp_path)
    _outline(pcb, 41.0, 31.0)
    calls, real = [], gerber_openings.read_openings

    def counted(*args, **kwargs):
        calls.append(args[1])
        return real(*args, **kwargs)

    monkeypatch.setattr(gerber_openings, "read_openings", counted)
    for _ in range(2):
        assert _measured(pcb, "board_size")[0] == "ok"
    assert calls == [("F.Mask", "B.Mask", "Edge.Cuts")]


def test_a_pad_of_a_type_that_is_not_read_is_not_passed_over(tmp_path: Path) -> None:
    pcb = _project(tmp_path)
    root = write_layer.load(pcb)  # not saved: KiCad loads no such pad, so only the reader is asked
    root.append(SExp.list("footprint", "test:x", SExp.list("pad", "1", "new_kind_of_hole", "circle", SExp.list("drill", 0.2))))
    measured = fab_measure.measure(pcb, root, JLC)
    assert (measured["npth_drill"][0], measured["pth_drill_max"][0]) == ("not_proven", "not_proven")


def test_an_unpublished_limit_is_not_known_in_the_pre_order_answer_and_said_once(tmp_path: Path) -> None:
    pcb = _project(tmp_path)
    _copper(pcb, 0.07)
    item = pre_order_check._fab_limits(pcb, "jlcpcb", lambda: (2, 2.0, None), None)
    _, _, not_known = pre_order_check._order({"fab_limits": item}, "PASS")
    assert any("publishes no figure" in entry for entry in not_known), not_known
    assert owner_report._item_sentences("fab_limits", item, True, owner_report.fab_entries(pcb, "jlcpcb", owner_report.own_layers)) == []
    assert owner_report._item_sentences("fab_limits", item, True, [])


# --- review round 3


def test_the_fab_rule_answers_say_which_copper_weight_they_took(tmp_path: Path) -> None:
    pcb = _project(tmp_path)
    _copper(pcb, 0.07)
    for answer in (fab_rules.propose_fab_rules(pcb, "jlcpcb"), fab_rules.check_fab_rules(pcb, "jlcpcb")):
        assert "2 oz" in answer.get("copper_weight_basis", ""), answer


@pytest.mark.parametrize("changed", ["project", "board", "name", "during"])
def test_a_plot_is_not_reused_for_other_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: str) -> None:
    pcb = _project(tmp_path)
    calls = []

    def plot(path: Path, layers: tuple, centres: list) -> dict:
        calls.append(path)
        if changed == "during" and len(calls) == 1:
            _outline(pcb, 51.0, 33.0)  # written while it is plotted
        return dict.fromkeys(layers)

    monkeypatch.setattr(gerber_openings, "read_openings", plot)
    monkeypatch.setattr(fab_measure, "_PLOTS", {})
    fab_measure._plots(pcb)
    if changed == "during":
        assert not fab_measure._PLOTS
        return
    if changed == "project":
        _set_project(pcb, lambda d: d.setdefault("text_variables", {}).update(W="1"))
    elif changed == "board":
        _outline(pcb, 52.0, 34.0)
    elif changed == "name":
        other = pcb.with_name("other.kicad_pcb")
        shutil.copy(pcb, other)
        shutil.copy(pcb.with_suffix(".kicad_pro"), other.with_suffix(".kicad_pro"))
        pcb = other
    fab_measure._plots(pcb)
    assert len(calls) == 2
