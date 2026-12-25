"""propose_add_or_merge_zones (GitHub issue 634), applied by confirm_zone_outline_edits, on simple_led with zones added through
kicad_tools. The expected values are the raw tokens of the reloaded file and what kicad-cli's refill and DRC give."""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import SExp

from boardproof import write_layer, zone_add_merge as am, zone_outline_edit as zo
from boardproof import verify_board as gate
from tests.test_zone_outline_edit import A, B, LEFT, RIGHT, VCC, _board, _drc_once, _fill_once, _two, _zone

C = "00000000-0000-4000-8000-0000000000c1"
GIVEN = {"clearance": 0.4, "min_width": 0.2, "pad_connection": "solid", "thermal_gap": 0.35, "thermal_bridge_width": 0.45}
NEXT = (147, 79, 149, 90)  # shares an edge with LEFT


def _outline(box: tuple) -> list:
    x1, y1, x2, y2 = box
    return [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]


def _new(box: tuple = (148, 80, 156, 90), **kw) -> dict:
    return {"name": "new", "net": "GND", "layers": ["B.Cu"], "outline": _outline(box), "priority": 2, **GIVEN, **kw}


def _propose(pcb: Path, **kw) -> dict:
    return am.propose_add_or_merge_zones(pcb, output_dir=pcb.parent.parent / "out", **kw)


def _refused(pcb: Path, *reasons: str, **kw) -> None:
    before = pcb.read_bytes()
    result = _propose(pcb, **kw)
    assert result["status"] == "refused" and result["revision_token"] is None, result
    for reason in reasons:
        assert reason in result["reason"], result["reason"]
    assert pcb.read_bytes() == before


def _confirm(pcb: Path, found: dict, **seams) -> dict:
    assert found["status"] == "proposed", found
    return zo.confirm_zone_outline_edits(pcb, found["revision_token"], **{"fill": _fill_once, "drc": _drc_once, **seams})


def _nodes(pcb: str | Path) -> dict:
    return gate._zone_nodes(write_layer.load(pcb))


def _tokens(node: SExp, *names: str) -> list[str]:
    return [write_layer.serialise(c, compact=True) for c in node.children if not c.is_atom and c.name in names]


# ------------------------------------------------------------------------------------------- add


@pytest.mark.parametrize("kicad10", [False, True])
def test_a_zone_is_added_over_one_of_another_net_and_the_lost_fill_is_reported(tmp_path: Path, kicad10: bool) -> None:
    pcb = _two(tmp_path, kicad10=kicad10)
    source = pcb.read_bytes()
    found = _propose(pcb, add=[_new()])
    [row] = found["zones"]
    assert "node" not in row and row["settings"] == GIVEN and row["overlaps_same_net"] == []
    [over] = row["overlaps_other_nets"]
    assert over == {"uuid": B, "name": "right", "net": "VCC", "layers": ["B.Cu"], "overlap_mm2": 60.0, "priority": 0, "priority_here": 2,
                    "gives_way": "the other zone"}
    done = _confirm(pcb, found)
    assert done["status"] == "edited" and pcb.read_bytes() == source, done
    node = _nodes(done["output_pcb"])[row["uuid"]]
    net = ['(net "GND")'] if kicad10 else ["(net 3)", '(net_name "GND")']
    assert _tokens(node, "net", "net_name", "layer", "name", "priority", "connect_pads", "min_thickness", "polygon") == [
        *net, '(layer "B.Cu")', '(name "new")', "(priority 2)", "(connect_pads yes (clearance 0.4))", "(min_thickness 0.2)",
        "(polygon (pts (xy 148 80) (xy 156 80) (xy 156 90) (xy 148 90)))"]
    [zone] = done["zones"]
    assert zone["action"] == "added" and zone["fill_area_mm2"]["B.Cu"]["before"] == 0 and 60 < zone["fill_area_mm2"]["B.Cu"]["after"] < 80
    [lost] = done["other_zones_changed"]["items"]
    fill = lost["fill_area_mm2"]
    assert lost["uuid"] == B and lost["fill_lost_mm2"] == round(fill["before"] - fill["after"], 4) and 60 < lost["fill_lost_mm2"] < 70


def test_settings_are_copied_from_a_named_zone_and_a_given_one_wins(tmp_path: Path) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT, name="left", fill="(smoothing fillet) (radius 0.5)"))
    spec = {k: v for k, v in _new(name="copy", layers=["F.Cu", "B.Cu"], settings_from="left", clearance=0.6).items() if k not in GIVEN or k == "clearance"}
    [row] = _propose(pcb, add=[spec])["zones"]
    assert row["settings_from"] == A and row["other_fill_settings"] == "(smoothing fillet) (radius 0.5)"
    assert row["settings"] == {"clearance": 0.6, "min_width": 0.25, "pad_connection": "thermal", "thermal_gap": 0.3, "thermal_bridge_width": 0.5}


def test_the_first_zone_of_a_board_can_be_added_on_both_layers(tmp_path: Path) -> None:
    pcb = _board(tmp_path)
    done = _confirm(pcb, _propose(pcb, add=[_new((137, 79, 160, 96), layers=["B.Cu", "F.Cu"])]))
    assert done["status"] == "edited", done
    assert set(done["zones"][0]["fill_area_mm2"]) == {"F.Cu", "B.Cu"} and done["islands"]["before"]["count"] == 0
    assert done["unconnected_changed"] == {"GND": {"before": 1, "after": 0}}


@pytest.mark.parametrize(("change", "reason"), [
    ({"priority": 0}, "same priority 0"),
    ({"outline": _outline((160, 80, 170, 90))}, "leaves the board outline"),
    ({"outline": [[148, 80], [156, 90], [156, 80], [148, 90]]}, "crosses itself"),
    ({"net": "GDN"}, "no net 'GDN' (did you mean 'GND'?)"),
    ({"layers": ["In1.Cu"]}, "not In1.Cu"),
    ({"name": "left"}, "already has a zone named 'left'"),
    ({"name": "a\nb"}, "printable"),
    ({"settings_from": "nobody"}, "0 copper zones have the uuid or name 'nobody'"),
    ({"thermal_bridge_width": 0.1}, "below min_width"),
    ({"min_width": 0.01}, "at least 0.025"),
    ({"clearance": -0.1}, "must not be negative"),
    ({"priority": 10001}, "at most 10000"),
    ({"clearance": 501}, "clearance must be at most 500 mm"),
    ({"thermal_gap": 3000, "thermal_bridge_width": 3000}, "thermal_gap, thermal_bridge_width must be at most 500 mm"),
    ({"layers": ["B.Cu", "B.Cu"]}, "different copper layers"),
    ({"name": "end "}, "without a space at either end"),
    ({"outline": _outline((140, 80, 146, 90)), "priority": 0}, "of its own net, which has the same priority 0"),
    ({"outline": _outline(NEXT), "priority": 0}, "overlaps or touches zone"),
    ({"widht": 1}, "unknown key 'widht'"),
])
def test_a_new_zone_that_cannot_be_right_is_refused(tmp_path: Path, change: dict, reason: str) -> None:
    _refused(_two(tmp_path), reason, add=[_new(**change)])


def test_a_setting_neither_given_nor_copied_is_named(tmp_path: Path) -> None:
    spec = {k: v for k, v in _new().items() if k not in ("clearance", "thermal_gap")}
    del spec["name"]
    _refused(_two(tmp_path), "lacks the required key 'name'", "add[0] does not give clearance, thermal_gap", f"settings_from, which can be {A} (left, net GND), {B} (right, net VCC)", add=[spec])
    _refused(_board(tmp_path / "2"), "give the values (the board has no zone they can all be copied from)", add=[spec])


def test_new_zones_without_fill_or_connection_are_named(tmp_path: Path) -> None:
    """An outline narrower than min_width gets no fill; fill that touches nothing of its net stays as an island."""
    pcb = _board(tmp_path, _zone(A, (137, 79, 143, 96), name="left", fill="(island_removal_mode 1)"))
    kept = _new((148, 90, 153, 95), name="kept", settings_from="left")
    done = _confirm(pcb, _propose(pcb, add=[_new((148, 80, 148.15, 85), name="empty"), kept, _new((152, 86, 158, 89), name="joined")]))
    assert done["status"] == "edited", done
    assert [(z["name"], z["connected"]["pads"], z["connected"]["layers_without_fill"]) for z in done["zones"]] == [("empty", 0, ["B.Cu"]), ("kept", 0, []), ("joined", 1, [])]
    assert [(z["name"], z["reason"]) for z in done["new_zones_to_check"]] == [
        ("empty", "it has no fill on any of its layers"), ("kept", "its fill touches no pad and no via of its net")]


def test_a_source_with_a_setting_that_is_not_copied_is_refused(tmp_path: Path) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT, name="left", extra='(property (layer "B.Cu") (hatch_position (xy 1 1)))'))
    _refused(pcb, "does not copy: property", add=[_new(settings_from="left")])


def test_two_new_zones_of_one_call_are_checked_against_each_other(tmp_path: Path) -> None:
    _refused(_board(tmp_path), "same priority 2", add=[_new(), _new((150, 82, 158, 92), name="n2", net="VCC")])


def test_nothing_asked_for_is_refused(tmp_path: Path) -> None:
    _refused(_board(tmp_path), "give 1 to 100 entries")


# ------------------------------------------------------------------------------------------- merge


def test_two_zones_that_share_an_edge_become_one(tmp_path: Path) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT, name="gnd"), _zone(C, NEXT, name="gnd"), _zone(B, RIGHT, VCC, name="right"))
    found = _propose(pcb, merge=[{"zones": [A, C]}])
    [row] = found["zones"]
    assert row["uuid"] == A and row["absorbs"] == [C] and row["settings_that_differed"] == {}
    assert row["outline_area_mm2"] == {"before": 170.0, "after": 192.0}
    done = _confirm(pcb, found)
    assert done["status"] == "edited", done
    nodes = _nodes(done["output_pcb"])
    assert set(nodes) == {A, B}
    corners = {tuple(p.values) for p in nodes[A].find("polygon").find("pts").find_all("xy")}
    assert {(149, 79), (149, 90), (147, 90), (147, 96), (137, 96), (137, 79)} <= corners
    fill = done["zones"][0]["fill_area_mm2"]["B.Cu"]
    assert min(fill["after"], fill["before"]) > 175  # both parts count before
    assert all(z["fill_lost_mm2"] == 0 for z in done["other_zones_changed"]["items"]), done


def test_settings_that_differ_refuse_the_merge_until_one_zone_counts(tmp_path: Path) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT, name="left"), _zone(C, NEXT, name="tab", extra="(priority 3)", fill="(smoothing fillet)").replace("(clearance 0.3)", "(clearance 0.5)"))
    _refused(pcb, "say in settings_from", f"name ({A}: 'left', {C}: 'tab')", f"priority ({A}: 0, {C}: 3)", f"clearance ({A}: 0.3, {C}: 0.5)",
             "other fill settings", merge=[{"zones": [A, C]}])
    [row] = _propose(pcb, merge=[{"zones": [A, C], "settings_from": C}])["zones"]
    assert row["uuid"] == C and row["absorbs"] == [A] and row["priority"] == 3 and set(row["settings_that_differed"]) == {"name", "priority", "clearance", "other fill settings"}


@pytest.mark.parametrize(("other", "reason"), [
    (_zone(C, (148, 79, 149, 90)), "do not all overlap or share an edge"),
    (_zone(C, (147, 96, 149, 97)), "do not all overlap or share an edge"),  # one common corner
    (_zone(C, NEXT, VCC), "different nets"),
    (_zone(C, NEXT, layer='(layer "F.Cu")'), "different layers"),
    (_zone(C, NEXT, layer='(layers "B.Cu" "B.Mask")'), f"{A} on B.Cu, {C} on B.Cu, B.Mask"),
    (_zone(C, NEXT, polygon="(polygon (pts (xy 146 80) (xy 149 90) (xy 149 80) (xy 146 90)))"), "crosses itself"),
    (_zone(C, NEXT, extra="(locked yes)"), "it is locked"),
    (_zone(C, NEXT, polygon="(polygon (pts (xy 147 79) (arc (start 149 79) (mid 150 84) (end 149 90)) (xy 147 90)))"), "has an arc"),
    (_zone(C, NEXT, polygon="(polygon (pts (xy 146 80) (xy 149 80) (xy 149 95) (xy 146 95) (xy 146 94) (xy 148 94) (xy 148 81) (xy 146 81)))"), "would have a hole"),
])
def test_zones_that_do_not_make_one_are_refused(tmp_path: Path, other: str, reason: str) -> None:
    _refused(_board(tmp_path, _zone(A, LEFT), other), reason, merge=[{"zones": [A, C]}])


def test_a_zone_in_a_group_is_not_merged(tmp_path: Path) -> None:
    group = f'(group "g" (uuid "00000000-0000-4000-8000-0000000000d1") (members "{C}"))'
    _refused(_board(tmp_path, _zone(A, LEFT), _zone(C, NEXT), extra=(group,)), "is in a group", merge=[{"zones": [A, C]}])


def test_the_uuids_of_a_merge_are_checked(tmp_path: Path) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT), _zone(C, NEXT))
    _refused(pcb, "merge[0]: zones must name at least two", "merge[1]: settings_from must be one of", merge=[{"zones": [A, A]}, {"zones": [A, C], "settings_from": B}])
    _refused(pcb, "more than one merge", merge=[{"zones": [A, C]}, {"zones": [C, A]}])


def test_a_joined_outline_meets_no_zone_of_equal_priority(tmp_path: Path) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT, extra="(priority 1)"), _zone(C, (147, 79, 151, 90)), _zone(B, RIGHT, VCC, extra="(priority 1)"))
    _refused(pcb, "same priority 1", merge=[{"zones": [A, C], "settings_from": A}])
    [row] = _propose(pcb, merge=[{"zones": [A, C], "settings_from": C}])["zones"]
    assert [(o["uuid"], o["gives_way"]) for o in row["overlaps_other_nets"]] == [(B, "this zone")]


def test_a_merge_with_a_mask_opening_is_refused_from_either_side(tmp_path: Path) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT, layer='(layers "B.Cu" "B.Mask")'), _zone(C, NEXT))
    _refused(pcb, "different layers", merge=[{"zones": [A, C]}])
    _refused(pcb, "different layers", merge=[{"zones": [C, A]}])


# ------------------------------------------------------------------------------------------- what the proposal reads


KEEPOUT = ('(zone (net 0) (net_name "") (layer "B.Cu") (uuid "00000000-0000-4000-8000-0000000000e1") (name "k") (hatch edge 0.5) (connect_pads (clearance 0)) '
           "(min_thickness 0.25) (keepout (tracks allowed) (vias allowed) (pads allowed) (copperpour not_allowed) (footprints allowed)) "
           "(fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon (pts (xy 150 82) (xy 152 82) (xy 152 84) (xy 150 84))))")


def test_a_rule_area_is_neither_an_overlap_nor_a_source(tmp_path: Path) -> None:
    pcb = _board(tmp_path, KEEPOUT)
    [row] = _propose(pcb, add=[_new()])["zones"]
    assert row["overlaps_other_nets"] == [] and row["overlaps_same_net"] == []
    _refused(pcb, "0 copper zones have the uuid or name 'k'", add=[_new(settings_from="k")])


def test_an_absorbed_zone_is_no_overlap(tmp_path: Path) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT), _zone(C, (146, 79, 149, 90)))
    assert _propose(pcb, merge=[{"zones": [A, C]}])["zones"][0]["overlaps_same_net"] == []


def test_a_name_two_zones_have_is_no_source(tmp_path: Path) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT, name="x"), _zone(B, RIGHT, VCC, name="x"))
    _refused(pcb, "2 copper zones have the uuid or name 'x'", add=[_new(settings_from="x")])


def test_a_source_that_does_not_state_a_setting_is_refused(tmp_path: Path) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT, name="left").replace("(thermal_gap 0.3)", ""))
    spec = {k: v for k, v in _new(settings_from="left").items() if k not in GIVEN}
    _refused(pcb, "does not state thermal_gap: give the values (the board has no zone they can all be copied from)", add=[spec])


def test_a_zone_that_cannot_be_copied_whole_is_not_offered(tmp_path: Path) -> None:
    """It states all five settings, so the reason must not say that none does."""
    pcb = _board(tmp_path, _zone(A, LEFT, name="left", extra='(property (layer "B.Cu") (hatch_position (xy 1 1)))'))
    _refused(pcb, "no zone they can all be copied from", add=[{k: v for k, v in _new().items() if k != "clearance"}])


def test_zones_of_one_net_on_two_layers_may_have_equal_priority(tmp_path: Path) -> None:
    assert _propose(_two(tmp_path), add=[_new(LEFT, layers=["F.Cu"], priority=0)])["status"] == "proposed"


def test_near_an_arc_of_its_own_net_the_reason_says_near(tmp_path: Path) -> None:
    arc = "(polygon (pts (xy 137 79) (arc (start 147 79) (mid 150 84) (end 147 89)) (xy 137 89)))"
    _refused(_board(tmp_path, _zone(A, LEFT, polygon=arc)), "overlaps or touches or comes within 0.01 mm of zone", add=[_new((150.002, 80, 156, 90), priority=0)])


def test_a_merge_that_newly_meets_its_own_net_with_equal_priority_is_refused(tmp_path: Path) -> None:
    """D overlaps A alone, and only the priority taken over from C makes the two equal."""
    pcb = _board(tmp_path, _zone(A, LEFT), _zone(C, NEXT, extra="(priority 1)"), _zone(D, (138, 90, 146, 97), extra="(priority 1)"))
    _refused(pcb, "the joined outline of zone", "same priority 1", merge=[{"zones": [A, C], "settings_from": C}])
    assert _propose(pcb, merge=[{"zones": [A, C], "settings_from": A}])["status"] == "proposed"


def test_two_merges_side_by_side_keep_the_contact_they_had(tmp_path: Path) -> None:
    pcb = _board(tmp_path, _zone(A, (137, 79, 143, 86)), _zone(C, (143, 79, 147, 86)), _zone(B, (147, 79, 151, 86)), _zone(D, (151, 79, 156, 86)))
    for second in ([B, D], [D, B]):
        assert _propose(pcb, merge=[{"zones": [A, C]}, {"zones": second}])["status"] == "proposed"


def test_a_board_with_teardrops_is_refused(tmp_path: Path) -> None:
    _refused(_board(tmp_path, _zone(A, LEFT, extra="(attr (teardrop (type padvia)))")), "teardrop zone(s)", add=[_new(settings_from=A)])


def test_a_teardrop_is_no_source() -> None:
    with pytest.raises(zo._Refusal, match="0 copper zones"):
        am._source([{"node": object(), "keepout": False, "teardrop": True, "uuid": A, "name": ""}], A)


def test_an_unknown_pad_connection_is_refused() -> None:
    node = write_layer.parse_string(_zone(A, LEFT).replace("(connect_pads ", "(connect_pads sometimes "))
    with pytest.raises(zo._Refusal, match="does not know: sometimes"):
        am._settings(node)


def test_a_new_zone_off_the_board_has_no_present_outline(tmp_path: Path) -> None:
    assert "present outline" not in _propose(_board(tmp_path), add=[_new((160, 80, 170, 90))])["reason"]


# ------------------------------------------------------------------------------------------- findings and connections


D = "00000000-0000-4000-8000-0000000000f1"


def test_a_finding_the_absorbed_zone_had_is_not_new(tmp_path: Path) -> None:
    """C and D of one net overlap with equal priority: KiCad's zones_intersect stays, now on the zone C is merged into."""
    pcb = _board(tmp_path, _zone(A, (137, 79, 143, 86)), _zone(C, (143, 79, 148, 86)), _zone(D, (147, 79, 152, 86)))
    before = [{i["uuid"] for i in v["items"]} for v in _drc_once(pcb)["violations"] if v["type"] == "zones_intersect" and v["severity"] == "error"]
    assert {C, D} in before and {A, D} not in before and {A, C} in before  # A and C only share an edge
    done = _confirm(pcb, _propose(pcb, merge=[{"zones": [A, C]}]))
    assert done["status"] == "edited", done


def test_one_old_finding_of_an_absorbed_zone_excuses_one() -> None:
    def run(*uuids: str) -> dict:
        items = [[{"description": u, "pos": {"x": 0.0, "y": 0.0}}, {"description": "pad", "pos": {"x": 0.0, "y": 0.0}}] for u in uuids]
        found = [{"type": "clearance", "severity": "error", "description": "", "items": i} for i in items]
        return {"status": "complete", "severity_all": True, "all_track_errors": True, "unconnected_items": [],
                "violations": [f | {"reported": f} for f in found], "design_rules": {"status": "complete", "project_file": "p", "rules_digest": "d"}}

    old = zo._as_merged(run(C), [{"uuid": A, "absorbs": [C]}])
    assert zo.drc_compare.new_findings(old, run(A), "b") == []
    assert len(zo.drc_compare.new_findings(old, run(A, A), "b")) == 1
    assert len(zo.drc_compare.new_findings(old, run(B), "b")) == 1


def test_what_a_new_zone_touches_is_counted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fill on one of two layers, a via, and a pad known only by a box round its copper."""
    via = '(via (at 150 82) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 3) (uuid "00000000-0000-4000-8000-0000000000f2"))'
    fill = f'(filled_polygon (layer "B.Cu") (pts {" ".join(f"(xy {x} {y})" for x, y in _outline((148, 80, 156, 90)))}))'
    pcb = _board(tmp_path, _zone(D, (148, 80, 156, 90), layer='(layers "F.Cu" "B.Cu")')[:-1] + fill + ")", extra=(via,))
    plan = [{"node": "", "uuid": D, "net": "GND", "name": "n", "layers": ["F.Cu", "B.Cu"]}]
    [found] = zo._new_zone_links(pcb, plan).values()
    assert found == {"pads": 1, "vias": 1, "unclear_pads": [], "layers_without_fill": ["F.Cu"]}
    assert zo._to_check(plan[0], found) == "it has no fill on F.Cu"
    real = zo.changed_copper._read_items

    def boxed(root, notes):
        items, named, layers = real(root, notes)
        for item in items.values():
            item.boxed = set(layers) if item.kind == "pad" else set()
        return items, named, layers

    monkeypatch.setattr(zo.changed_copper, "_read_items", boxed)
    [found] = zo._new_zone_links(pcb, plan).values()
    assert found["pads"] == 0 and len(found["unclear_pads"]) == 1
    assert "touches no pad and no via of its net for certain (not known for" in zo._to_check(plan[0], found | {"vias": 0})


# ------------------------------------------------------------------------------------------- the self-check


def _breaks(monkeypatch: pytest.MonkeyPatch, change) -> None:
    """The scratch copy with the planned zones, changed before its fill is computed."""
    real = zo._prepared

    def broken(src, dest, plan):
        pcb = real(src, dest, plan)
        if plan:
            root = write_layer.load(pcb)
            change(root, plan)
            write_layer.save(root, pcb)
        return pcb

    monkeypatch.setattr(zo, "_prepared", broken)


def test_an_added_zone_with_another_setting_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _two(tmp_path)
    _breaks(monkeypatch, lambda root, plan: write_layer.set_number(gate._zone_nodes(root)[plan[0]["uuid"]].find("min_thickness"), 0, 0.3))
    done = _confirm(pcb, _propose(pcb, add=[_new()]))
    assert done["code"] == "write_not_verified" and "do not read back as planned" in done["reason"] and not (tmp_path / "out").exists()


def test_a_merged_zone_that_is_still_there_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from kicad_tools.sexp import parse_string

    pcb = _board(tmp_path, _zone(A, LEFT), _zone(C, NEXT))
    _breaks(monkeypatch, lambda root, plan: root.append(parse_string(_zone(C, NEXT))))
    done = _confirm(pcb, _propose(pcb, merge=[{"zones": [A, C]}]))
    assert done["code"] == "write_not_verified" and "still there" in str(done["mismatches"]), done
    assert not (tmp_path / "out").exists()


def test_another_zone_that_goes_missing_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _two(tmp_path)
    _breaks(monkeypatch, lambda root, plan: root.children.remove(gate._zone_nodes(root)[A]))
    done = _confirm(pcb, _propose(pcb, add=[_new()]))
    assert done["code"] == "write_not_verified" and "something other than" in done["reason"], done
