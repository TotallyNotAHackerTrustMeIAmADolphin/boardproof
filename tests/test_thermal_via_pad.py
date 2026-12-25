"""propose/confirm_thermal_via_pads (src/boardproof/thermal_via_pad.py; GitHub issue 467)."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.client.client import Client

from boardproof import footprint_library_update as flu
from boardproof import pad_vias, raw_geometry, write_layer
from boardproof import thermal_via_pad as tv
from boardproof.server import build_server
from boardproof.toolsets.library import _register_one
from tests.test_copper_width import board, uid
from tests.test_pad_vias import ep, hole

SPEC = {"footprint": "EP", "pad": "9", "drill_mm": 0.3, "diameter_mm": 0.6, "pitch_mm": [1.2, 1.0]}
PIN = '(pad "1" smd rect (at -4 0) (size 1 1) (layers "F.Cu" "F.Mask" "F.Paste") {net} {uid})'


def project(tmp_path: Path, *pads: str, items: str = "", placed: str = "100 80", name: str = "EP") -> Path:
    """A project with the library footprint EP (default: a 4 x 5 mm exposed pad and one pin) and one placed copy U1."""
    pads = pads or (ep("4 5"),)
    body = " ".join([*pads, PIN.format(net="", uid=uid())])
    turn = placed.split()[2] if len(placed.split()) > 2 else "0"
    copy = (f'(footprint "project_parts:{name}" (layer "F.Cu") {uid()} (at {placed}) (property "Reference" "U1" (at 0 0 0) (layer "F.SilkS") {uid()}) '
            f'(property "Value" "EP" (at 0 0 0) (layer "F.Fab") {uid()}) (attr smd) '
            f'(pad "9" smd rect (at 0 0 {turn}) (size 4 5) (layers "F.Cu" "F.Mask" "F.Paste") (net 3 "GND") {uid()}) '
            f'(pad "1" smd rect (at -4 0 {turn}) (size 1 1) (layers "F.Cu" "F.Mask" "F.Paste") (net 1 "VCC") {uid()}))')
    pcb = board(tmp_path, copy)
    pretty = pcb.parent / "lib" / "project_parts.pretty"
    pretty.mkdir(parents=True)
    root = parse_string(f'(footprint "{name}" (version 20260206) (generator "pcbnew") (generator_version "10.0") (layer "F.Cu") '
                        f'(property "Reference" "REF**" (at 0 0 0) (layer "F.SilkS") {uid()}) (property "Value" "EP" (at 0 0 0) (layer "F.Fab") {uid()}) '
                        f'(attr smd) {items} {body})')
    write_layer.save(root, pretty / f"{name}.kicad_mod")
    registered = _register_one(pcb.parent, pretty, "fp", "project_parts")
    assert registered["status"] != "error", registered
    return pcb


def files(root: Path) -> dict:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def propose(pcb: Path, tmp_path: Path, **change) -> dict:
    return tv.propose_thermal_via_pads(pcb, [SPEC | change], output_dir=tmp_path / "out")


def written(pcb: Path, tmp_path: Path, **change) -> dict:
    found = propose(pcb, tmp_path, **change)
    assert found["status"] == "proposed", found
    result = tv.confirm_thermal_via_pads(pcb, found["revision_token"])
    assert result["status"] == "written", result
    return result


def pads_of(result: dict) -> list:
    root = write_layer.load(Path(result["output_pcb"]).parent / "lib" / "project_parts.pretty" / "EP.kicad_mod")
    return [raw_geometry.read_pad(n, (0.0, 0.0), 0.0, "EP", None) for n in root.children if n.name == "pad"]


def test_the_covered_layout_as_planned_and_as_plotted(tmp_path: Path) -> None:
    pcb = project(tmp_path)
    before = files(pcb.parent)
    result = written(pcb, tmp_path)
    [row] = result["pads"]
    assert (row["columns"], row["rows"], row["vias"]) == (3, 5, 15)
    pads = pads_of(result)
    vias = [p for p in pads if p.kind == "thru_hole"]
    assert {p.number for p in vias} == {"9"} and {p.layers for p in vias} == {("*.Cu",)}
    assert sorted({p.at_mm[0] for p in vias}) == [-1.2, 0.0, 1.2] and sorted({p.at_mm[1] for p in vias}) == [-2.0, -1.0, 0.0, 1.0, 2.0]
    [copper] = [p for p in pads if p.number == "9" and p.kind == "smd"]
    assert copper.layers == ("F.Cu",) and copper.size_mm == (4.0, 5.0)  # the copper stays whole
    windows = [p for p in pads if p.number == ""]
    assert sorted(p.at_mm[0] for p in windows) == [-1.75, -0.6, 0.6, 1.75]
    assert not any("B.Cu" in p.layers for p in pads if p.kind == "smd")  # no back patch
    [plot] = result["measured_in_kicads_plot"]
    assert plot["mask_state"] == {"front": {"covered": 15}, "back": {"covered": 15}} and plot["under_paste"] == 0
    assert plot["smallest_gap_covered_hole_to_opening_mm"] == pytest.approx(0.15, abs=0.001)
    assert files(pcb.parent) == before


@pytest.mark.parametrize("placed", ["100 80", "100 85 30"])
def test_the_placed_copy_follows_with_the_library_update_and_the_check_agrees(tmp_path: Path, placed: str) -> None:
    pcb = project(tmp_path, placed=placed)
    result = written(pcb, tmp_path)
    assert "U1" in result["note"]
    new = Path(result["output_pcb"])
    found = flu.propose_library_footprint_update(new, "U1", output_dir=tmp_path / "updated")
    assert found["status"] == "proposed", found
    updated = flu.confirm_library_footprint_update(new, found["revision_token"])
    assert "output_pcb" in updated, updated
    report = pad_vias.check_vias_in_pads(updated["output_pcb"])
    assert report["status"] == "none_found", report
    [row] = report["pads"]
    assert row["holes"] == 15 and row["free_vias"] == 0 and row["mask_state"]["front"] == {"covered": 15}


def test_the_open_layout_keeps_paste_off_the_holes(tmp_path: Path) -> None:
    result = written(project(tmp_path), tmp_path, layout="open", back_mask="open")
    [plot] = result["measured_in_kicads_plot"]
    assert plot["mask_state"] == {"front": {"open": 15}, "back": {"open": 15}} and plot["under_paste"] == 0
    [copper] = [p for p in pads_of(result) if p.number == "9" and p.kind == "smd"]
    assert copper.layers == ("F.Cu",)
    [opening] = [p for p in pads_of(result) if p.layers == ("F.Mask",)]
    assert opening.size_mm == (4.0, 5.0)


def test_the_boards_own_margins_do_not_open_the_strips(tmp_path: Path) -> None:
    pcb = project(tmp_path)
    root = write_layer.load(pcb)
    setup = next(c for c in root.children if c.name == "setup")
    for name in ("pad_to_mask_clearance", "pad_to_paste_clearance"):
        for old in [c for c in setup.children if c.name == name]:
            setup.children.remove(old)
        setup.children.insert(0, parse_string(f"({name} 0.2)"))
    write_layer.save(root, pcb)
    [plot] = written(pcb, tmp_path)["measured_in_kicads_plot"]
    assert plot["smallest_gap_covered_hole_to_opening_mm"] == pytest.approx(0.15, abs=0.001)


def test_paste_coverage_is_the_share_of_the_pad(tmp_path: Path) -> None:
    result = written(project(tmp_path), tmp_path, paste_coverage_pct=40)
    assert result["pads"][0]["paste_pct_of_solder_area"] == 40.0
    assert result["measured_in_kicads_plot"][0]["paste_opening_mm2"] == pytest.approx(0.4 * 20, abs=0.01)
    assert "is not possible" in propose(project(tmp_path / "b"), tmp_path / "b", paste_coverage_pct=90)["refused"][0]["reason"]


def test_a_turned_roundrect_pad_and_a_count(tmp_path: Path) -> None:
    pcb = project(tmp_path, ep("4 2", at="0.5 0.2 30", shape="roundrect", extra="(roundrect_rratio 0.1)"))
    spec = {k: v for k, v in SPEC.items() if k != "pitch_mm"} | {"count": [2, 2]}
    found = tv.propose_thermal_via_pads(pcb, [spec], output_dir=tmp_path / "out")
    result = tv.confirm_thermal_via_pads(pcb, found["revision_token"])
    assert result["status"] == "written", result
    assert result["pads"][0]["pitch_mm"] == [3.2, 1.2]
    vias = [p.at_mm for p in pads_of(result) if p.kind == "thru_hole"]
    want = raw_geometry.place((0.5, 0.2), 30.0, (1.6, 0.6))
    assert min(math.dist(v, want) for v in vias) < 1e-5


def test_old_windows_go_and_old_vias_only_when_asked(tmp_path: Path) -> None:
    old = (ep("4 5", '"F.Cu" "F.Mask"'), ep("1 1", '"F.Paste"', number=""), hole(0, 0), hole(1, 1))
    assert "2 plated holes" in propose(project(tmp_path / "a", *old), tmp_path / "a")["refused"][0]["reason"]
    result = written(project(tmp_path / "b", *old), tmp_path / "b", replace_existing_vias=True)
    assert (result["pads"][0]["replaced_vias"], result["pads"][0]["replaced_windows"]) == (2, 1)
    assert sum(p.kind == "thru_hole" for p in pads_of(result)) == 15


def test_a_plated_hole_is_a_via_whatever_its_layers_say(tmp_path: Path) -> None:
    """KiCad has it on every copper layer (issue 617): what is written is what the same hole on ``*.Cu`` gives."""
    def old(layers: str) -> tuple:
        return ep("4 5", '"F.Cu" "F.Mask"'), ep("1 1", '"F.Paste"', number=""), hole(1, 1, layers=layers)

    def facts(folder: str, layers: str) -> tuple:
        refused = propose(project(tmp_path / folder / "a", *old(layers)), tmp_path / folder / "a")["refused"]
        assert "1 plated holes" in refused[0]["reason"]
        result = written(project(tmp_path / folder / "b", *old(layers)), tmp_path / folder / "b", replace_existing_vias=True)
        assert (result["pads"][0]["replaced_vias"], result["pads"][0]["replaced_windows"]) == (1, 1)
        return result["pads"], [(p.kind, p.number, p.at_mm, p.size_mm, p.layers) for p in pads_of(result)]

    assert facts("front", '"F.Cu"') == facts("all", '"*.Cu"')
    for name, layers in (("mask", '"F.Mask"'), ("outer", '"F&B.Cu" "*.Mask"')):  # KiCad writes other layers back: refused
        pcb = project(tmp_path / name, *old(layers))
        before = files(tmp_path / name)
        found = propose(pcb, tmp_path / name, replace_existing_vias=True)
        assert "KiCad reads its pads differently" in found["refused"][0]["reason"] and found["revision_token"] is None
        assert files(tmp_path / name) == before


def test_an_unplated_hole_with_a_mask_layer_only_is_no_window_to_replace(tmp_path: Path) -> None:
    bare = hole(1, 1, number="", layers='"F.Mask"').replace("thru_hole", "np_thru_hole")
    pcb = project(tmp_path, ep("4 5"), bare)
    before = files(tmp_path)
    found = propose(pcb, tmp_path, replace_existing_vias=True)
    assert found["status"] == "nothing_to_do" and "a hole of pad (unnumbered) lies in the pad" in found["refused"][0]["reason"]
    assert files(tmp_path) == before


@pytest.mark.parametrize("pads, items, change, reason", [
    ((ep("4 5", shape="circle"),), "", {}, "not a plain rect"),
    ((ep("4 5"), ep("4 5", at="10 0")), "", {}, "similar size"),
    ((ep("4 5"),), "", {"pad": "7"}, "no front SMD pad"),
    ((ep("4 5"), hole(0, 0, number="8")), "", {"replace_existing_vias": True}, "a hole of pad 8"),
    ((ep("4 5"), ep("3 1", '"F.Paste"', at="2.5 0", number="")), "", {}, "over its edge"),
    ((ep("4 5"),), '(fp_rect (start 0 0) (end 1 1) (stroke (width 0.1) (type solid)) (fill yes) (layer "F.Mask") (uuid "00000000-0000-4000-8000-00000000abcd"))', {}, "fp_rect on F.Mask"),
    ((ep("4 5"),), "", {"pitch_mm": 0.5}, "overlap"),
    ((ep("4 5"),), "", {"pitch_mm": 0.7}, "between two via strips"),
    ((ep("4 5"),), "", {"diameter_mm": 4.5}, "does not fit"),
    ((ep("0.8 0.8"),), "", {}, "no window"),
    ((ep("4 5"),), "", {"footprint": "NOPE"}, "is not in"),
])
def test_what_cannot_take_the_vias_is_refused_with_its_reason(tmp_path: Path, pads, items, change, reason) -> None:
    pcb = project(tmp_path, *pads, items=items)
    before = files(tmp_path)
    found = propose(pcb, tmp_path, **change)
    assert found["status"] == "nothing_to_do" and found["revision_token"] is None
    assert reason in found["refused"][0]["reason"]
    assert files(tmp_path) == before


@pytest.mark.parametrize("change", [
    {"count": 3}, {"drill_mm": 0.6}, {"drill_mm": -1}, {"diameter_mm": math.nan}, {"pitch_mm": 0}, {"pitch_mm": [1, 2, 3]}, {"layout": "tented"},
    {"back_mask": "x"}, {"strip_mm": 0.35}, {"paste_coverage_pct": 0}, {"paste_coverage_pct": 101}, {"edge_clearance_mm": -0.1},
    {"replace_existing_vias": "yes"}, {"tolerance": 1}, {"footprint": "../EP"}, {"footprint": 3}, {"pad": ""},
])
def test_a_bad_request_is_an_error(tmp_path: Path, change: dict) -> None:
    assert propose(project(tmp_path), tmp_path, **change)["status"] == "error"


def test_a_pad_kicad_reads_differently_from_its_text_is_refused(tmp_path: Path) -> None:
    # KiCad takes the last of a repeated token
    pcb = project(tmp_path, ep("4 5", shape="roundrect", extra="(roundrect_rratio 0.1) (roundrect_rratio 0.25)"))
    assert "differently" in propose(pcb, tmp_path)["refused"][0]["reason"]


def test_a_pad_with_two_sizes_is_refused(tmp_path: Path) -> None:
    """Already where the pad is read (issue 570), before its text is compared with KiCad's reading."""
    refused = propose(project(tmp_path, ep("4 5", extra="(size 3 3)")), tmp_path)["refused"]
    assert [r["pad"] for r in refused] == ["9"] and "repeated size" in refused[0]["reason"]


def test_the_proposal_and_every_refusal_write_nothing(tmp_path: Path) -> None:
    pcb = project(tmp_path)
    before = files(tmp_path)
    assert propose(pcb, tmp_path)["pads"][0]["placed_copies"] == ["U1"]
    assert tv.propose_thermal_via_pads(pcb, [])["status"] == "error"
    assert tv.propose_thermal_via_pads(pcb, [SPEC, SPEC])["status"] == "error"
    assert tv.propose_thermal_via_pads(pcb, [SPEC], library_dir="../lib")["status"] == "error"
    assert tv.confirm_thermal_via_pads(pcb, "nope")["status"] == "error"
    assert files(tmp_path) == before


@pytest.mark.parametrize("registered", [True, False])
def test_a_footprint_changed_since_the_proposal_is_refused(tmp_path: Path, registered: bool) -> None:
    pcb = project(tmp_path)
    if not registered:  # the project hash then does not know the library
        (pcb.parent / "fp-lib-table").unlink()
    found = propose(pcb, tmp_path)
    file = pcb.parent / "lib" / "project_parts.pretty" / "EP.kicad_mod"
    root = write_layer.load(file)
    root.append(parse_string(ep("1 1", at="8 0", number="2")))
    write_layer.save(root, file)
    assert tv.confirm_thermal_via_pads(pcb, found["revision_token"])["reason"] == tv._DRIFT
    assert not (tmp_path / "out").exists()


def corrupt_hole(new: list) -> None:
    next(n for n in new if n.children[1].value == "thru_hole").find("at").children[0] = write_layer.number(0.6)


def corrupt_missing(new: list) -> None:
    new.remove(next(n for n in new if n.children[1].value == "thru_hole"))


def corrupt_window(new: list) -> None:
    next(n for n in new if n.children[1].value == "smd").find("size").children[0] = write_layer.number(3.0)


@pytest.mark.parametrize("corrupt", [corrupt_hole, corrupt_missing, corrupt_window])
def test_kicads_plot_refuses_a_footprint_that_is_not_as_planned(tmp_path: Path, monkeypatch, corrupt) -> None:
    """The nodes are wrong before they are written, so only the plot check can see it."""
    real = tv._build

    def broken(*args):
        new = real(*args)
        corrupt(new)
        return new

    monkeypatch.setattr(tv, "_build", broken)
    pcb = project(tmp_path)
    result = tv.confirm_thermal_via_pads(pcb, propose(pcb, tmp_path)["revision_token"])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert not (tmp_path / "out").exists()


def test_a_write_that_changes_another_pad_is_caught(tmp_path: Path, monkeypatch) -> None:
    real = write_layer.save

    def broken(root, path, **kw):
        if root.name == "footprint" and "out" in str(path):
            pin = next(n for n in root.children if n.name == "pad" and n.get_string(0) == "1")
            pin.find("size").children[0] = write_layer.number(1.1)
        return real(root, path, **kw)

    pcb = project(tmp_path)
    found = propose(pcb, tmp_path)
    monkeypatch.setattr(write_layer, "save", broken)
    result = tv.confirm_thermal_via_pads(pcb, found["revision_token"])
    assert result["code"] == "write_not_verified"
    assert any(m["item"] == "pads and other items" for m in result["mismatches"]["items"])


@pytest.mark.asyncio
async def test_the_pair_answers_through_the_server(tmp_path: Path) -> None:
    pcb = project(tmp_path)
    async with Client(build_server()) as client:
        await client.call_tool("load_toolset", {"name": "library"})
        out = await client.call_tool("propose_thermal_via_pads", {"pcb_path": str(pcb), "pads": [SPEC], "output_dir": str(tmp_path / "out")})
        token = json.loads(out.content[0].text)["revision_token"]
        out = await client.call_tool("confirm_thermal_via_pads", {"pcb_path": str(pcb), "revision_token": token})
    result = json.loads(out.content[0].text)
    assert result["status"] == "written" and result["source_pcb"] == str(pcb)


# --- findings of the first review -----------------------------------------------------------------------------------

MASK_DEFINED = (ep("4 6", '"F.Cu"'), ep("4 3", '"F.Mask"', "0 0.5", number=""), ep("3 2", '"F.Paste"', "0 0.5", number=""))


@pytest.mark.parametrize("layout", ["covered", "open"])
def test_a_mask_defined_pad_keeps_its_solder_area(tmp_path: Path, layout: str) -> None:
    count = {k: v for k, v in SPEC.items() if k != "pitch_mm"} | {"count": [2, 3], "layout": layout}
    pcb = project(tmp_path, *MASK_DEFINED)
    found = tv.propose_thermal_via_pads(pcb, [count], output_dir=tmp_path / "out")
    assert found["status"] == "proposed", found
    assert found["pads"][0]["solder_area_mm"] == [4.0, 3.0]
    result = tv.confirm_thermal_via_pads(pcb, found["revision_token"])
    assert result["status"] == "written", result
    for p in pads_of(result):
        if p.number == "":
            (x, y), (w, h) = p.at_mm, p.size_mm
            assert abs(x) + w / 2 <= 2.0 + 1e-6 and -1.0 - 1e-6 <= y - h / 2 and y + h / 2 <= 2.0 + 1e-6, p
    [plot] = result["measured_in_kicads_plot"]
    assert plot["under_paste"] == 0
    # rows at y = -2.6, 0 and 2.6: only the middle one lies in the opening
    assert plot["mask_state"]["front"] == ({"covered": 6} if layout == "covered" else {"covered": 4, "open": 2})


def test_an_opening_that_is_no_rectangle_is_refused(tmp_path: Path) -> None:
    odd = (ep("4 6", '"F.Cu"'), ep("4 1", '"F.Mask"', "0 -2", number=""), ep("1 1", '"F.Mask"', "0 2", number=""))
    assert "not one rectangle" in propose(project(tmp_path, *odd), tmp_path)["refused"][0]["reason"]


def test_an_array_with_one_opening_can_be_generated_again_and_a_divided_one_not(tmp_path: Path) -> None:
    """The windows of a divided opening do not say how large it once was: guessing enlarged or shrank it."""
    again = SPEC | {"pitch_mm": 1.6, "replace_existing_vias": True}
    first = Path(written(project(tmp_path / "a"), tmp_path / "a", layout="open")["output_pcb"])
    found = tv.propose_thermal_via_pads(first, [again], output_dir=tmp_path / "again")
    assert found["pads"][0]["solder_area_mm"] == [4.0, 5.0], found
    assert tv.confirm_thermal_via_pads(first, found["revision_token"])["status"] == "written"
    divided = Path(written(project(tmp_path / "b"), tmp_path / "b")["output_pcb"])
    reason = tv.propose_thermal_via_pads(divided, [again])["refused"][0]["reason"]
    assert "not one rectangle" in reason and "original" in reason


@pytest.mark.parametrize("item, change", [
    ("holes under paste", {"under_paste": 1}),
    ("mask over the holes, back", {"mask_state": {"front": {"covered": 15}, "back": {"open": 15}}}),
    ("mask over the holes, front", {"mask_state": {"front": {"partly_open": 15}, "back": {"covered": 15}}}),
    ("holes in the pad", {"holes": 14}),
    ("unmeasured items", None),
])
def test_each_figure_of_kicads_plot_is_compared(tmp_path: Path, monkeypatch, item: str, change) -> None:
    real = tv._plotted

    def other(*args):
        report, opening = real(*args)
        if len(report["pads"]) == 0 or report["pads"][0]["holes"] == 0:  # the plot of the old pad
            return report, opening
        if change is None:
            report["unmeasured"] = [{"item": "U1.9", "reason": "x"}]
        else:
            report["pads"][0].update(change)
        return report, opening

    monkeypatch.setattr(tv, "_plotted", other)
    pcb = project(tmp_path)
    result = tv.confirm_thermal_via_pads(pcb, propose(pcb, tmp_path)["revision_token"])
    assert result["ok"] is False
    assert [m["item"] for m in result["mismatches"]["items"]] == [f"KiCad's plot: {item}"]


def test_an_offset_opening_of_a_turned_pad_is_found_in_the_pads_own_frame(tmp_path: Path) -> None:
    x, y = raw_geometry.place((0.0, 0.0), 30.0, (0.4, 0.8))
    turned = (ep("4 6", '"F.Cu"', "0 0 30"), ep("3 4", '"F.Mask" "F.Paste"', f"{x} {y} 30", number=""))
    pcb = project(tmp_path, *turned)
    found = tv.propose_thermal_via_pads(pcb, [SPEC | {"pitch_mm": 1.6}], output_dir=tmp_path / "out")
    assert found["pads"][0]["solder_area_mm"] == [3.0, 4.0], found
    result = tv.confirm_thermal_via_pads(pcb, found["revision_token"])
    assert result["status"] == "written", result
    from shapely.geometry import Polygon

    def box(centre, w, h):
        return Polygon([raw_geometry.place(centre, 30.0, p) for p in ((-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2))])

    old = box((x, y), 3, 4).buffer(0.001)
    windows = [p for p in pads_of(result) if p.number == ""]
    assert windows and all(old.contains(box(p.at_mm, *p.size_mm)) for p in windows)


def test_a_copper_pad_without_any_opening_is_refused(tmp_path: Path) -> None:
    assert "no mask opening" in propose(project(tmp_path, ep("4 5", '"F.Cu"')), tmp_path)["refused"][0]["reason"]


def test_an_open_hole_on_the_edge_of_the_opening_is_refused(tmp_path: Path) -> None:
    edge = (ep("4 6", '"F.Cu"'), ep("4 3.6", '"F.Mask" "F.Paste"', number=""))  # vias at y = 1.8, the edge of the opening
    spec = {k: v for k, v in SPEC.items() if k != "pitch_mm"} | {"count": [2, 2], "layout": "open", "edge_clearance_mm": 0.9}
    assert "on the edge of the mask opening" in tv.propose_thermal_via_pads(project(tmp_path, *edge), [spec])["refused"][0]["reason"]


# --- findings of delta review 1 -------------------------------------------------------------------------------------


def set_board_margin(pcb: Path, value: float) -> None:
    root = write_layer.load(pcb)
    setup = next(c for c in root.children if c.name == "setup")
    for old in [c for c in setup.children if c.name == "pad_to_mask_clearance"]:
        setup.children.remove(old)
    setup.children.insert(0, parse_string(f"(pad_to_mask_clearance {value})"))
    write_layer.save(root, pcb)


@pytest.mark.parametrize("pad, board_margin, area", [
    (ep("4 5", extra="(solder_mask_margin -0.8)"), None, [2.4, 3.4]),
    (ep("4 5"), -0.3, [3.4, 4.4]),
    (ep("4 5"), 0.2, [4.0, 5.0]),  # never beyond the copper
])
def test_the_solder_area_is_what_kicad_opens(tmp_path: Path, pad: str, board_margin, area: list) -> None:
    pcb = project(tmp_path, pad)
    if board_margin is not None:
        set_board_margin(pcb, board_margin)
    found = propose(pcb, tmp_path, pitch_mm=2.0)
    assert found["pads"][0]["solder_area_mm"] == pytest.approx(area, abs=0.002), found
    result = tv.confirm_thermal_via_pads(pcb, found["revision_token"])
    assert result["status"] == "written", result
    for p in pads_of(result):
        if p.number == "":
            assert abs(p.at_mm[0]) + p.size_mm[0] / 2 <= area[0] / 2 + 0.002 and abs(p.at_mm[1]) + p.size_mm[1] / 2 <= area[1] / 2 + 0.002


def test_two_windows_with_a_via_between_are_not_one_opening(tmp_path: Path) -> None:
    odd = (ep("4 6", '"F.Cu"'), ep("4 1", '"F.Mask"', "0 -2", number=""), ep("1 1", '"F.Mask"', "0 2", number=""), hole(0, 0))
    assert "not one rectangle" in propose(project(tmp_path, *odd), tmp_path, replace_existing_vias=True)["refused"][0]["reason"]


def test_a_window_larger_than_the_old_opening_is_caught_in_the_plot(tmp_path: Path, monkeypatch) -> None:
    real = tv._layout

    def wider(size, area, spec):
        return real(size, (-2.0, -2.5, 2.0, 2.5), spec)

    pcb = project(tmp_path, ep("4 5", extra="(solder_mask_margin -0.8)"))
    monkeypatch.setattr(tv, "_layout", wider)
    result = tv.confirm_thermal_via_pads(pcb, propose(pcb, tmp_path, pitch_mm=2.0)["revision_token"])
    assert result["ok"] is False
    assert "KiCad's plot: mask opened outside the old opening, mm2" in [m["item"] for m in result["mismatches"]["items"]]


def test_a_narrow_rest_at_the_edge_of_the_opening_between_two_strips_stays_covered(tmp_path: Path) -> None:
    left = (ep("4 6", '"F.Cu"'), ep("1.25 6", '"F.Mask" "F.Paste"', "-1.375 0", number=""))  # x from -2 to -0.75
    spec = {k: v for k, v in SPEC.items() if k != "pitch_mm"} | {"count": [2, 2], "edge_clearance_mm": 0.5}  # strips -1.5 to -0.9
    found = tv.propose_thermal_via_pads(project(tmp_path, *left), [spec])
    assert found["status"] == "proposed" and found["pads"][0]["windows"] == 1, found


def test_a_footprint_with_an_unmeasurable_pad_near_a_hole_is_refused_at_the_proposal(tmp_path: Path) -> None:
    odd = ep("1 1", at="4 0", number="2", shape="trapezoid", extra="(rect_delta 0.2 0)")
    found = propose(project(tmp_path, ep("4 5"), odd, hole(4, 0, number="2")), tmp_path)
    assert "cannot be measured" in found["refused"][0]["reason"]


# --- findings of delta review 2 -------------------------------------------------------------------------------------


@pytest.mark.parametrize("windows", [
    (("3.4 4", "0.3 0"), ("0.6 0.5", "-1.7 0")),  # a tab on the left
    (("4 3", "0 0"), ("3 4", "0 0")),  # square corners cut out
    (("4 4", "0 0.0"), ("0.2 0.2", "0 2.05")),  # a small tab
])
def test_an_opening_with_a_tab_or_cut_corners_is_not_one_rectangle(tmp_path: Path, windows) -> None:
    pads = (ep("4 5", '"F.Cu"'), *(ep(size, '"F.Mask" "F.Paste"', at, number="") for size, at in windows))
    found = propose(project(tmp_path, *pads), tmp_path, pitch_mm=1.6)
    assert found["pads"] == [] and "not one rectangle" in found["refused"][0]["reason"], found


@pytest.mark.parametrize("ratio", [0.05, 0.25, 0.5])
def test_a_rounded_opening_gives_the_rectangle_inside_its_corners(tmp_path: Path, ratio: float) -> None:
    pcb = project(tmp_path, ep("4 5", shape="roundrect", extra=f"(roundrect_rratio {ratio})"))
    inset = 2 * ratio * 4 * (1 - math.sqrt(0.5))
    area = propose(pcb, tmp_path, pitch_mm=1.6)["pads"][0]["solder_area_mm"]
    assert area == pytest.approx([4 - inset, 5 - inset], abs=0.02)


# --- landing: pad forms after issue 543 -----------------------------------------------------------------------------


@pytest.mark.parametrize(("extra", "reason"), [
    ("(drill (offset 0.5 0))", "offset"),
    ("(rect_delta 0.2 0)", "a rect_delta"),
])
def test_an_exposed_pad_whose_copper_is_not_its_plain_rectangle_is_refused(tmp_path: Path, extra: str, reason: str) -> None:
    pcb = project(tmp_path, ep("4 5", extra=extra))
    found = tv.propose_thermal_via_pads(pcb, [SPEC])
    assert found["pads"] == [] and reason in found["refused"][0]["reason"], found


@pytest.mark.parametrize(("window", "reason"), [
    ({"extra": "(drill (offset 3 0))", "at": "-4 0"}, "a drill offset"),  # its copper is over the pad, its (at) is not
    ({"extra": "(rect_delta 0.2 0)", "shape": "trapezoid"}, "a rect_delta"),
    ({"size": "3 1", "shape": "circle"}, "a round shape with unequal sizes"),  # KiCad draws the diameter 3
    ({"extra": "(odd 1)"}, "a odd"),
    ({"size": "3 1", "shape": "custom"}, "a round shape with unequal sizes"),  # a round anchor is KiCad's default
    ({"size": "3 1", "shape": "custom", "extra": "(options (clearance outline) (anchor circle)) (primitives)"}, "a round shape with unequal sizes"),
    ({"shape": "custom", "extra": "(options (clearance outline) (anchor rect)) (primitives (gr_line (start 0 0) (end 3 0) (width 0.2)))"}, "a custom pad"),
])
def test_a_mask_window_whose_area_is_not_its_plain_rectangle_is_refused(tmp_path: Path, window: dict, reason: str) -> None:
    window = {"size": "2 2", "at": "0 0"} | window
    root = parse_string(f'(footprint "EP" {ep(window.pop("size"), chr(34) + "F.Mask" + chr(34), window.pop("at"), number="", **window)})')
    node = root.find("pad")
    with pytest.raises(tv._Refuse, match=reason):
        tv._bounding(node, raw_geometry.read_pad(node, (0.0, 0.0), 0.0, "footprint", None))


@pytest.mark.parametrize(("shape", "size", "extra", "box"), [
    ("rect", "2 1", "", (0, -0.5, 2, 0.5)),
    ("roundrect", "2 1", "(roundrect_rratio 0.25)", (0, -0.5, 2, 0.5)),
    ("circle", "2 2", "", (0, -1, 2, 1)),
    ("custom", "2 1", "(options (clearance outline) (anchor rect)) (primitives)", (0, -0.5, 2, 0.5)),
])
def test_a_plain_or_rounded_window_is_its_rectangle(shape: str, size: str, extra: str, box: tuple) -> None:
    root = parse_string(f'(footprint "EP" {ep(size, chr(34) + "F.Mask" + chr(34), "1 0", number="", shape=shape, extra=extra)})')
    node = root.find("pad")
    assert tv._bounding(node, raw_geometry.read_pad(node, (0.0, 0.0), 0.0, "footprint", None)).bounds == pytest.approx(box)


def test_a_round_custom_window_that_reaches_over_the_pad_edge_is_not_replaced(tmp_path: Path) -> None:
    window = ep("3.6 1", '"F.Mask"', "0 1.5", number="", shape="custom", extra="(options (clearance outline) (anchor circle)) (primitives)")
    found = propose(project(tmp_path, ep("4 5"), window), tmp_path)
    assert found["pads"] == [] and "unequal sizes" in found["refused"][0]["reason"], found


def test_a_drill_offset_on_another_pad_does_not_stop_the_tool(tmp_path: Path) -> None:
    """Issue 624: the (offset x y) node inside (drill ...) is not a size. A plated pad and an SMD pad that states the offset alone."""
    plated = f'(pad "2" thru_hole oval (at 6 0) (size 2 3) (drill oval 0.8 1.2 (offset 0.5 0)) (layers "*.Cu" "*.Mask") {uid()})'
    smd = ep("1 1", at="-7 0", number="3", extra="(drill (offset 0.2 0))")
    result = written(project(tmp_path, ep("4 5"), plated, smd), tmp_path)
    assert result["pads"][0]["vias"] == 15
    kept = {p.number: p.offset_mm for p in pads_of(result) if p.number in ("2", "3")}
    assert kept == {"2": (0.5, 0.0), "3": (0.2, 0.0)}


def test_the_pad_facts_take_the_sizes_of_the_drill_and_refuse_what_is_no_number() -> None:
    def facts(drill: str):
        return tv._pad_facts(parse_string(f'(footprint "f" (pad "1" thru_hole circle (at 0 0) (size 2 2) {drill} (layers "*.Cu")))'))

    assert facts("(drill 1 (offset 0.5 0))") != facts("(drill 1.1 (offset 0.5 0))")
    assert facts("(drill oval 1 1.5 (offset 0.5 0))") != facts("(drill oval 1 1.6 (offset 0.5 0))")
    with pytest.raises(raw_geometry.RawGeometryError, match="'wide' is not a finite number"):
        facts("(drill wide (offset 0.5 0))")
