"""The router's net selection and its figures (issue 931). Boards are built from ``verify_pass_base`` through the
write layer."""

from __future__ import annotations

from collections import Counter
from pathlib import Path


import pytest
from kicad_tools.sexp import parse_string

from boardproof import board_rules, route_selection, write_layer
from boardproof.routers import kicad_routing_tools as krt
from boardproof.toolsets import routing
from tests.test_drc_net_differences_927 import _board, _pad_on_via
from tests.test_route_drc_refill_917 import ACROSS, _board as _zone_board, _propose, _stub_router, _tools


def test_short_count_includes_a_net_difference(tmp_path: Path) -> None:
    counts = routing._drc_of_board(_pad_on_via(tmp_path))
    assert counts["net_comparison"]["net_differences"] == 1
    assert counts["short_count"] == 1, counts
    assert "file net differs" in counts["short_count_includes"]


def test_short_count_without_a_comparison_is_not_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = routing._refilled_report

    def not_compared(path: Path) -> dict:
        return {**real(path), "net_comparison": {"status": "not_compared", "reason": "no save"}}

    monkeypatch.setattr(routing, "_refilled_report", not_compared)
    counts = routing._drc_of_board(_board(tmp_path))
    assert counts["short_count"] is None, counts


def test_an_unknown_short_count_ranks_behind_any_number() -> None:
    known = {"short_count": 50, "unconnected_count": 9, "violation_count": 9}
    unknown = {"short_count": None, "unconnected_count": 0, "violation_count": 0}
    assert routing._route_score(known) < routing._route_score(unknown)


# --- the net selection (points 1 and 2): zone_obstacle has a GND pour that misses J1 pad 2 -------------

GND = {"start": [5.0, 11.27], "end": [13.0, 11.27], "width_mm": 0.25, "layer": "F.Cu", "net": "GND"}  # J1 pad 2 into the pour


def _routed_by_stub(monkeypatch: pytest.MonkeyPatch, *specs: dict) -> dict:
    """``_stub_router`` of the 917 tests, and what the router was told."""
    _stub_router(monkeypatch, list(specs))
    told: dict = {}
    monkeypatch.setattr(krt, "run_kicad_routing_tools",
                        lambda *_a, **k: told.update(k) or {"exit_code": 0, "elapsed_s": 0, "log": {}})
    return told


def _nets_of(result: dict) -> list[str]:
    return sorted(s["net"] for s in routing._PENDING_ROUTES[result["revision_token"]][0]["trace_specs"])


def _joined(tmp_path: Path) -> Path:
    pcb = _zone_board(tmp_path)
    routing._apply_specs(pcb, [GND], [])
    return pcb


def test_a_pour_that_misses_a_pad_is_routed_and_the_pad_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    told = _routed_by_stub(monkeypatch, GND)
    result = _propose(_zone_board(tmp_path))
    selection = result["net_selection"]
    assert "left_to_pour" not in selection, selection
    (row,) = selection["routed_although_poured"]
    assert row["net"] == "GND" and "pad 2 [GND] of J1" in row["open_at"][0], row
    assert _nets_of(result) == ["GND"] and told["nets"] == ("*",)


def test_a_net_its_pour_joins_is_left_to_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    other = {**GND, "start": [5.0, 14.0], "end": [6.0, 14.0]}
    told = _routed_by_stub(monkeypatch, other, *ACROSS)
    result = _propose(_joined(tmp_path))
    assert result["net_selection"]["left_to_pour"] == ["GND"], result
    assert "route_poured_nets=True" in result["net_selection"]["left_to_pour_note"]
    assert _nets_of(result) == ["LED_ANODE"] * 3
    assert result["attempts"][0]["copper_of_left_out_nets_not_applied"] == 1
    assert told["nets"] == ("LED_ANODE", "VCC")


@pytest.mark.parametrize("asked", [{"route_poured_nets": True}, {"nets": ["GND", "LED_ANODE"]}])
def test_a_poured_net_can_be_routed_all_the_same(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, asked: dict) -> None:
    other = {**GND, "start": [5.0, 14.0], "end": [6.0, 14.0]}
    _routed_by_stub(monkeypatch, other)
    result = _propose(_joined(tmp_path), **asked)
    assert "left_to_pour" not in result["net_selection"] and _nets_of(result) == ["GND"], result


def test_skip_nets_and_nets_leave_copper_and_failures_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    told = _routed_by_stub(monkeypatch, GND, *ACROSS)
    pcb = _zone_board(tmp_path)
    result = _propose(pcb, skip_nets=["GND", "VCC"])
    assert result["net_selection"]["left_out_by_skip_nets"] == ["GND", "VCC"], result
    assert told["nets"] == ("LED_ANODE",) and _nets_of(result) == ["LED_ANODE"] * 3
    attempt = result["attempts"][0]
    assert attempt["score"]["unconnected"] == 0 and attempt["drc_summary"]["unconnected_count"] == 2, attempt
    assert [u["net"] for u in attempt["diagnosis"]["unrouted_nets"]] == [], attempt
    assert "Left out and still open" in result["warning"] and "stay open with this route" not in result["warning"]
    only = _propose(pcb, nets=["GND"])
    assert only["net_selection"]["left_out_not_in_nets"] == ["LED_ANODE", "VCC"] and _nets_of(only) == ["GND"], only


@pytest.mark.parametrize(("asked", "said"), [
    ({"skip_nets": ["NOPE"]}, "unknown net name(s) 'NOPE'"), ({"nets": ["gnd"]}, "'gnd'"),
    ({"nets": ["GND"], "skip_nets": ["VCC"]}, "not both"), ({"nets": []}, "empty"),
    ({"skip_nets": ["GND", "VCC", "LED_ANODE"]}, "every net")])
def test_a_selection_that_does_not_fit_the_board_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, asked: dict, said: str
) -> None:
    _stub_router(monkeypatch, [GND])
    result = _propose(_zone_board(tmp_path), **asked)
    assert result["status"] == "incomplete" and said in result["reason"] and "revision_token" not in result, result


def _open(net: str, other: str = "Pad 1") -> dict:
    return {"items": [{"description": f"{other} [{net}] of X"}, {"description": f"Pad 2 [{net}] of Y"}]}


def test_a_pour_whose_reach_is_not_known_is_refused(tmp_path: Path) -> None:
    root = write_layer.load(_zone_board(tmp_path))
    cut = {"unconnected_items": [_open("VCC")] * 499}
    unnamed = {"unconnected_items": [{"items": [{"description": "something"}]}]}
    for before, why in ((cut, "cut its list"), (unnamed, "name no net")):
        with pytest.raises(route_selection.Refused, match=why):
            route_selection.select(root, before, None, None, False)
        assert route_selection.select(root, before, None, ["GND"], False).left_out == {"GND"}
        assert "GND" in route_selection.select(root, before, None, None, True).routed


def test_a_pour_the_route_cuts_counts_and_is_said() -> None:
    selection = route_selection.Selection(left_out=frozenset({"GND", "SIG"}), open_before=Counter({"SIG": 2}))
    after = {"unconnected_count": 3, "open_links_by_net": {"GND": 1, "SIG": 2}, "open_nets": ["GND", "SIG"],
             "open_nets_complete": True}
    assert selection.counted_open(after)["unconnected_count"] == 1
    assert selection.counted_open(after)["open_nets"] == ["GND"]
    assert "OPENS connections of left-out net(s) GND" in selection.note(after)
    assert "not counted as the router's failures: SIG. " in selection.note(after)
    unnamed_pins = route_selection.Selection(left_out=frozenset({"GND", "unconnected-(U1-Pad1)"}), before_complete=False)
    assert "GND" in unnamed_pins.note(after) and "unconnected-(" not in unnamed_pins.note(after)
    assert selection.counted_open({**after, "open_nets_complete": False})["unconnected_count"] == 3


def test_freerouting_copper_on_a_left_out_net_is_not_applied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _zone_board(tmp_path)
    keys = [("segment", (1.0,), 0.25, "F.Cu", s["net"]) for s in (GND, ACROSS[0])]
    applied: dict = {}
    monkeypatch.setattr(routing, "_freerouting_problem", lambda *_a: None)
    monkeypatch.setattr(routing, "export_dsn_with_kicad", lambda *_a, **_k: {"exporter": "x", "snapshot_pcb": pcb})
    monkeypatch.setattr(routing, "_freerouting_attempt", lambda *_a, **_k: {
        "trace_specs": [GND, ACROSS[0]], "via_specs": [], "expected_copper": keys, "import": {},
        "freerouting_log": {}, "lost_copper": []})
    monkeypatch.setattr(routing, "_apply_specs",
                        lambda _p, traces, _v, **k: applied.update(traces=traces, expected=k["expected_copper"]))
    result = _tools()["propose_route_with_retry"](str(pcb), max_attempts=1, skip_nets=["GND"],
                                                  acknowledge_unmodeled_zone_risk=True)
    assert result["status"] == "pending_confirmation", result
    assert applied == {"traces": [ACROSS[0]], "expected": keys[1:]}
    assert result["trace_count"] == 1 and result["net_selection"]["left_out_by_skip_nets"] == ["GND"]


# --- point 4: a wider net class, finished copper on the board, the real router (covered by issue 916) ----

@pytest.mark.needs_krt
def test_the_router_keeps_a_wide_class_beside_finished_copper(tmp_path: Path) -> None:
    pcb = _zone_board(tmp_path)
    routing._apply_specs(pcb, [GND, {**ACROSS[0], "width_mm": 1.0}], [])
    project = pcb.with_suffix(".kicad_pro")
    data = board_rules._read_project(project)
    data["board"]["design_settings"]["rules"].pop("min_track_width", None)  # the case of issue 916
    default = data["net_settings"]["classes"][0]
    data["net_settings"]["classes"] += [{**default, "name": n, "track_width": w, "priority": 0}
                                        for n, w in (("Power", 1.0), ("Wider", 2.0))]
    data["net_settings"]["netclass_patterns"] = [{"netclass": "Power", "pattern": "LED_ANODE"},
                                                 {"netclass": "Wider", "pattern": "NO_SUCH_NET"}]
    board_rules._write_project(project, data)
    result = _propose(pcb)
    widths = {(s["net"], s["width_mm"]) for s in routing._PENDING_ROUTES[result["revision_token"]][0]["trace_specs"]}
    assert {w for n, w in widths if n == "LED_ANODE"} == {1.0}, result
    assert result["narrower_than_required"] == [] and result["router_flags"] == [], result


def test_an_incomplete_list_before_the_route_claims_nothing_about_left_out_nets(tmp_path: Path) -> None:
    root = write_layer.load(_zone_board(tmp_path))
    cut = {"unconnected_items": [_open("VCC")] * 449 + [_open("LED_ANODE")] * 50}
    unnamed = {"unconnected_items": [{"items": [{"description": "something"}]}]}
    after = {"unconnected_count": 151, "open_links_by_net": {"LED_ANODE": 150, "VCC": 1}, "open_nets": ["LED_ANODE", "VCC"],
             "open_nets_complete": True}
    for before in (cut, unnamed):
        selection = route_selection.select(root, before, None, ["LED_ANODE", "GND"], False)
        note = selection.note(after)
        assert "OPENS" not in note and "not known whether" in note and "LED_ANODE" in note, note
        counted = selection.counted_open(after)
        assert (counted["unconnected_count"], counted["open_nets"]) == (1, ["VCC"]), counted


def test_a_cut_list_after_the_route_is_said_for_left_out_nets() -> None:
    selection = route_selection.Selection(left_out=frozenset({"GND"}))
    assert "not known whether" in selection.note({"open_links_by_net": {}, "open_nets_complete": False})
    assert "not known" not in selection.note({"open_links_by_net": {}, "open_nets_complete": True})


def test_open_connections_from_a_cut_list_are_marked_as_at_least(tmp_path: Path) -> None:
    root = write_layer.load(_zone_board(tmp_path))
    before = {"unconnected_items": [_open("GND")] * 499}
    (row,) = route_selection.select(root, before, None, None, False).report["routed_although_poured"]
    assert row["at_least"] is True, row


def test_a_teardrop_is_no_pour(tmp_path: Path) -> None:
    root = write_layer.load(_zone_board(tmp_path))
    assert route_selection.poured_nets(root) == {"GND"}
    (zone,) = [c for c in root.children if not c.is_atom and c.name == "zone"]
    zone.add(parse_string("(attr (teardrop (type padvia)))"))
    assert route_selection.poured_nets(root) == set()


@pytest.mark.parametrize("name", ["D[0]", "-12V", "!RESET", "A*", "SIG ", "a\\b"])
def test_a_name_the_router_would_not_read_as_itself_is_not_handed_to_it(name: str) -> None:
    selection = route_selection.Selection(left_out=frozenset({"GND"}), routed=("VCC", name))
    assert selection.router_nets() == ("*",)


def test_only_unconnected_pins_left_out_gets_no_sentence_with_an_empty_list() -> None:
    selection = route_selection.Selection(left_out=frozenset({"unconnected-(U1-Pad1)"}), before_complete=False)
    assert selection.note({}) == ""
