"""add_traces from pad to pad (issue 925). The board is built here; every expected place is worked out by hand from the
footprint's position and angle, not read back through the code under test."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer
from PIL import Image

from boardproof import board_routing_view, drc_limits, kicad_cli, net_propagation, pin_tracks, track_edit, write_layer
from boardproof.toolsets import diagnostics, routing
from tests import test_courtyard_pad_forms as forms

PROJECT = Path(__file__).parent / "fixtures" / "simple_led.kicad_pro"
ORIGIN = (100.3, 50.4)  # the top left corner of the outline: board-local = page - ORIGIN
CHIP = (20, 10)  # the chip's place, board-local; it is turned by 90 degrees, so its left row lies at the bottom
PINS = [-1.0, -0.6, -0.2, 0.2, 0.6, 1.0]  # 0.4 mm pitch
PARTS = [-2.0, -1.2, -0.4, 0.4, 1.2, 2.0]  # where the fan-out ends, 0.8 mm pitch


def _pad(number, at, size, net, layers="'F.Cu"):
    return ["pad", f"'{number}", "smd", "rect", ["at", *at], ["size", *size], ["layers", layers], *([["net", f"'{net}"]] if net else [])]


def _footprint(ref, at, angle, *pads):
    return ["footprint", "'L:F", ["layer", "'F.Cu"], ["at", *at, angle],
            ["property", "'Reference", f"'{ref}", ["at", 0, 0], ["layer", "'F.SilkS"], ["hide", "yes"]], ["attr", "smd"], *pads]


def _build(path: Path, *more) -> Path:
    page = (ORIGIN[0] + CHIP[0], ORIGIN[1] + CHIP[1])
    chip = _footprint("U4", page, 90, *[_pad(k + 1, (-2.5, y, 90), (0.8, 0.2), f"N{k + 1}") for k, y in enumerate(PINS)])
    # turned by 90 degrees, local (x, y) lands at page (y, -x): pin k is at (CHIP x + PINS[k], CHIP y + 2.5)
    parts = [_footprint(f"R{k + 1}", (page[0] + x, page[1] + 6), 0, _pad(1, (0, 0), (0.5, 0.5), f"N{k + 1}")) for k, x in enumerate(PARTS)]
    layers = ["layers", ["0", "'F.Cu", "signal"], ["2", "'B.Cu", "signal"], ["25", "'Edge.Cuts", "user"]]
    rect = ["gr_rect", ["start", *ORIGIN], ["end", ORIGIN[0] + 40, ORIGIN[1] + 30], ["stroke", ["width", 0.05], ["type", "solid"]],
            ["fill", "no"], ["layer", "'Edge.Cuts"]]
    write_layer.save(forms._node(["kicad_pcb", ["version", 20241229], ["generator", "'pcbnew"], layers, chip, *parts, *more, rect]), path)
    project = json.loads(PROJECT.read_text(encoding="utf-8"))
    project["net_settings"]["classes"][0] |= {"clearance": 0.1, "track_width": 0.127}
    project["board"]["design_settings"]["rules"] |= {"min_clearance": 0.1, "min_track_width": 0.1}
    write_layer.save_project(project, path.with_suffix(".kicad_pro"))
    return path


@pytest.fixture(scope="module")
def tools():
    mcp = MCPServer("test")
    routing.build(mcp)
    diagnostics.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture
def pcb(tmp_path):
    return _build(tmp_path / "b.kicad_pcb")


def _segments(pcb):
    nodes = [n for n in write_layer.load(pcb).children if not n.is_atom and n.name == "segment"]
    return [tuple(tuple(round(float(v) - ORIGIN[i], 6) for i, v in enumerate(n.find(tag).values[:2])) for tag in ("start", "end")) for n in nodes]


FAN = [{"from": f"U4.{k + 1}", "to": f"R{k + 1}.1", "via": [{"dy": 0.8}]} for k in range(len(PINS))]


def test_a_fan_out_of_a_fine_pitch_chip_by_pin_names_has_no_drc_error(tools, pcb):
    result = tools["add_traces"](str(pcb), FAN, detail=True)
    assert result["status"] == "complete", result
    assert result["copper_hits"] == {} and result["without_net"] == 0 and result["defaults_used"] == {}
    first = result["pin_tracks"][0]
    assert (first["net"], first["width_mm"], first["width_from"], first["layer"]) == ("N1", 0.127, "net class Default", "F.Cu")
    # out of the pin, then 45 degrees, then straight into the pad
    assert first["points"] == [[19.0, 12.5], [19.0, 13.3], [18.0, 14.3], [18.0, 16.0]]
    assert _segments(pcb)[:3] == [((19.0, 12.5), (19.0, 13.3)), ((19.0, 13.3), (18.0, 14.3)), ((18.0, 14.3), (18.0, 16.0))]
    report = kicad_cli.run_drc(pcb, refill_zones=False)
    assert [v for v in report["violations"] if v["severity"] == "error"] == [] and report["unconnected_items"] == []


def test_points_steps_and_a_stated_bend(tools, pcb):
    result = tools["add_traces"](str(pcb), [
        {"from": "U4.1", "to": [15, 20], "via": [{"dx": -1, "dy": 1}], "width_mm": 0.2, "bend": "direct"},
        {"from": [30, 20], "to": [33, 21], "net": "N2", "bend": "diagonal_first"}])
    assert [row["points"] for row in result["pin_tracks"]] == [
        [[19.0, 12.5], [18.0, 13.5], [15.0, 20.0]], [[30.0, 20.0], [31.0, 21.0], [33.0, 21.0]]]
    assert [row["width_mm"] for row in result["pin_tracks"]] == [0.2, 0.127]


@pytest.mark.parametrize("spec, words", [
    ({"from": "U4.9", "to": "R1.1"}, "there is no pad 'U4.9'"),
    ({"from": "U4.1", "to": "R2.1"}, "different nets: U4.1 on 'N1', R2.1 on 'N2'"),
    ({"from": "U4.1", "to": "R1.1", "net": "N2"}, "is not the net of the ends"),
    ({"from": "U4.1", "to": "R1.1", "layer": "B.Cu"}, "pad U4.1 has no proven copper on B.Cu"),
    ({"from": "U4.1", "to": "U4.1"}, "has no length"),
    ({"from": "U4.1", "to": "R1.1", "via": [{"dz": 1}]}, "via must be a list"),
    ({"from": "U4.1", "to": "R1.1", "width": 0.2}, "unknown key 'width'"),
    ({"from": "U4.1", "end": [1, 1]}, "lacks the required key 'to'"),
])
def test_what_is_not_proven_refuses_the_whole_call(tools, pcb, spec, words):
    before = pcb.read_bytes()
    result = tools["add_traces"](str(pcb), [FAN[0], spec])
    assert (result["ok"], result["code"]) == (False, "invalid_spec") and words in result["reason"] and "specs[1]" in result["reason"], result
    assert pcb.read_bytes() == before


def test_a_name_of_two_pads_a_pad_on_no_net_and_a_missing_project_refuse(tools, tmp_path):
    more = [_footprint("J1", (ORIGIN[0] + 30, ORIGIN[1] + 20), 0, _pad(1, (0, 0), (1, 1), "N1"), _pad(1, (2, 0), (1, 1), "N1"), _pad(2, (4, 0), (1, 1), ""))]
    pcb = _build(tmp_path / "b.kicad_pcb", *more)
    assert "'J1.1' names 2 pads (at [30.0, 20.0], [32.0, 20.0])" in tools["add_traces"](str(pcb), [{"from": "J1.1", "to": [1, 1]}])["reason"]
    assert "pad J1.2 is on no net" in tools["add_traces"](str(pcb), [{"from": "J1.2", "to": [1, 1]}])["reason"]
    pcb.with_suffix(".kicad_pro").unlink()
    assert "give width_mm" in tools["add_traces"](str(pcb), [FAN[0]])["reason"]


def _plan(tools, pcb, tmp_path):
    region = [[ORIGIN[0] + 13, ORIGIN[1] + 5, ORIGIN[0] + 28, ORIGIN[1] + 20]]  # 15 x 15 mm round the chip and the parts
    return tools["render_board_routing"](str(pcb), str(tmp_path / "png"), regions=region, plan=True)


def test_the_planning_picture_names_the_pads_has_a_board_local_grid_and_draws_open_connections(tools, pcb, tmp_path):
    result = _plan(tools, pcb, tmp_path)
    assert result["status"] == "ok", result
    assert result["plan"] == {"frame": "board-local", "origin_mm": list(ORIGIN), "open_connections": 6, "open_connections_complete": True}
    image = result["images"][0]
    assert image["region_local_mm"] == [13, 5, 28, 20] and image["pads_without_label"] == [] and image["dpi"] == 2400
    scale = 2400 / 25.4
    with Image.open(image["png"]) as png:
        picture = png.convert("RGB")

    def at(x, y):
        return picture.getpixel((int((x - 13) * scale), int((y - 5) * scale)))

    def dark(x, y, w, h):
        return sum(1 for i in range(int((x - w / 2 - 13) * scale), int((x + w / 2 - 13) * scale))
                   for j in range(int((y - h / 2 - 5) * scale), int((y + h / 2 - 5) * scale)) if max(picture.getpixel((i, j))) < 90)

    assert at(25, 10.5) == at(25.5, 10) == (215, 215, 215) and at(25.5, 10.5) == (255, 255, 255)  # lines on whole local mm
    assert dark(19.0, 12.5, 0.16, 0.6) > 30 and dark(18.0, 16.0, 0.4, 0.14) > 30  # the text on U4.1 (turned) and on R1.1
    halfway = ((19.0 + 18.0) / 2, (12.5 + 16.0) / 2)  # the open connection U4.1 - R1.1
    assert any(at(halfway[0] + d / scale, halfway[1]) == (0, 150, 0) for d in range(-2, 3))
    assert tools["add_traces"](str(pcb), FAN)["status"] == "complete"
    assert _plan(tools, pcb, tmp_path)["plan"]["open_connections"] == 0


def test_open_connections_that_kicad_does_not_report_make_the_plan_incomplete(tools, pcb, tmp_path):
    project = pcb.with_suffix(".kicad_pro")
    data = json.loads(project.read_text(encoding="utf-8"))
    data["board"]["design_settings"]["rule_severities"] = {"unconnected_items": "ignore"}
    write_layer.save_project(data, project)
    result = _plan(tools, pcb, tmp_path)
    assert (result["status"], result["ok"], result["code"], result["plan"]["open_connections_complete"]) == (
        "incomplete", False, "open_connections_unknown", False)
    project.unlink()
    assert "project is not applied" in _plan(tools, pcb, tmp_path)["reason"]


def test_a_list_that_kicad_cut_off_is_not_all_of_them(tools, pcb, tmp_path, monkeypatch):
    monkeypatch.setattr(drc_limits, "list_limit", lambda kind: 6)
    result = _plan(tools, pcb, tmp_path)
    assert result["status"] == "incomplete" and "cuts its list" in result["reason"]


@pytest.mark.parametrize("more, words", [
    ({"net": "N22"}, "net 'N22' is not on this board"),
    ({"layer": "F.SilkS"}, "is no copper layer of this board"),
    ({"width_mm": 1e-9}, "below KiCad's resolution"),
    ({"via": [{"dx": 1e308}, {"dx": 1e308}]}, "do not end at a finite point"),
])
def test_a_spec_of_two_points_passes_the_checks_of_a_segment(tools, pcb, more, words):
    before = pcb.read_bytes()
    result = tools["add_traces"](str(pcb), [{"from": [1, 1], "to": [3, 1], **more}])
    assert (result["ok"], result["code"]) == (False, "invalid_spec") and words in result["reason"], result
    assert pcb.read_bytes() == before


def test_the_bend_of_one_leg_from_pad_to_pad_and_from_a_point_into_a_pad(tools, pcb):
    result = tools["add_traces"](str(pcb), [{"from": "U4.1", "to": "R1.1"}, {"from": [10, 10], "to": "R2.1"}])
    assert [row["points"][1] for row in result["pin_tracks"]] == [[19.0, 15.0], [16.0, 16.0]]  # straight first; diagonal first


def test_a_spec_partly_on_the_board_is_not_called_a_duplicate(tools, pcb):
    assert tools["add_traces"](str(pcb), [{"from": [19.0, 12.5], "to": [19.0, 13.3], "net": "N1", "width_mm": 0.127}])["added"] == 1
    result = tools["add_traces"](str(pcb), FAN[:1])
    assert (result["added"], result["duplicates_skipped"], result["duplicates_partly_skipped"]) == (2, [], [0])
    again = tools["add_traces"](str(pcb), FAN[:1])
    assert (again["added"], again["duplicates_skipped"]) == (0, [0]) and "duplicates_partly_skipped" not in again


def test_a_pad_whose_own_point_is_outside_its_copper_refuses(tools, tmp_path):
    offset = _footprint("J1", (ORIGIN[0] + 30, ORIGIN[1] + 20), 0, ["pad", "'1", "smd", "rect", ["at", 0, 0], ["size", 1, 1],
                        ["drill", ["offset", 2, 0]], ["layers", "'F.Cu"], ["net", "'N1"]])
    pcb = _build(tmp_path / "b.kicad_pcb", offset)
    assert "point of pad J1.1 is not proven" in tools["add_traces"](str(pcb), [{"from": "J1.1", "to": [1, 1]}])["reason"]


_LINK = {"items": [{"pos": {"x": 1, "y": 1}}, {"pos": {"x": 2, "y": 2}}]}


@pytest.mark.parametrize("report, words", [
    (None, "the DRC did not run"),
    ({"coordinate_units": "in", "unconnected_items": [_LINK], "ignored_checks": []}, "not one that is read"),
    ({"coordinate_units": "mm", "unconnected_items": [_LINK, {"items": []}], "ignored_checks": []}, "have no two places"),
])
def test_a_drc_that_says_nothing_readable_makes_the_plan_incomplete(tools, pcb, tmp_path, monkeypatch, report, words):
    def run_drc(*args, **kwargs):
        if report is None:
            raise kicad_cli.KicadCliError("boom")
        return report

    monkeypatch.setattr(kicad_cli, "run_drc", run_drc)
    result = _plan(tools, pcb, tmp_path)
    assert result["status"] == "incomplete" and words in result["reason"], result


def test_a_board_without_a_known_frame_gets_no_plan(tools, pcb, tmp_path, monkeypatch):
    monkeypatch.setattr(track_edit, "frame", lambda path: {"frame": "page", "origin_mm": None, "origin_problem": "why"})
    assert _plan(tools, pcb, tmp_path)["code"] == "frame_unknown"


def test_a_dry_run_writes_nothing_and_shows_the_hits_and_the_planned_tracks(tools, pcb, tmp_path):
    before = pcb.read_bytes()
    crossing = [{"from": "U4.1", "to": "R1.1"}, {"from": [18.5, 14], "to": [21, 14], "net": "N6", "width_mm": 0.127}]
    result = tools["add_traces"](str(pcb), crossing, dry_run=True, output_dir=str(tmp_path / "png"))
    assert pcb.read_bytes() == before
    assert (result["status"], result["dry_run"], result["added"], result["would_add"]) == ("incomplete", True, 0, 3), result
    assert result["copper_counts"]["shorts"] == 1 and result["picture"]["not_read"] == [] and "picture_problem" not in result
    x0, y0, x1, y1 = result["picture"]["region_local_mm"]
    scale = max(300, min(2400, int(2000 * 25.4 / max(x1 - x0, y1 - y0)))) / 25.4
    with Image.open(result["picture"]["png"]) as png:
        column = [png.convert("RGB").getpixel((int((20.5 - x0) * scale), int((14 - y0) * scale) + d)) for d in range(-9, 10)]
    assert (20, 20, 20) in column  # the outline of the planned track
    written = tools["add_traces"](str(pcb), crossing)
    assert written["copper_counts"] == result["copper_counts"] and "dry_run" not in written


def test_a_dry_run_without_a_picture_is_not_complete(tools, pcb, tmp_path):
    (tmp_path / "file").write_text("x", encoding="utf-8")
    result = tools["add_traces"](str(pcb), FAN[:1], dry_run=True, output_dir=str(tmp_path / "file"))
    assert result["status"] == "incomplete" and "could not be drawn" in result["picture_problem"], result


def test_the_answer_of_a_write_holds_the_call_that_draws_the_changed_area(tools, pcb, tmp_path):
    call = tools["add_traces"](str(pcb), FAN[:1], output_dir=str(tmp_path / "png"))["picture_call"]
    assert (call["tool"], call["toolset"]) == ("render_board_routing", "diagnostics")
    # FAN[0] runs from (19, 12.5) to (18, 16), 0.127 mm wide; 1 mm round it
    local = [round(v - ORIGIN[i % 2], 4) for i, v in enumerate(call["arguments"]["regions"][0])]
    assert local == [16.9365, 11.4365, 20.0635, 17.0635]
    drawn = tools[call["tool"]](**call["arguments"])
    assert drawn["status"] == "ok" and drawn["images"][0]["region_mm"] == call["arguments"]["regions"][0]


def test_the_dry_run_picture_says_how_many_pads_have_no_label(tools, tmp_path):
    stacked = [_pad(n, (0, 0), (0.5, 0.5), "N1") for n in range(1, 31)]  # 30 names on one place: most find no room
    pcb = _build(tmp_path / "b.kicad_pcb", _footprint("J1", (ORIGIN[0] + 30, ORIGIN[1] + 20), 0, *stacked))
    spec = [{"from": [29, 20], "to": [31, 20], "net": "N1", "width_mm": 0.127}]
    picture = tools["add_traces"](str(pcb), spec, dry_run=True, output_dir=str(tmp_path))["picture"]
    assert picture["pads_without_label_count"] > 20 and picture["pads_without_label_truncated"] and len(picture["pads_without_label"]) == 20
    full = tools["add_traces"](str(pcb), spec, dry_run=True, output_dir=str(tmp_path), detail=True)["picture"]
    assert len(full["pads_without_label"]) == picture["pads_without_label_count"] and "pads_without_label_truncated" not in full


def test_a_dry_run_picture_with_items_not_read_is_not_complete(tools, pcb, tmp_path, monkeypatch):
    read = board_routing_view.read_board

    def holed(root):
        board = read(root)
        board.not_read.append({"item": "x", "reason": "y"})
        return board

    monkeypatch.setattr(board_routing_view, "read_board", holed)
    result = tools["add_traces"](str(pcb), FAN[:1], dry_run=True, output_dir=str(tmp_path))
    assert result["status"] == "incomplete" and "could not be read" in result["picture_problem"], result


def test_a_dry_run_picture_over_the_pixel_limit_is_not_drawn(tools, pcb, tmp_path, monkeypatch):
    monkeypatch.setattr(board_routing_view, "MAX_PIXELS", 10)
    result = tools["add_traces"](str(pcb), FAN[:1], dry_run=True, output_dir=str(tmp_path))
    assert "too large" in result["picture_problem"] and "picture" not in result, result


@pytest.mark.parametrize("arguments, words", [({"dry_run": "yes"}, "dry_run must be true or false"), ({"output_dir": ""}, "output_dir must be")])
def test_a_wrong_dry_run_or_output_dir_writes_nothing(tools, pcb, arguments, words):
    before = pcb.read_bytes()
    result = tools["add_traces"](str(pcb), FAN[:1], **arguments)
    assert result["code"] == "invalid_spec" and words in result["reason"] and pcb.read_bytes() == before, result


def test_pictures_of_one_area_do_not_overwrite_each_other_and_the_default_folder_is_private(tools, pcb):
    one = tools["add_traces"](str(pcb), [{"from": [1, 1], "to": [3, 2]}], dry_run=True)["picture"]["png"]
    two = tools["add_traces"](str(pcb), [{"from": [1, 2], "to": [3, 1]}], dry_run=True)["picture"]["png"]
    assert one != two and Path(one).parent == Path(two).parent
    assert Path(one).parent.name.startswith("boardproof-pictures-")
    if os.name != "nt":  # Windows reads every folder as 0o777
        assert Path(one).parent.stat().st_mode & 0o077 == 0


def _run(a, b, net="N1", layer="F.Cu"):
    return ["segment", ["start", ORIGIN[0] + a[0], ORIGIN[1] + a[1]], ["end", ORIGIN[0] + b[0], ORIGIN[1] + b[1]],
            ["width", 0.127], ["layer", f"'{layer}"], ["net", f"'{net}"],
            ["uuid", f"'00000000-0000-0000-0000-{int(a[1] * 1000):012d}"]]


def test_a_track_of_the_net_is_an_end(tools, tmp_path):
    pcb = _build(tmp_path / "b.kicad_pcb", _run((15, 14), (19.5, 14)))
    before = len(kicad_cli.run_drc(pcb, refill_zones=False)["unconnected_items"])
    result = tools["add_traces"](str(pcb), [{"from": {"net": "N1", "near": [19.0, 14.2]}, "to": "U4.1"}])
    assert result["status"] == "complete", result
    row = result["pin_tracks"][0]
    assert (row["net"], row["width_mm"], row["points"]) == ("N1", 0.127, [[19.0, 14.0], [19.0, 12.5]])
    # a tap into the middle of the run: KiCad counts the run and U4.1 as one piece of copper now
    assert (before, len(kicad_cli.run_drc(pcb, refill_zones=False)["unconnected_items"])) == (7, 6)


@pytest.mark.parametrize("end, runs, words", [
    ({"net": "N1", "near": [19, 20]}, [((15, 14), (19.5, 14))], "no straight track of net 'N1' on F.Cu lies within 0.5 mm"),
    ({"net": "N1", "near": [19, 14.2]}, [((15, 14), (19.5, 14)), ((15, 14.4), (19.5, 14.4))], "equally near"),
    ({"net": "N2", "near": [19, 14]}, [((15, 14), (19.5, 14))], "different nets"),
    ({"net": "N1", "close": [19, 14]}, [], "a place on a track"),
])
def test_a_track_end_that_is_not_one_place_refuses(tools, tmp_path, end, runs, words):
    pcb = _build(tmp_path / "b.kicad_pcb", *[_run(a, b) for a, b in runs])
    before = pcb.read_bytes()
    result = tools["add_traces"](str(pcb), [{"from": end, "to": "U4.1"}])
    assert result["code"] == "invalid_spec" and words in result["reason"] and pcb.read_bytes() == before, result


def test_a_track_on_the_other_layer_is_no_end_and_an_arc_there_refuses(tools, tmp_path):
    arc = ["arc", ["start", ORIGIN[0] + 10, ORIGIN[1] + 20], ["mid", ORIGIN[0] + 11, ORIGIN[1] + 21], ["end", ORIGIN[0] + 12, ORIGIN[1] + 20],
           ["width", 0.127], ["layer", "'F.Cu"], ["net", "'N1"], ["uuid", "'00000000-0000-0000-0000-00000000000a"]]
    pcb = _build(tmp_path / "b.kicad_pcb", _run((15, 14), (19.5, 14), layer="B.Cu"), arc)
    assert "lies within" in tools["add_traces"](str(pcb), [{"from": {"net": "N1", "near": [19, 14]}, "to": "U4.1"}])["reason"]
    assert "an arc of net 'N1'" in tools["add_traces"](str(pcb), [{"from": {"net": "N1", "near": [11, 21]}, "to": [13, 23]}])["reason"]


@pytest.mark.parametrize("dry_run", [False, True])
def test_locked_says_when_a_part_of_a_spec_was_on_the_board_already(tools, pcb, tmp_path, dry_run):
    assert tools["add_traces"](str(pcb), [{"from": [19.0, 12.5], "to": [19.0, 13.3], "net": "N1", "width_mm": 0.127}])["added"] == 1
    result = tools["add_traces"](str(pcb), FAN[:1], locked=True, dry_run=dry_run, output_dir=str(tmp_path))
    assert result["status"] == "incomplete" and "not locked" in result["reason"], result


def test_a_track_end_takes_the_net_asked_for_and_reads_a_track_with_a_mask_opening(tools, tmp_path):
    masked = _run((15, 14.3), (19.5, 14.3))
    masked[4] = ["layers", "'F.Cu", "'F.Mask"]
    pcb = _build(tmp_path / "b.kicad_pcb", _run((15, 14), (19.5, 14), net="N2"), masked)  # N2 lies nearer to "near"
    result = tools["add_traces"](str(pcb), [{"from": {"net": "N1", "near": [19, 14]}, "to": "U4.1"}], dry_run=True, output_dir=str(tmp_path))
    assert result["would_add"] == 1 and result["pin_tracks"][0]["points"][0] == [19.0, 14.3], result


@pytest.mark.parametrize("broken, words", [(4, "names no one copper layer"), (1, "no readable (start x y)")])
def test_a_track_that_cannot_be_read_is_not_passed_over(pcb, broken, words):
    bad = _run((15, 14), (19.5, 14))
    del bad[broken]  # its (layer ...) or its (start ...)
    root = forms._node(["kicad_pcb", ["layers", ["0", "'F.Cu", "signal"], ["2", "'B.Cu", "signal"]], bad, _run((15, 14.2), (19.5, 14.2))])
    with pytest.raises(pin_tracks._Refused) as refused:
        pin_tracks._Board(pcb, root, ORIGIN).on_track("N1", "F.Cu", (19, 14))
    assert words in str(refused.value)


def test_a_failed_net_check_still_says_what_was_not_locked(tools, pcb, monkeypatch):
    assert tools["add_traces"](str(pcb), [{"from": [19.0, 12.5], "to": [19.0, 13.3], "net": "N1", "width_mm": 0.127}])["added"] == 1
    monkeypatch.setattr(net_propagation, "check_written", lambda *args: {"ok": False, "reason": "net check said no", "net_differences": []})
    reason = tools["add_traces"](str(pcb), FAN[:1], locked=True)["reason"]
    assert "net check said no" in reason and "not locked" in reason
