"""propose_zone_outline_edits / confirm_zone_outline_edits (GitHub issue 560) on simple_led with zones added through
the write layer (real kicad-cli unless a test injects a seam)."""

from __future__ import annotations

import copy
import inspect
import shutil
import tempfile
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import checkpoint, drc_compare, kicad_cli, net_groups, write_layer, zone_outline_edit as zo, zone_refill
from boardproof import verify_board as gate

FIXTURES = Path(__file__).parent / "fixtures"
A = "00000000-0000-4000-8000-0000000000a1"
B = "00000000-0000-4000-8000-0000000000b1"
GND, VCC = (3, "GND"), (1, "VCC")
# simple_led: outline (136, 77.5)-(161, 97.5); GND through-hole pads at (141, 88.77) and (154.73, 87.5), VCC pad at (141, 86.23)
LEFT, RIGHT = (137, 79, 147, 96), (150, 79, 160, 96)
TAB = {"x": 147, "y": 84, "width": 1.9, "height": 1.6}  # the field report's 1.9 x 1.6 mm


def _pts(box: tuple) -> str:
    x1, y1, x2, y2 = box
    return f"(xy {x1} {y1}) (xy {x2} {y1}) (xy {x2} {y2}) (xy {x1} {y2})"


def _zone(uid: str, box: tuple, net=GND, *, name: str = "", layer: str = '(layer "B.Cu")', extra: str = "", fill: str = "",
          polygon: str | None = None) -> str:
    return (f'(zone (net {net[0]}) (net_name "{net[1]}") {layer} (uuid "{uid}") (name "{name}") (hatch edge 0.5) {extra} '
            f"(connect_pads (clearance 0.3)) (min_thickness 0.25) (fill yes (thermal_gap 0.3) (thermal_bridge_width 0.5) {fill}) "
            + (polygon or f"(polygon (pts {_pts(box)}))") + ")")


def _board(tmp_path: Path, *zones: str, extra: tuple[str, ...] = (), kicad10: bool = False) -> Path:
    dest = tmp_path / "board"
    dest.mkdir(parents=True)
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_prl"):
        shutil.copy(FIXTURES / f"simple_led{suffix}", dest / f"simple_led{suffix}")
    pcb = dest / "simple_led.kicad_pcb"
    root = write_layer.load(pcb)
    for text in (*zones, *extra):
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    if kicad10:
        kicad_cli.refill_and_save(pcb)  # KiCad 10's own form: (net "name"), no net table
    return pcb


def _two(tmp_path: Path, **kw) -> Path:
    return _board(tmp_path, _zone(A, LEFT, name="left"), _zone(B, RIGHT, VCC, name="right"), **kw)


def _propose(pcb: Path, tmp_path: Path, *edits: dict) -> dict:
    return zo.propose_zone_outline_edits(pcb, list(edits), output_dir=tmp_path / "out")


def _proposed(pcb: Path, tmp_path: Path, *edits: dict) -> str:
    result = _propose(pcb, tmp_path, *edits)
    assert result["status"] == "proposed", result
    return result["revision_token"]


def _raw_outline(pcb: Path, uid: str) -> list[tuple[float, float]]:
    node = next(n for n in write_layer.load(pcb).children if not n.is_atom and n.name == "zone" and n.find("uuid").values[0] == uid)
    return [(float(p.values[0]), float(p.values[1])) for p in node.find("polygon").find("pts").find_all("xy")]


# ------------------------------------------------------------------------------------------- the edit


@pytest.mark.parametrize("kicad10", [False, True])
def test_a_tab_is_added_filled_and_measured(tmp_path: Path, kicad10: bool) -> None:
    pcb = _two(tmp_path, kicad10=kicad10)
    source = pcb.read_bytes()
    proposal = _propose(pcb, tmp_path, {"uuid": A, "add_rect": TAB})
    assert proposal["status"] == "proposed", proposal
    [planned] = proposal["zones"]
    assert planned["outline_area_mm2"] == {"before": 170.0, "after": 173.04}  # 10 x 17, plus 1.9 x 1.6
    assert pcb.read_bytes() == source and not (tmp_path / "out").exists()

    done = zo.confirm_zone_outline_edits(pcb, proposal["revision_token"])
    assert done["status"] == "edited", done
    out = Path(done["output_pcb"])
    assert pcb.read_bytes() == source
    corners = {(147.0, 84.0), (148.9, 84.0), (148.9, 85.6), (147.0, 85.6)}
    assert corners <= set(_raw_outline(out, A)) and set(_raw_outline(pcb, A)) == set(_raw_outline(out, A)) - corners
    fill = done["zones"][0]["fill_area_mm2"]["B.Cu"]
    assert 2.0 < fill["after"] - fill["before"] < 3.05, done
    assert done["other_zones_changed"]["count"] == 0 and done["unconnected_changed"] == {} and "warning" not in done
    stored = gate.stored_fill_report(out)
    assert gate.stored_fill_comparison(out, stored, gate.kicad_refill_in_place)["status"] == "matches"
    assert "not a routing or done claim" in done["note"]
    shutil.rmtree(tmp_path / "out")  # else the full output folder alone would refuse
    assert "revision_token" in zo.confirm_zone_outline_edits(pcb, proposal["revision_token"])["reason"]  # single use
    assert not (tmp_path / "out").exists()


def test_name_and_net_select_and_edits_of_one_zone_apply_in_order(tmp_path: Path) -> None:
    pcb = _two(tmp_path)
    result = _propose(pcb, tmp_path, {"name": "left", "net": "GND", "add_rect": TAB},
                      {"uuid": A, "cut_rect": {"x": 137, "y": 79, "width": 1, "height": 1}},
                      {"uuid": B, "outline": [[151, 80], [160, 80], [160, 96], [151, 96], [151, 80]]})
    assert result["status"] == "proposed", result
    left, right = result["zones"]
    assert left["outline_area_mm2"]["after"] == pytest.approx(170 + 3.04 - 1)
    assert right["outline_after"] == [[151, 80], [160, 80], [160, 96], [151, 96]]  # the repeated closing point is dropped


def test_a_cut_that_separates_a_net_is_reported_with_a_warning(tmp_path: Path) -> None:
    pcb = _board(tmp_path, _zone(A, (137, 79, 160, 96)))
    token = _proposed(pcb, tmp_path, {"uuid": A, "outline": [[137, 79], [147, 79], [147, 96], [137, 96]]})
    done = zo.confirm_zone_outline_edits(pcb, token)
    assert done["status"] == "edited", done
    assert done["unconnected_changed"] == {"GND": {"before": 0, "after": 1}}, done
    assert "rose on GND" in done["warning"]
    assert done["unconnected_total"]["after"] == done["unconnected_total"]["before"] + 1


def test_islands_are_counted_before_and_after(tmp_path: Path) -> None:
    keep = "(island_removal_mode 1)"  # never remove islands, so the piece without a pad stays
    pcb = _board(tmp_path, _zone(A, (137, 79, 147, 96), fill=keep))
    token = _proposed(pcb, tmp_path, {"uuid": A, "outline": [[143, 90], [150, 90], [150, 96], [143, 96]]})
    done = zo.confirm_zone_outline_edits(pcb, token)
    assert done["status"] == "edited", done
    assert done["islands"]["before"] == {"status": "listed", "count": 0, "items": []}, done
    assert done["islands"]["after"]["count"] == 1 and done["islands"]["after"]["items"][0]["island"] == "no_via_no_pad"


def test_islands_that_cannot_be_counted_are_never_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gap = {"status": "incomplete", "pieces": [], "incomplete_reasons": ["no stored fill"]}
    monkeypatch.setattr(zo.zone_fill_pieces, "find_zone_fill_pieces", lambda *a, **k: gap)
    assert zo._islands(tmp_path / "x", ["GND"]) == {"status": "incomplete", "count": None, "reasons": ["no stored fill"]}
    assert zo._islands(tmp_path / "x", [])["count"] is None


def test_another_zone_that_loses_copper_is_listed(tmp_path: Path) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT, extra="(priority 1)"), _zone(B, (137, 79, 160, 96), VCC, name="under"))
    token = _proposed(pcb, tmp_path, {"uuid": A, "add_rect": TAB})  # a higher priority may overlap
    done = zo.confirm_zone_outline_edits(pcb, token)
    assert done["status"] == "edited", done
    [other] = done["other_zones_changed"]["items"]
    assert other["uuid"] == B and other["net"] == "VCC" and other["fill_area_mm2"]["after"] < other["fill_area_mm2"]["before"]


@pytest.mark.parametrize("token", ["", "(filled_areas_thickness yes)"])
def test_the_stored_fill_of_an_older_file_keeps_its_clearance(tmp_path: Path, token: str) -> None:
    """Without the token KiCad draws the stored fill min_thickness / 2 too large: 0.1755 mm to a pad instead of 0.3 mm."""
    pcb = _board(tmp_path, _zone(A, LEFT, extra=token), _zone(B, RIGHT, VCC))
    done = zo.confirm_zone_outline_edits(pcb, _proposed(pcb, tmp_path, {"uuid": A, "add_rect": TAB}))
    assert done["status"] == "edited", done
    out = Path(done["output_pcb"])
    assert [v for v in kicad_cli.run_drc(out)["violations"] if v["severity"] == "error"] == []
    zones = [n for n in write_layer.load(out).children if not n.is_atom and n.name == "zone"]
    assert [[str(v) for t in z.find_all("filled_areas_thickness") for v in t.values] for z in zones] == [["no"], ["no"]]


# ------------------------------------------------------------------------------------------- refusals


@pytest.mark.parametrize(("edit", "reason"), [
    ({"uuid": A, "outline": [[137, 79], [165, 79], [165, 96], [137, 96]]}, "leaves the board outline"),
    ({"uuid": A, "outline": [[137, 79], [147, 96], [147, 79], [137, 96]]}, "crosses itself"),
    ({"uuid": A, "outline": [[137, 79], [147, 90], [147, 79], [137, 96]]}, "crosses itself"),  # with an area left over
    ({"uuid": A, "outline": [[137, 79], [147, 79], [142, 79]]}, "has no area"),
    ({"uuid": A, "add_rect": {"x": 146, "y": 84, "width": 6, "height": 2}}, "same priority 0, on B.Cu"),
    ({"uuid": A, "add_rect": {"x": 147, "y": 84, "width": 3, "height": 2}}, "meets zone " + B),  # touches at x = 150
    ({"uuid": A, "add_rect": {"x": 147.5, "y": 84, "width": 1, "height": 1}}, "does not share an edge"),
    ({"uuid": A, "add_rect": {"x": 147, "y": 96, "width": 1, "height": 1}}, "does not share an edge"),  # corner only
    ({"uuid": A, "add_rect": {"x": 140, "y": 84, "width": 1, "height": 1}}, "changes nothing"),
    ({"uuid": A, "cut_rect": {"x": 148, "y": 84, "width": 1, "height": 1}}, "changes nothing"),
    ({"uuid": A, "cut_rect": {"x": 140, "y": 84, "width": 1, "height": 1}}, "make a hole"),
    ({"uuid": A, "cut_rect": {"x": 140, "y": 70, "width": 1, "height": 40}}, "splits the zone"),
    ({"uuid": A, "cut_rect": {"x": 130, "y": 70, "width": 40, "height": 40}}, "removes the whole zone"),
    ({"uuid": A, "cut_rect": {"x": 140, "y": 84, "width": 0, "height": 1}}, "must be positive"),
    ({"uuid": A, "cut_rect": {"x": 140, "y": 84, "width": 1}}, "exactly the numbers"),
    ({"uuid": A, "outline": [[137, 79], [float("nan"), 79], [147, 96]]}, "finite numbers"),
    ({"uuid": A, "outline": [[137, 79], [True, 79], [147, 96]]}, "finite numbers"),
    ({"uuid": A, "outline": [[137, 79], [10**400, 79], [147, 96]]}, "at most 100000 mm"),
    ({"uuid": A, "outline": [[137, 79], [-200000, 79], [147, 96]]}, "at most 100000 mm"),
    ({"uuid": A, "add_rect": {"x": 200000, "y": 84, "width": 1, "height": 1}}, "at most 100000 mm"),
    ({"uuid": A, "add_rect": {"x": 147, "y": 84, "width": 0.0009, "height": 0.001}}, "less than 0.000001 mm2"),
    ({"uuid": A, "outline": [[137, 77.499], [147, 77.499], [147, 96], [137, 96]]}, "leaves the board outline"),
    ({"uuid": A, "outline": [[137, 79], [147, 79]]}, "3 to 500 points"),
    ({"uuid": A}, "exactly one of outline"),
    ({"uuid": A, "add_rect": TAB, "cut_rect": TAB}, "exactly one of outline"),
    ({"uuid": A, "add_rect": TAB, "layer": "B.Cu"}, "unknown key"),
    ({"uuid": "nope", "add_rect": TAB}, "0 zones match"),
    ({"name": "left", "add_rect": TAB}, "by name and net together"),
    ({"uuid": A, "name": "left", "net": "GND", "add_rect": TAB}, "by name and net together"),
    ({"name": "left", "net": "VCC", "add_rect": TAB}, "0 zones match"),
    ("left", "must be an object"),
])
def test_an_edit_is_refused_with_its_reason_and_nothing_is_written(tmp_path: Path, edit, reason: str) -> None:
    pcb = _two(tmp_path)
    before = pcb.read_bytes()
    result = _propose(pcb, tmp_path, edit)
    assert result["status"] == "refused" and reason in result["reason"], result
    assert result["revision_token"] is None and pcb.read_bytes() == before and not (tmp_path / "out").exists()


_HOLE = f"(polygon (pts {_pts(LEFT)})) (polygon (pts {_pts((140, 90, 141, 91))}))"
_ARC = "(polygon (pts (xy 137 79) (arc (start 147 79) (mid 148 87.5) (end 147 96)) (xy 137 96)))"


@pytest.mark.parametrize(("zone", "reason"), [
    (_zone(A, LEFT, extra="(keepout (tracks not_allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed))"), "is a keepout"),
    (_zone(A, LEFT, extra="(attr (teardrop (type padvia)))"), "is a teardrop"),
    (_zone(A, LEFT, extra="(locked yes)"), "is locked"),
    (_zone(A, LEFT, extra="locked"), "is locked"),  # the older bare atom
    (_zone(A, LEFT, layer='(layer "F.SilkS")'), "on no copper layer"),
    (_zone(A, LEFT, polygon=_HOLE), "has a hole"),
    (_zone(A, LEFT, polygon=_ARC), "has an arc"),
])
def test_a_zone_this_tool_does_not_edit_is_refused(tmp_path: Path, zone: str, reason: str) -> None:
    result = _propose(_board(tmp_path, zone), tmp_path, {"uuid": A, "add_rect": TAB})
    assert result["status"] == "refused" and reason in result["reason"], result


def test_an_outline_with_an_arc_can_be_replaced_whole(tmp_path: Path) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT, polygon=_ARC))
    result = _propose(pcb, tmp_path, {"uuid": A, "outline": [[137, 79], [147, 79], [147, 96], [137, 96]]})
    assert result["status"] == "proposed" and result["zones"][0]["outline_area_mm2"]["before"] > 170


def test_an_ambiguous_name_and_a_shared_uuid_are_refused(tmp_path: Path) -> None:
    twice = _board(tmp_path / "1", _zone(A, LEFT, name="p"), _zone(B, RIGHT, name="p"))
    result = _propose(twice, tmp_path, {"name": "p", "net": "GND", "add_rect": TAB})
    assert result["status"] == "refused" and "2 zones match" in result["reason"] and A in result["reason"] and B in result["reason"]
    shared = _board(tmp_path / "2", _zone(A, LEFT), _zone(A, RIGHT, VCC), _zone(B, (137, 79, 138, 80)))
    result = _propose(shared, tmp_path, {"uuid": B, "outline": [[137, 79], [139, 79], [139, 80], [137, 80]]})
    assert result["status"] == "refused" and "share a uuid" in result["reason"]


def test_a_keepout_with_the_uuid_of_an_edited_zone_is_not_planned(tmp_path: Path) -> None:
    keep = "(keepout (tracks not_allowed) (vias allowed) (pads allowed) (copperpour allowed) (footprints allowed))"
    pcb = _board(tmp_path, _zone(A, LEFT, name="left"), _zone(A, RIGHT, extra=keep))
    result = _propose(pcb, tmp_path, {"name": "left", "net": "GND", "add_rect": TAB})
    assert result["status"] == "proposed" and [z["name"] for z in result["zones"]] == ["left"], result


@pytest.mark.parametrize(("other", "refused"), [
    (_zone(B, RIGHT, VCC), True),
    (_zone(B, RIGHT, GND), False),  # same net
    (_zone(B, RIGHT, VCC, extra="(priority 2)"), False),
    (_zone(B, RIGHT, VCC, layer='(layer "F.Cu")'), False),
    (_zone(B, RIGHT, VCC, layer='(layers "F&B.Cu")'), True),
    (_zone(B, RIGHT, VCC, layer='(layers "*.Cu")'), True),
])
def test_only_an_equal_priority_zone_of_another_net_on_a_shared_layer_conflicts(tmp_path: Path, other: str, refused: bool) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT), other)
    result = _propose(pcb, tmp_path, {"uuid": A, "add_rect": {"x": 146, "y": 84, "width": 6, "height": 2}})
    assert result["status"] == ("refused" if refused else "proposed"), result


def _in_footprint(pcb: Path, text: str) -> None:
    root = write_layer.load(pcb)
    next(n for n in root.children if not n.is_atom and n.name == "footprint").append(parse_string(text))
    write_layer.save(root, pcb)


def test_a_footprint_zone_is_not_edited_but_counts_as_a_neighbour(tmp_path: Path) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT))
    _in_footprint(pcb, _zone(B, RIGHT, VCC, name="inner"))
    result = _propose(pcb, tmp_path, {"uuid": B, "cut_rect": {"x": 150, "y": 79, "width": 1, "height": 1}})
    assert result["status"] == "refused" and "belongs to a footprint" in result["reason"], result
    result = _propose(pcb, tmp_path, {"uuid": A, "add_rect": {"x": 147, "y": 84, "width": 4, "height": 1}})
    assert result["status"] == "refused" and "meets zone " + B in result["reason"], result


def test_a_zone_without_a_uuid_is_refused(tmp_path: Path) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT, name="left").replace(f'(uuid "{A}")', ""))
    result = _propose(pcb, tmp_path, {"name": "left", "net": "GND", "add_rect": TAB})
    assert result["status"] == "refused" and "has no uuid" in result["reason"], result


@pytest.mark.parametrize("nested", [False, True])
def test_a_zone_in_a_locked_group_is_refused(tmp_path: Path, nested: bool) -> None:
    inner, outer = "00000000-0000-4000-8000-0000000000f1", "00000000-0000-4000-8000-0000000000f2"
    lock = "" if nested else "(locked yes)"
    groups = [f'(group "g" (uuid "{inner}") {lock} (members "{A}"))']
    if nested:
        groups.append(f'(group "h" (uuid "{outer}") (locked yes) (members "{inner}"))')
    result = _propose(_board(tmp_path, _zone(A, LEFT), extra=tuple(groups)), tmp_path, {"uuid": A, "add_rect": TAB})
    assert result["status"] == "refused" and "is in a locked group" in result["reason"], result


@pytest.mark.parametrize(("head", "locked"), [
    ('"locked"', False), ('"locked" (locked no)', False), ('"locked" (locked yes)', True), ('"locked" locked', True),
    ('locked "g"', True), ("locked", True), ('"g" locked', True), ('"g"', False),
])
def test_a_quoted_group_name_is_told_from_the_bare_lock(tmp_path: Path, head: str, locked: bool) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT), extra=(f'(group {head} (uuid "00000000-0000-4000-8000-0000000000f1") (members "{A}"))',))
    result = _propose(pcb, tmp_path, {"uuid": A, "add_rect": TAB})
    assert result["status"] == ("refused" if locked else "proposed"), result
    assert not locked or "is in a locked group" in result["reason"]


def test_a_neighbour_with_an_arc_in_its_hole_is_met(tmp_path: Path) -> None:
    hole = "(polygon (pts (xy 136.5 78.5) (xy 150 78.5) (arc (start 150 80) (mid 148 87) (end 150 94)) (xy 150 96.5) (xy 136.5 96.5)))"
    pcb = _board(tmp_path, _zone(A, LEFT), _zone(B, RIGHT, VCC, polygon=f"(polygon (pts {_pts((136.2, 78, 160, 97))})) " + hole))
    for width, status in ((0.98, "proposed"), (1.0, "refused"), (1.003, "refused")):
        result = _propose(pcb, tmp_path, {"uuid": A, "add_rect": {"x": 147, "y": 86.5, "width": width, "height": 1}})
        assert result["status"] == status, result


def test_an_arc_outline_replaced_in_the_same_call_is_no_longer_a_curve(tmp_path: Path) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT), _zone(B, RIGHT, VCC, polygon=_BULGE))
    result = _propose(pcb, tmp_path, {"uuid": A, "add_rect": {"x": 147, "y": 86.5, "width": 3, "height": 1}},
                      {"uuid": B, "outline": [[150, 80], [160, 80], [160, 94], [150, 94]]})
    assert result["status"] == "refused" and "meets zone " + B in result["reason"] and "0.01 mm" not in result["reason"], result


_BULGE = "(polygon (pts (arc (start 150 80) (mid 148 87) (end 150 94)) (xy 160 94) (xy 160 80)))"  # apex at x = 148


@pytest.mark.parametrize(("width", "refused"), [(0.989, False), (1.0, True), (1.001, True), (1.0046, True), (1.05, True)])
def test_a_neighbour_with_an_arc_is_met_within_the_sampling_tolerance(tmp_path: Path, width: float, refused: bool) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT), _zone(B, RIGHT, VCC, polygon=_BULGE))
    result = _propose(pcb, tmp_path, {"uuid": A, "add_rect": {"x": 147, "y": 86.5, "width": width, "height": 1}})
    assert (result["status"] == "refused") is refused, result
    assert not refused or "within 0.01 mm of" in result["reason"]


def _edge(tmp_path: Path, *items: str) -> Path:
    pcb = _board(tmp_path, _zone(A, LEFT))
    root = write_layer.load(pcb)
    root.children[:] = [c for c in root.children if c.is_atom or c.name != "gr_rect"]
    for i, item in enumerate(items):
        root.append(parse_string(f'({item} (stroke (width 0.1) (type default)) (layer "Edge.Cuts") (uuid "00000000-0000-4000-8000-0000000000{i:02d}"))'))
    write_layer.save(root, pcb)
    return pcb


_CIRCLE = ("gr_circle (center 150 87.5) (end 165 87.5)",)  # rim at x = 165
_CONCAVE = ("gr_line (start 130 70) (end 161 70)", "gr_arc (start 161 70) (mid 159 87.5) (end 161 105)",
            "gr_line (start 161 105) (end 130 105)", "gr_line (start 130 105) (end 130 70)")  # bends in to x = 159


@pytest.mark.parametrize(("items", "x", "refused"), [
    (_CIRCLE, 164.98, False), (_CIRCLE, 165.001, True), (_CIRCLE, 165.003, True),
    (_CONCAVE, 158.98, False), (_CONCAVE, 159.001, True), (_CONCAVE, 159.009, True),
])
def test_no_outline_passes_a_curved_board_edge(tmp_path: Path, items: tuple, x: float, refused: bool) -> None:
    result = _propose(_edge(tmp_path, *items), tmp_path, {"uuid": A, "outline": [[140, 87], [x, 87.5], [140, 88]]})
    assert (result["status"] == "refused") is refused, result
    assert not refused or "within 0.01 mm of a curved edge" in result["reason"]


def test_a_straight_edge_may_be_reached_and_a_cut_out_may_be_covered(tmp_path: Path) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT), extra=(
        '(gr_circle (center 142 82) (end 143 82) (stroke (width 0.1) (type default)) (layer "Edge.Cuts") (uuid "00000000-0000-4000-8000-0000000000c2"))',))
    result = _propose(pcb, tmp_path, {"uuid": A, "outline": [[136, 77.5], [161, 77.5], [161, 97.5], [136, 97.5]]})
    assert result["status"] == "proposed", result


def test_a_used_or_inner_output_folder_is_refused_by_both_steps(tmp_path: Path) -> None:
    pcb = _two(tmp_path)
    edit = [{"uuid": A, "add_rect": TAB}]
    inner = zo.propose_zone_outline_edits(pcb, edit, pcb.parent / "out")
    assert inner["status"] == "error" and "inside the source project tree" in inner["reason"]
    token = _proposed(pcb, tmp_path, *edit)
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "mine.txt").write_text("keep", encoding="utf-8")
    for result in (_propose(pcb, tmp_path, *edit), zo.confirm_zone_outline_edits(pcb, token)):
        assert result["status"] == "error" and "exists and is not empty" in result["reason"], result
    assert [f.name for f in (tmp_path / "out").iterdir()] == ["mine.txt"]


def test_a_board_without_its_own_project_file_is_refused_by_both_steps(tmp_path: Path) -> None:
    """Issue 480: KiCad would fill with its default net classes."""
    pcb = _two(tmp_path)
    token = _proposed(pcb, tmp_path, {"uuid": A, "add_rect": TAB})
    before = pcb.read_bytes()
    pcb.with_suffix(".kicad_pro").rename(pcb.with_name("other.kicad_pro"))
    for result in (_propose(pcb, tmp_path, {"uuid": A, "add_rect": TAB}), zo.confirm_zone_outline_edits(pcb, token)):
        assert result["ok"] is False and result["code"] == "project_file_missing", result
        assert result.get("revision_token") is None and "zone outline edit" in result["reason"]
    assert pcb.read_bytes() == before and not (tmp_path / "out").exists()


def test_no_folder_of_the_project_is_dropped(tmp_path: Path) -> None:
    pcb = _two(tmp_path)
    for name in ("edited_refilled", "source_refilled"):
        (pcb.parent / name).mkdir()
        (pcb.parent / name / "keep.txt").write_text("x", encoding="utf-8")
    token = _proposed(pcb, tmp_path, {"uuid": A, "add_rect": TAB})
    done = zo.confirm_zone_outline_edits(pcb, token, fill=_fill_once, drc=_drc_once)
    assert done["status"] == "edited", done
    assert all((tmp_path / "out" / name / "keep.txt").is_file() for name in ("edited_refilled", "source_refilled"))


def test_two_edits_of_one_call_are_checked_against_each_other(tmp_path: Path) -> None:
    result = _propose(_two(tmp_path), tmp_path, {"uuid": A, "add_rect": {"x": 147, "y": 84, "width": 2, "height": 2}},
                      {"uuid": B, "add_rect": {"x": 148, "y": 84, "width": 2, "height": 2}})
    assert result["status"] == "refused" and "meets zone" in result["reason"]


def test_an_outline_that_is_not_closed_is_unknown_and_refused(tmp_path: Path) -> None:
    line = '(gr_line (start 138 80) (end 139 80) (stroke (width 0.1) (type default)) (layer "Edge.Cuts") (uuid "00000000-0000-4000-8000-0000000000c1"))'
    result = _propose(_board(tmp_path, _zone(A, LEFT), extra=(line,)), tmp_path, {"uuid": A, "add_rect": TAB})
    assert result["status"] == "refused" and "not one closed outline" in result["reason"]


@pytest.mark.parametrize("edits", [[], None, {"uuid": A}, [{"uuid": A, "add_rect": TAB}] * (zo.MAX_EDITS + 1)])
def test_the_list_of_edits_is_bounded(tmp_path: Path, edits) -> None:
    assert zo.propose_zone_outline_edits(_two(tmp_path), edits, tmp_path / "out")["status"] == "refused"


def test_an_unreadable_zone_and_a_missing_file_are_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _board(tmp_path, _zone(A, LEFT), _zone(B, RIGHT))
    def unreadable(_root):
        raise zo.raw_geometry.RawGeometryError("zone b1: unknown point token")

    monkeypatch.setattr(zo.raw_geometry, "read_zones", unreadable)
    result = _propose(pcb, tmp_path, {"uuid": A, "add_rect": TAB})
    assert result["status"] == "incomplete" and result["revision_token"] is None, result
    assert _propose(tmp_path / "none.kicad_pcb", tmp_path, {})["status"] == "incomplete"


def test_a_board_changed_since_the_proposal_is_refused(tmp_path: Path) -> None:
    pcb = _two(tmp_path)
    token = _proposed(pcb, tmp_path, {"uuid": A, "add_rect": TAB})
    root = write_layer.load(pcb)
    root.append(parse_string(_zone("00000000-0000-4000-8000-0000000000d1", (148, 79, 149, 80), VCC)))
    write_layer.save(root, pcb)
    assert "changed since the proposal" in zo.confirm_zone_outline_edits(pcb, token)["reason"]
    assert not (tmp_path / "out").exists()


# ------------------------------------------------------------------------------------------- the self-check


_FILLED: dict[bytes, tempfile.TemporaryDirectory] = {}
_REPORTS: dict[bytes, dict] = {}


def _fill_once(pcb: Path) -> None:
    """kicad-cli's real refill, run once per board content: these tests repeat one board to break one guard each."""
    key = pcb.read_bytes()
    if key not in _FILLED:
        gate.kicad_refill_in_place(pcb)
        _FILLED[key] = tempfile.TemporaryDirectory(prefix="t560-")
        shutil.copy(pcb, _FILLED[key].name)
    shutil.copy(Path(_FILLED[key].name) / pcb.name, pcb)


def _drc_once(pcb: Path) -> dict:
    """kicad-cli's real DRC report, run once per board content."""
    key = pcb.read_bytes()
    if key not in _REPORTS:
        _REPORTS[key] = kicad_cli.run_drc(pcb)
    return copy.deepcopy(_REPORTS[key])


def _tab_refused(tmp_path: Path, reason: str, *, code: str | None = "write_not_verified", **seams) -> dict:
    pcb = _two(tmp_path)
    before = pcb.read_bytes()
    token = _proposed(pcb, tmp_path, {"uuid": A, "add_rect": TAB})
    done = zo.confirm_zone_outline_edits(pcb, token, **{"fill": _fill_once, "drc": _drc_once, **seams})
    assert done.get("code") == code and done["status"] != "edited" and reason in done["reason"], done
    assert pcb.read_bytes() == before and not (tmp_path / "out").exists()
    return done


def test_an_outline_that_does_not_read_back_as_planned_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = zo._set_outline
    monkeypatch.setattr(zo, "_set_outline", lambda zone, ring: real(zone, [[ring[0][0] + 0.001, ring[0][1]], *ring[1:]]))
    _tab_refused(tmp_path, "do not read back as planned")


def test_a_write_that_changes_more_than_the_outline_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = zo._set_outline

    def more(zone, ring):
        real(zone, ring)
        write_layer.set_number(zone.find("min_thickness"), 0, 0.3)

    monkeypatch.setattr(zo, "_set_outline", more)
    _tab_refused(tmp_path, "something other than the planned outlines")


def test_a_stored_fill_that_does_not_match_a_fresh_refill_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = zone_refill._transplant

    def shrink(target, refilled):
        real(target, refilled)
        for poly in target.find_all("filled_polygon"):
            write_layer.set_number(poly.find("pts").find("xy"), 0, 138.5)

    monkeypatch.setattr(zone_refill, "_transplant", shrink)
    _tab_refused(tmp_path, "does not match a fresh refill")


def _second_report(change):
    """kicad-cli DRC whose second report (the revision's) goes through ``change``."""
    calls = []

    def drc(pcb):
        report = _drc_once(pcb)
        calls.append(pcb)
        return change(report) if len(calls) == 2 else report
    return drc


def _finding(severity: str, *uuids: str, x: float = 1) -> dict:
    return {"type": "clearance", "severity": severity, "description": "d",
            "items": [{"uuid": u, "description": "Zone", "pos": {"x": x, "y": 2}} for u in uuids]}


def test_a_new_drc_error_is_refused_and_a_warning_is_not(tmp_path: Path) -> None:
    done = _tab_refused(tmp_path / "1", "1 new error-level DRC finding", drc=_second_report(
        lambda r: r | {"violations": [*r["violations"], _finding("error", A)]}))
    assert [i["uuid"] for i in done["mismatches"]["items"][0]["actual"]["items"]] == [A]
    pcb = _two(tmp_path / "2")
    token = _proposed(pcb, tmp_path, {"uuid": A, "add_rect": TAB})
    done = zo.confirm_zone_outline_edits(pcb, token, fill=_fill_once, drc=_second_report(
        lambda r: r | {"violations": [*r["violations"], _finding("warning", A)]}))
    assert done["status"] == "edited", done


def test_an_error_of_an_edited_zone_keeps_its_identity_when_its_position_moves(tmp_path: Path) -> None:
    pcb = _two(tmp_path)

    def new(before: list, after: list) -> list:
        return drc_compare.new_findings(*(zo._measure(pcb, [], lambda _p, v=v: {"violations": v, "unconnected_items": []})["errors"]
                                          for v in (before, after)), "b")

    assert not new([_finding("error", A, x=1)], [_finding("error", A, x=9)])
    assert len(new([_finding("error", A)], [_finding("error", A), _finding("error", A)])) == 1  # a second one counts
    assert new([_finding("error", "made-up", x=1)], [_finding("error", "made-up", x=9)])


@pytest.mark.parametrize("violations", [None, [{"type": "clearance", "items": []}], [{"type": "x", "severity": "error"}]])
def test_an_unreadable_drc_report_is_refused(tmp_path: Path, violations) -> None:
    _tab_refused(tmp_path, "unreadable", drc=_second_report(lambda r: r | {"violations": violations}))


@pytest.mark.parametrize("items", [
    [{"uuid": A, "description": "Zone [GND]"}, {"uuid": "x", "description": "PTH pad 1 [VCC] of J1"}],  # two nets
    [{"uuid": "x", "description": "PTH pad 1 [NOPE] of J1"}],  # a net the board does not have
    [{"uuid": "x", "description": "pad"}],
    [{"uuid": "x", "description": "pad []"}],
    [],
])
def test_an_unconnected_item_without_one_known_net_is_refused(tmp_path: Path, items: list) -> None:
    root = write_layer.load(_two(tmp_path))
    good = {"items": [{"uuid": A, "description": ""}, {"uuid": "made-up", "description": "PTH pad 2 [GND] of J1"}]}
    assert net_groups.links_per_net({"unconnected_items": [good]}, root, {A: "GND"}, "b") == {"GND": 1}
    for entries in ([good, {"items": items}], None):
        with pytest.raises(checkpoint.NotVerified, match="unconnected items of the DRC report are unreadable"):
            net_groups.links_per_net({"unconnected_items": entries}, root, {A: "GND"}, "b")


def test_an_escaped_net_name_is_matched_to_the_text_kicad_prints(tmp_path: Path) -> None:
    root = write_layer.load(_two(tmp_path))
    root.append(parse_string('(net 9 "/A{slash}B")'))
    report = {"unconnected_items": [{"items": [{"uuid": "x", "description": "Pad 1 [/A/B] of J1"}]}]}
    assert net_groups.links_per_net(report, root, {}, "b") == {"/A{slash}B": 1}
    root.append(parse_string('(net 12 "A_{slash}B")'))  # behind _ KiCad resolves nothing (issue 593)
    report = {"unconnected_items": [{"items": [{"uuid": "x", "description": "Pad 1 [A_{slash}B] of J1"}]}]}
    assert net_groups.links_per_net(report, root, {}, "b") == {"A_{slash}B": 1}
    root.append(parse_string('(net 13 "D[0]")'))
    root.append(parse_string('(net 14 "0")'))
    report = {"unconnected_items": [{"items": [{"uuid": "x", "description": "Pad 1 [D[0]] of J1"}]}]}
    assert net_groups.links_per_net(report, root, {}, "b") == {"D[0]": 1}
    root.append(parse_string('(net 10 "/A/B{slash}C")'))
    root.append(parse_string('(net 11 "/A{slash}B/C")'))  # both are printed as /A/B/C: which one is unknown
    report = {"unconnected_items": [{"items": [{"uuid": "x", "description": "Pad 1 [/A/B/C] of J1"}]}]}
    with pytest.raises(checkpoint.NotVerified):
        net_groups.links_per_net(report, root, {}, "b")


def test_a_truncated_or_failed_drc_writes_nothing(tmp_path: Path) -> None:
    def crash(_report):
        raise kicad_cli.KicadCliError("crashed")

    _tab_refused(tmp_path / "1", "could not be measured", code=None, drc=_second_report(crash))
    _tab_refused(tmp_path / "2", "stops listing clearance at 499", code=None,
                 drc=_second_report(lambda r: r | {"violations": [_finding("error", A)] * 499}))
    _tab_refused(tmp_path / "3", "stops listing unconnected_items at 499", code=None, drc=_second_report(
        lambda r: r | {"unconnected_items": [{"items": [{"uuid": A, "description": "Zone"}]}] * 499}))


def test_a_failed_refill_writes_nothing(tmp_path: Path) -> None:
    def broken(_pcb):
        raise kicad_cli.KicadCliError("no refill")

    _tab_refused(tmp_path, "no refill", code=None, fill=broken)


def test_the_tools_expose_no_seam() -> None:
    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets import routing

    seen = {}
    mcp = MCPServer("t")
    real = mcp.add_tool
    mcp.add_tool = lambda fn, *a, **k: (seen.__setitem__(fn.__name__, fn), real(fn, *a, **k))[1]  # type: ignore[method-assign]
    routing.build(mcp)
    assert list(inspect.signature(seen["propose_zone_outline_edits"]).parameters) == ["pcb_path", "edits", "output_dir"]
    assert list(inspect.signature(seen["confirm_zone_outline_edits"]).parameters) == ["pcb_path", "revision_token", "width_paths"]
