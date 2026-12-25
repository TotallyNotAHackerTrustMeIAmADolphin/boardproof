"""propose_via_grid (GitHub issue 683), applied by confirm_pad_stitching_vias, on the simple_led board of test_pad_stitching_vias
(outline 136..161 x 77.5..97.5, GND pours 137..160 x 78.5..96.5 on both sides). The board and its fill are made by kicad-cli once; a
test that asks nothing of KiCad plans on that stored fill (``_kept``)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
import shapely
from kicad_tools.sexp import parse_string

from boardproof import kicad_cli, via_grid as vg, write_layer
from boardproof import pad_stitching_vias as psv
from tests._fixture_copy import built_once, copy_fixture
from tests._kicad_faults import drift
from tests.test_pad_stitching_vias import BOTH, ERROR, board, files, raw_vias, smd
from tests.test_testpoint_placement import keepout, pour, seg, uid

ZONE = uid("zoneGNDF.Cu")
FREE = [[143, 79], [153, 79], [153, 84], [143, 84]]  # no pad inside
SPEC = {"pitch": 2, "size": 0.6, "drill": 0.3, "pad_distance": 0.3}
CUT_OFF = seg("OTHER", (143, 79.5), (150, 79.5), (150, 84), (143, 84), (143, 79.5))  # KiCad drops the F.Cu fill inside: it reaches no pad
VIA = "(condition \"A.Type == 'Via'\")"


def _kept(_pcb) -> None:
    """In place of the refill: the stored fill is KiCad's own already."""


def _filled(tmp_path: Path, *extra, **kw) -> Path:
    pcb = board(tmp_path, *extra, **kw)
    kicad_cli.refill_and_save(pcb)
    return pcb


def _kept_then_filled():
    """The first refill of a proposal left out, the one with the vias on the copy done by KiCad."""
    calls = []

    def fill(pcb) -> None:
        calls.append(pcb)
        if len(calls) > 1:
            kicad_cli.refill_and_save(pcb)
    return fill


def _node(text: str):
    """The node in the form of the saved board, which names nets by text and has no net table."""
    return parse_string(re.sub(r'\(net \d+(?:\) \(net_name)? ("\w*")\)', r"(net \1)", text))


@pytest.fixture
def made(tmp_path: Path, request):
    """``made(*extra, rules=, dru=, severities=)``: a copy of the filled board; what is added has no effect on the stored fill."""
    def copy(*extra, rules: dict | None = None, dru: str = "", severities: dict | None = None, name: str = "copy") -> Path:
        pcb = built_once("via-grid", lambda folder: _filled(folder, *BOTH), request, tmp_path / name)
        if rules or severities:
            data = json.loads(pcb.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
            data["board"]["design_settings"]["rules"] |= rules or {}
            data["board"]["design_settings"].setdefault("rule_severities", {}).update(severities or {})
            write_layer.save_project(data, pcb.with_suffix(".kicad_pro"))
        if dru:
            write_layer.save_bytes(f"(version 1)\n{dru}\n".encode(), pcb.with_suffix(".kicad_dru"), verify=lambda _path: None)
        if extra:
            root = write_layer.load(pcb)
            for text in extra:
                root.append(_node(text))
            write_layer.save(root, pcb)
        return pcb
    return copy


def _propose(pcb: Path, *grids: dict, fill=_kept, **kw) -> dict:
    return vg.propose_via_grid(pcb, [SPEC | g for g in grids], output_dir=pcb.parent.parent / "out", fill=fill, **kw)


def _free(**kw) -> dict:
    return {"outline": FREE, "net": "GND", **kw}


def _refused(found: dict, *reasons: str, status: str = "refused") -> None:
    assert found["status"] == status and found["revision_token"] is None, found
    for reason in reasons:
        assert reason in found["reason"], found["reason"]


# --------------------------------------------------------------------------- with kicad-cli


def test_a_grid_in_a_zone_is_planned_written_and_checked_by_kicad(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BOTH)
    source = files(tmp_path)
    found = _propose(pcb, {"zone": ZONE, "pitch": 4}, fill=None, detail=True)
    assert found["status"] == "proposed" and files(tmp_path) == source, found
    [row] = found["grids"]
    assert found["summary"] == {"points": 30, "vias": 28, "left_out": {"pad_distance": 2}} and list(found["reasons"]) == ["pad_distance"]
    assert row["net"] == "GND" and row["joins"] == {"F.Cu + B.Cu": 28} and row["left_out"] == {"pad_distance": 2}
    done = psv.confirm_pad_stitching_vias(pcb, found["revision_token"])
    assert done["status"] == "stitched", done
    assert files(pcb.parent) == {p: b for p, b in source.items() if p.is_relative_to(pcb.parent)}
    assert sorted(raw_vias(Path(done["output_pcb"]))) == sorted((p["x"], p["y"], 0.6, 0.3, ["F.Cu", "B.Cu"], "GND") for p in row["via_points"])
    assert done["vias_added_count"] == len(set(done["via_uuids"])) == 28 and done["left_out"] == {"pad_distance": 2}
    assert not {"vias_added", "pads_covered", "without_via"} & set(done)


def test_an_empty_place_is_listed_and_outside_fill_brings_the_fill_back(tmp_path: Path) -> None:
    """The fill of F.Cu inside a closed foreign track reaches no pad, so KiCad drops it; a via to B.Cu keeps it."""
    pcb = _filled(tmp_path, *BOTH, *CUT_OFF)
    grid = {"outline": [[144, 80.5], [149, 80.5], [149, 83], [144, 83]], "net": "GND", "pitch": 1.5}
    plain = _propose(pcb, grid)
    _refused(plain, "no grid point can have a via", status="incomplete")
    assert plain["summary"]["left_out"]["no_fill"] and "join nothing" in plain["reasons"]["no_fill"]
    found = _propose(pcb, grid | {"outside_fill": True}, fill=_kept_then_filled())
    assert found["status"] == "proposed" and found["summary"]["vias"] == plain["summary"]["left_out"]["no_fill"], found
    assert found["grids"][0]["joins"] == {"F.Cu + B.Cu": found["grids"][0]["fill_came_with_via"]} == {"F.Cu + B.Cu": found["summary"]["vias"]}
    done = psv.confirm_pad_stitching_vias(pcb, found["revision_token"])
    assert done["status"] == "stitched" and [r["layer"] for r in done["fill_area_change"]] == ["F.Cu"], done


def test_a_via_that_joins_nothing_after_the_refill_is_left_out_though_asked_for(tmp_path: Path) -> None:
    """GND has fill on F.Cu only outside the B.Cu pour, so those vias would dangle; the others of the grid stay."""
    pcb = _filled(tmp_path, pour("GND", "F.Cu"), pour("GND", "B.Cu", (137, 78.5, 148, 96.5)))
    found = _propose(pcb, _free(outside_fill=True), fill=_kept_then_filled(), detail=True)
    assert found["status"] == "proposed", found
    [row] = found["grids"]
    assert row["vias"] and {p["x"] < 148 for p in row["via_points"]} == {True} and "fill_came_with_via" not in row
    assert row["vias"] + row["left_out"]["no_fill_after_refill"] + row["left_out"].get("outline", 0) == row["points"]
    assert {p["reason"] for p in row["left_out_points"] if p["x"] > 149 and 143.3 < p["x"] < 152.7 and 79.3 < p["y"] < 83.7} == {"no_fill_after_refill"}


# --------------------------------------------------------------------------- the points and their reasons


def test_the_grid_is_centred_and_its_neighbours_are_a_pitch_apart(made) -> None:
    [row] = _propose(made(), _free(pitch=1.7), detail=True)["grids"]
    at = [(p["x"], p["y"]) for p in row["via_points"] + row["left_out_points"]]
    xs, ys = (sorted({p[k] for p in at}) for k in (0, 1))
    assert len(at) == len(xs) * len(ys) == 6 * 3 == row["points"]
    assert round(xs[0] + xs[-1], 6) == 296 and round(ys[0] + ys[-1], 6) == 163
    assert {round(b - a, 6) for line in (xs, ys) for a, b in zip(line, line[1:], strict=False)} == {1.7}


def test_a_short_answer_has_counts_and_no_points(made) -> None:
    [row] = _propose(made(), {"zone": ZONE})["grids"]
    assert not {"via_points", "left_out_points"} & set(row) and row["points"] == row["vias"] + sum(row["left_out"].values())


def test_only_points_inside_the_outline_count(made) -> None:
    corner = [[143, 79], [153, 79], [143, 89]]
    [row] = _propose(made(), _free(outline=corner), detail=True)["grids"]
    assert row["vias"] and all((p["x"] - 143) + (p["y"] - 79) <= 10 for p in row["via_points"] + row["left_out_points"])


def test_a_hole_in_the_outline_of_a_zone_gets_no_via(made) -> None:
    """The zone is written after the fill, so its hole is still covered by the fill of the pours."""
    ring = " (polygon (pts (xy 146 80) (xy 150 80) (xy 150 83) (xy 146 83)))"
    zone = pour("GND", "F.Cu", (143, 79, 153, 84)).replace(ZONE, uid("holed"))
    [row] = _propose(made(zone[:-1] + ring + ")"), {"zone": uid("holed"), "pitch": 1}, detail=True)["grids"]
    assert row["vias"] and not [p for p in row["via_points"] if 146 < p["x"] < 150 and 80 < p["y"] < 83]


def test_a_via_over_the_rim_of_the_outline_is_left_out(made) -> None:
    rim = _free(outline=[[143, 79], [147, 79], [147, 83], [143, 83]])  # a pitch of 2 puts points on the outline itself
    assert _propose(made(), rim)["summary"] == {"points": 9, "vias": 1, "left_out": {"outline": 8}}


def test_pad_distance_is_from_edge_to_edge_and_counts_pads_of_the_other_side(made) -> None:
    """One point, 2.2 mm from the centre of a 1 mm pad on B.Cu: 2.2 - 0.5 - 0.3 = 1.4 mm."""
    pcb = made(smd("U1", net="GND", at=(145, 83.2), layer="B"))
    one = _free(outline=[[144, 80], [146, 80], [146, 82], [144, 82]], pitch=5)
    assert _propose(pcb, one | {"pad_distance": 1.39})["summary"]["vias"] == 1
    assert _propose(pcb, one | {"pad_distance": 1.41})["summary"]["left_out"] == {"pad_distance": 1}


def test_pad_distance_counts_a_hole_without_copper(made) -> None:
    hole = smd("H1", net="", at=(145, 83.2)).replace("smd circle", "np_thru_hole circle").replace("(size 1.0 1.0)", "(size 1.0 1.0) (drill 1.0)")
    one = _free(outline=[[144, 80], [146, 80], [146, 82], [144, 82]], pitch=5, pad_distance=1.41)
    assert _propose(made(hole), one)["summary"]["left_out"] == {"pad_distance": 1}


def test_the_rules_of_the_board_leave_points_out(made) -> None:
    pcb = made(keepout((143, 78.6, 148, 84.5), "vias", "B.Cu"))
    [row] = _propose(pcb, _free(), detail=True)["grids"]
    assert row["left_out"]["rules"] and all(p["x"] > 148 for p in row["via_points"])


def test_a_grid_keeps_off_the_vias_of_the_grid_before_it(made) -> None:
    pcb = made()
    first, second = _propose(pcb, _free(), _free())["grids"]
    assert first["vias"] and second["vias"] == 0 and second["left_out"]["planned"] == first["vias"]


def test_a_zone_grid_joins_a_layer_of_the_zone(tmp_path: Path) -> None:
    """A zone on In1.Cu whose fill a rule area keeps out, between GND fill on both outer layers: a via there would join those two and not the zone."""
    box = (143, 79, 153, 84)
    pcb = _filled(tmp_path, *BOTH, pour("GND", "In1.Cu", box), keepout(box, "copperpour", "In1.Cu"), four_layers=True)
    assert set(_propose(pcb, {"zone": uid("zoneGNDIn1.Cu")})["summary"]["left_out"]) == {"outline", "no_fill"}
    assert _propose(pcb, _free())["grids"][0]["joins"].keys() == {"F.Cu + B.Cu"}
    assert set(_propose(pcb, {"zone": uid("zoneGNDIn1.Cu"), "outside_fill": True})["summary"]["left_out"]) == {"outline", "no_fill_after_refill"}


def test_a_spike_in_the_outline_of_a_zone_does_not_switch_the_rim_off(made) -> None:
    zone = pour("GND", "F.Cu", (143, 79, 153, 84)).replace(ZONE, uid("spike")).replace("(xy 143 84)", "(xy 148 84) (xy 148 86) (xy 148 84) (xy 143 84)")
    [row] = _propose(made(zone), {"zone": uid("spike"), "pitch": 1}, detail=True)["grids"]
    assert row["left_out"]["outline"] == 30 and {p["y"] for p in row["via_points"]} == {80, 81, 82, 83}


# ------------------------------------------------- fill that reaches no pad, and grids side by side

LEFT, RIGHT = (137, 78.5, 146, 96.5), (148, 79, 158, 84)  # J1 has a GND pad in LEFT; RIGHT holds none


def _named(text: str, name: str) -> str:
    return re.sub(r'\(uuid "[^"]*"\)', f'(uuid "{uid(name)}")', text)


def test_fill_that_reaches_no_pad_gets_no_vias(tmp_path: Path) -> None:
    """KiCad keeps the fill of the two pours on the right, which have no pad; vias between them would be a new open piece of GND."""
    pcb = _filled(tmp_path, *[_named(pour("GND", la, box), f"{la}{box}") for la in ("F.Cu", "B.Cu") for box in (LEFT, RIGHT)])
    [row] = (found := _propose(pcb, _free(outline=[[138, 80], [157, 80], [157, 83], [138, 83]]), detail=True))["grids"]
    assert row["vias"] and all(p["x"] < 146 for p in row["via_points"]) and "reaches no track" in found["reasons"]["no_pad"]
    assert {p["reason"] for p in row["left_out_points"] if p["x"] > 149} == {"no_pad"}
    done = psv.confirm_pad_stitching_vias(pcb, found["revision_token"])
    assert done["status"] == "stitched", done


def test_a_pour_without_a_pad_that_holds_a_via_or_a_track_gets_vias(tmp_path: Path) -> None:
    """KiCad counts that piece of the net as open already, so more vias open nothing (kicad-cli 10.0.9: the confirm passes for each)."""
    pcb = _filled(tmp_path, pour("GND", "F.Cu", RIGHT), pour("GND", "B.Cu", RIGHT))
    assert set(_propose(pcb, _free())["summary"]["left_out"]) == {"outline", "no_fill", "no_pad"}
    for text in (f'(via (at 157 83) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "GND") (uuid "{uid("there")}"))', _named(seg("GND", (156, 83), (157, 83))[0], "there").replace("(net 3)", '(net "GND")'),
                 f'(arc (start 156 82.6) (mid 156.5 82.8) (end 157 82.6) (width 0.25) (layer "F.Cu") (net "GND") (uuid "{uid("there")}"))'):
        other = copy_fixture(pcb.parent, tmp_path / text[1:4]) / pcb.name
        root = write_layer.load(other)
        root.append(parse_string(text))
        write_layer.save(root, other)
        found = _propose(other, _free())
        assert found["summary"]["vias"] and "no_pad" not in found["summary"]["left_out"], text


def test_an_island_of_a_zone_with_pads_elsewhere_reaches_no_pad(tmp_path: Path) -> None:
    keep = [t.replace("(fill yes", "(fill yes (island_removal_mode 1)") for t in BOTH]
    pcb = _filled(tmp_path, *keep, *CUT_OFF, *[t.replace("F.Cu", "B.Cu") for t in _other_uuids(CUT_OFF)])
    found = _propose(pcb, {"outline": [[144, 80.5], [149, 80.5], [149, 83], [144, 83]], "net": "GND", "pitch": 1.5})
    assert set(found["summary"]["left_out"]) == {"outline", "no_pad"}, found


def _other_uuids(texts: list[str]) -> list[str]:
    return [_named(t, f"other{i}") for i, t in enumerate(texts)]


@pytest.mark.parametrize("track", [[], seg("GND", (147.5, 82.8), (148.5, 82.8))], ids=["bare", "with-a-track"])
def test_a_via_that_is_kept_does_not_lean_on_one_that_is_left_out(tmp_path: Path, track: list[str]) -> None:
    """The island on B.Cu comes back because the left via touches the pour with the pad on F.Cu. That via does not lie in it, so it is left out,
    and the right one, between the island and a pour without a pad, has lost its way. A track there changes nothing: it does not make KiCad keep the island."""
    pcb = _filled(tmp_path, pour("GND", "B.Cu"), *[t.replace("F.Cu", "B.Cu") for t in CUT_OFF], pour("GND", "F.Cu", LEFT), _named(pour("GND", "F.Cu", (147, 80.2, 149.4, 83.3)), "right"), *track)
    found = _propose(pcb, _free(outline=[[145.6, 81], [148.6, 81], [148.6, 82], [145.6, 82]], outside_fill=True), fill=_kept_then_filled())
    assert found["status"] == "incomplete" and found["summary"]["left_out"] == {"no_fill_after_refill": 1, "no_pad_after_refill": 1}, found


def test_a_via_that_loses_its_way_with_one_left_out_goes_too() -> None:
    """No pad: the first via reaches the track only through the second, whose fill came with it and which goes for want of a pad."""
    left, right = shapely.box(4, 0, 10, 4), shapely.box(0, 0, 3, 4)
    pieces = {("GND", "F.Cu"): [("fill", shapely.box(0, 0, 10, 4))], ("GND", "B.Cu"): [("fill", right), ("fill", left), ("track", shapely.box(8, 1, 9, 2))]}
    copper = SimpleNamespace(shapes=pieces, board=SimpleNamespace(layers=["F.Cu", "B.Cu"], items={"fill": SimpleNamespace(kind="zone"), "track": SimpleNamespace(kind="track")}))
    vias = [{"x": x, "y": 2.0, "size": 0.6, "on_fill_of": ["F.Cu", "B.Cu"]} for x in (1.0, 6.0)]
    vias[1]["fill_came_with_via"] = True
    grid = {"net": "GND", "vias": vias, "left_out": []}
    vg._check_pads(copper, [grid])
    assert grid["vias"] == [] and [p["reason"] for p in grid["left_out"]] == ["no_pad_after_refill", "no_pad"]


def test_points_that_are_only_tried_do_not_block_a_later_grid(made) -> None:
    first, second = _propose(made(), _free(net="VCC", outside_fill=True), _free())["grids"]
    assert first["vias"] == 0 and first["left_out"]["planned"] == second["vias"] == 12


def test_the_vias_of_one_grid_do_not_block_each_other(made) -> None:
    """Rings 0.1 mm apart, nearer than the clearance, which does not count within a net; some points lie outside the fill."""
    far = _free(outline=[[156, 91], [160, 91], [160, 95], [156, 95]])
    _far, row = _propose(made(), far, _free(outline=[[143, 78], [146, 78], [146, 81], [143, 81]], pitch=0.7, outside_fill=True))["grids"]
    assert row["vias"] and row["left_out"]["no_fill_after_refill"] and "planned" not in row["left_out"]


def test_a_way_to_the_pad_that_another_grid_takes_does_not_count(tmp_path: Path) -> None:
    """GND on F.Cu has no pad; only its vias to the right pour of B.Cu lead to one, and the VCC grid takes their places."""
    f, b, right = (143, 79, 153, 84), (143, 79, 147, 84), (149, 79, 160, 96)
    pcb = _filled(tmp_path, pour("GND", "F.Cu", f), _named(pour("GND", "B.Cu", b), "b"), _named(pour("GND", "B.Cu", right), "right"),
                  pour("VCC", "In1.Cu"), pour("VCC", "In2.Cu"), four_layers=True)
    alone = _propose(pcb, _free())["grids"][0]
    assert alone["vias"] and "no_pad" not in alone["left_out"]
    vcc, gnd = _propose(pcb, _free(net="VCC", outline=[[149, 79], [153, 79], [153, 84], [149, 84]], pitch=0.9), _free())["grids"]
    assert vcc["vias"] and gnd["vias"] == 0 and gnd["left_out"]["planned"] and gnd["left_out"]["no_pad"]
    place = _free(outline=[[143, 79], [146.5, 79], [146.5, 84], [143, 84]])
    gnd, vcc = _propose(pcb, place, place | {"net": "VCC"})["grids"]  # vias that reach no pad take no place either
    assert gnd["left_out"]["no_pad"] and vcc["vias"] == gnd["left_out"]["no_pad"]


# --------------------------------------------------------------------------- what is refused by name


@pytest.mark.parametrize(("spec", "reason"), [
    ({}, "needs either zone or outline"),
    (_free(zone=ZONE), "needs either zone or outline"),
    ({"outline": FREE}, "so it needs net"),
    ({"zone": ZONE, "net": "GND"}, "leave net out"),
    (_free(size=0.6000001), "size with more than 6 decimals"),
    (_free(pitch=2.0000001), "pitch with more than 6 decimals"),
    (_free(pad_distance=-0.1), "pad_distance must not be negative"),
    (_free(drill=0.6), "drill must be smaller than size"),
    (_free(pitch=0.5), "pitch must be at least size"),
    (_free(pich=1), "pich"),
    (_free(outside_fill="yes"), "true or false"),
], ids=lambda v: v if isinstance(v, str) else "")
def test_a_wrong_call_is_refused(made, spec: dict, reason: str) -> None:
    _refused(_propose(made(), spec), reason, status="error")


def test_the_number_of_grids_is_limited(made) -> None:
    _refused(_propose(made(), *[_free()] * (vg.MAX_GRIDS + 1)), "at most 20 grids", status="error")


@pytest.mark.parametrize(("spec", "reason"), [
    ({"zone": "x"}, "0 zones have the uuid 'x'"),
    ({"zone": uid("keep(150, 90, 152, 92)vias")}, "it is a keepout"),
    ({"zone": uid("drop")}, "it is a teardrop"),
    ({"zone": uid("bare")}, "it has no net"),
    (_free(net="GMD"), "no net 'GMD'"),
    (_free(outline=[[143, 79], [153, 84], [153, 79], [143, 84]]), "crosses itself"),
    (_free(size=0.45), "via_diameter 0.45 mm, and the board's min_via_diameter asks for at least 0.5"),
    (_free(drill=0.2), "hole_size 0.2 mm"),
    (_free(size=0.6, drill=0.5), "annular_width 0.05 mm"),
    (_free(size=0.7, drill=0.5, pitch=0.7), "between the holes 0.2 mm, and the board's min_hole_to_hole asks for at least 0.25 mm"),
], ids=["unknown", "keepout", "teardrop", "no-net", "net", "crossed", "diameter", "hole", "ring", "holes"])
def test_what_the_board_does_not_allow_is_refused(made, spec: dict, reason: str) -> None:
    small = pour("GND", "F.Cu", (150, 90, 152, 92))
    drop = small.replace(ZONE, uid("drop")).replace("(hatch", "(attr (teardrop (type padvia))) (hatch")
    bare = small.replace(ZONE, uid("bare")).replace('(net 3) (net_name "GND")', '(net 0) (net_name "")')
    before = (pcb := made(keepout((150, 90, 152, 92), "vias"), drop, bare)).read_bytes()
    _refused(_propose(pcb, spec), "grids[0]: ", reason)
    assert pcb.read_bytes() == before


def test_an_output_folder_that_would_hit_the_project_is_refused(made) -> None:
    pcb = made()
    found = vg.propose_via_grid(pcb, [SPEC | _free()], output_dir=pcb.parent, fill=_kept)
    assert found["status"] == "error" and found["revision_token"] is None, found


def test_one_refused_grid_refuses_the_call_and_every_one_is_named(made) -> None:
    _refused(_propose(made(), _free(), _free(net="x"), {"zone": "y"}), "grids[1]", "grids[2]")


def test_two_zones_with_one_uuid_are_refused(made) -> None:
    _refused(_propose(made(pour("GND", "F.Cu", (138, 92, 142, 96))), {"zone": ZONE}), "2 zones have the uuid")


def test_too_many_points_are_refused_before_they_are_made(made) -> None:
    pcb = made(rules={"min_via_diameter": 0, "min_through_hole_diameter": 0, "min_via_annular_width": 0, "min_hole_to_hole": 0})
    small = {"size": 0.02, "drill": 0.01, "pitch": 0.02}
    _refused(_propose(pcb, _free(**small)), "more than the 10000 left")
    _refused(_propose(pcb, _free(**small | {"pitch": 0.08, "outline": FREE[:3]}), _free(**small | {"pitch": 0.1})), "grids[1]: pitch 0.1 gives 5151 points over the outline, more than the 2062")


RULE = '(rule "r" {} (constraint {}))'


@pytest.mark.parametrize(("dru", "reason"), [
    (RULE.format(VIA, "via_diameter (min 0.8mm)"), "custom rule 'r' (via_diameter) asks for at least 0.8 mm"),
    (RULE.format("(condition \"A.Type != 'Pad'\")", "hole_size (min 0.4mm)"), "custom rule 'r' (hole_size) asks for at least 0.4 mm"),
    (RULE.format("(condition \"A.NetName == 'GND'\")", "annular_width (max 0.1mm)"), "custom rule 'r' (annular_width) asks for at most 0.1 mm"),
    (RULE.format(VIA, "disallow via"), "custom rule 'r' disallows vias of net GND"),
    (RULE.format(VIA, "disallow hole"), "disallows vias of net GND"),
    (RULE.format("(severity exclusion) " + VIA, "via_diameter (min 0.8mm)"), "asks for at least 0.8 mm"),
    (RULE.format("(condition \"A.Type == 'Via' && B.Type == 'Via'\")", "hole_to_hole (min 3mm)"), "custom rule 'r' (hole_to_hole) asks for at least 3.0 mm"),
    (RULE.format("(condition \"A.insideArea('x')\")", "via_diameter (min 0.8mm)") + RULE.format(VIA, "via_diameter (min 0.7mm)").replace('"r"', '"s"'), "custom rule 's' (via_diameter) asks for at least 0.7 mm"),
    (RULE.format("", "disallow track through_via"), "disallows vias of net GND"),
], ids=["min", "not-a-pad", "max", "disallow", "disallow-hole", "exclusion", "hole-to-hole", "last-that-holds", "disallow-more"])
def test_a_custom_rule_that_holds_for_every_via_refuses(made, dru: str, reason: str) -> None:
    _refused(_propose(made(dru=dru), _free()), reason)


@pytest.mark.parametrize(("dru", "note"), [
    (RULE.format("(condition \"A.Type == 'Pad'\")", "hole_size (min 0.4mm)"), ""),
    (RULE.format("(severity warning) " + VIA, "via_diameter (min 0.8mm)"), ""),
    (RULE.format("(condition \"A.NetName == 'VCC'\")", "disallow via"), ""),
    (RULE.format("", "disallow track"), ""),
    (RULE.format(VIA, "via_diameter (min 0.8mm)") + RULE.format(VIA, "via_diameter (min 0.3mm)").replace('"r"', '"s"'), ""),
    (RULE.format("(condition \"A.insideArea('x')\")", "via_diameter (min 0.8mm)"), "depends on a custom rule for via_diameter"),
    (RULE.format("(layer inner) " + VIA, "via_diameter (min 0.8mm)"), "depends on a custom rule for via_diameter"),
    (RULE.format("(condition \"A.Type == 'Pad' && B.Type == 'Pad'\")", "hole_to_hole (min 3mm)"), ""),
    (RULE.format("(condition \"A.insideArea('x')\")", "disallow via"), "disallows vias on a condition"),
    (RULE.format("", "via_count (max 2)"), "limits the number of vias"),
], ids=["pads", "warning", "other-net", "tracks", "later-rule-counts", "unread", "layer", "holes-of-pads", "unread-disallow", "count"])
def test_a_custom_rule_that_may_not_hold_is_named_not_refused(made, dru: str, note: str) -> None:
    found = _propose(made(dru=dru), _free())
    assert found["status"] == "proposed", found
    assert (note in " ".join(found["not_measured"])) if note else not found["not_measured"], found["not_measured"]


def test_a_custom_rule_can_lower_the_minimum_of_the_board(made) -> None:
    """kicad-cli 10.0.9 takes the value of the rule in place of the board's."""
    assert _propose(made(dru=RULE.format(VIA, "via_diameter (min 0.3mm)") + RULE.format(VIA, "annular_width (min 0.05mm)").replace('"r"', '"s"')), _free(size=0.45))["status"] == "proposed"


def test_a_rule_that_is_not_read_may_lower_the_minimum_and_is_named(made) -> None:
    found = _propose(made(dru=RULE.format("(condition \"A.Type == 'Vi*'\")", "via_diameter (min 0.3mm)")), _free(size=0.49, drill=0.3))
    _refused(found, "annular_width 0.095 mm, and the board's min_via_annular_width")
    assert "via_diameter" not in found["reason"]
    found = _propose(made(name="second", dru=RULE.format("(condition \"A.Type == 'Vi*'\")", "hole_to_hole (min 0.1mm)")), _free(pitch=0.6, drill=0.4))
    assert found["status"] == "proposed" and "min_hole_to_hole asks for at least 0.25 mm" in found["not_measured"][0], found


def test_a_project_that_ignores_a_check_is_refused_before_the_plan(made) -> None:
    _refused(_propose(made(severities={"hole_to_hole": "ignore"}), _free()), "did not run: hole_to_hole")


def test_a_check_that_may_be_ignored_does_not_refuse(made) -> None:
    assert _propose(made(severities={"copper_sliver": "ignore"}), _free())["status"] == "proposed"


def test_files_that_are_missing_or_change_give_no_token(made) -> None:
    pcb = made()

    def changing(_copy) -> None:
        drift(pcb)
    _refused(_propose(pcb, _free(), fill=changing), "changed while it was read", status="incomplete")

    def broken(_copy) -> None:
        raise RuntimeError("kicad-cli is gone")
    _refused(_propose(pcb, _free(), fill=broken), "kicad-cli is gone", status="incomplete")
    _refused(_propose(pcb.with_name("no.kicad_pcb"), _free()), "file not found", status="error")
    pcb.with_suffix(".kicad_pro").unlink()
    found = _propose(pcb, _free())
    assert found["code"] == "project_file_missing" and found["revision_token"] is None


# --------------------------------------------------------------------------- the confirm names the grid


def _second(change):
    """A DRC with no finding for the baseline, and ``change`` of it for the board with the vias."""
    calls = []

    def drc(_pcb) -> dict:
        calls.append(1)
        empty = {"violations": [], "unconnected_items": [], "ignored_checks": []}
        return empty | (change if len(calls) == 2 else {})
    return drc


def test_a_refusal_of_the_confirm_names_the_grid_and_what_to_change(made) -> None:
    pcb = made()
    found = _propose(pcb, _free())
    done = psv.confirm_pad_stitching_vias(pcb, found["revision_token"], fill=_kept, drc=_second({"violations": [ERROR]}))
    assert done["code"] == "write_not_verified" and "Change the grid" in done["reason"] and "exclude_pads" not in done["reason"], done
    assert not Path(found["output_pcb"]).parent.exists()


def test_a_via_of_a_grid_written_other_than_planned_is_refused(made, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb, real = made(), psv._via_node
    found = _propose(pcb, _free(outline=[[144, 80], [146, 80], [146, 82], [144, 82]], pitch=5))
    monkeypatch.setattr(psv, "_via_node", lambda v, net, uid: real(v | {"drill": 0.2}, net, uid))
    done = psv.confirm_pad_stitching_vias(pcb, found["revision_token"], fill=_kept, drc=_second({}))
    assert done["code"] == "write_not_verified" and "via of grids[0] at 145.0, 81.0" in str(done["mismatches"]), done
    assert found["summary"]["vias"] == 1 and not Path(found["output_pcb"]).parent.exists()
