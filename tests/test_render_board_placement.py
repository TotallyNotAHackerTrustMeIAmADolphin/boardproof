"""render_board_placement and the connection lines behind it (GitHub issue 926)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from PIL import Image
from kicad_tools.schema.pcb import PCB
from kicad_tools.sexp import parse_string
from mcp.client import Client
from mcp.server.mcpserver import MCPServer

from boardproof import decoupling_check, passive_distance, placement_view, ratsnest, write_layer
from boardproof.server import build_server
from boardproof.toolsets import placement

FOOTPRINTS = {"R": "Resistor_SMD:R_0603_1608Metric", "C": "Capacitor_SMD:C_0603_1608Metric", "U": "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"}


def _line(net: str, start, end) -> ratsnest.Line:
    return ratsnest.Line(net, 0, 1, start, end)


def test_tree_is_the_shortest_one_and_does_not_depend_on_the_order() -> None:
    pads = [(0, (0.0, 0.0)), (1, (10.0, 0.0)), (2, (4.0, 0.0))]
    for order in (pads, pads[::-1]):
        lines = ratsnest.tree("n", order)
        assert sorted(line.length for line in lines) == [4.0, 6.0]
    assert ratsnest.tree("n", pads[:1]) == []


def test_crossings_count_only_lines_of_different_nets_that_cut_each_other() -> None:
    cross = [_line("a", (0, 0), (2, 2)), _line("b", (0, 2), (2, 0))]
    touch = [_line("a", (0, 0), (2, 0)), _line("b", (1, 0), (1, 2))]
    along = [_line("a", (0, 0), (2, 0)), _line("b", (1, 0), (3, 0))]
    same = [_line("a", (0, 0), (2, 2)), _line("a", (0, 2), (2, 0))]
    assert ratsnest.crossings(cross)[0] == 1
    assert ratsnest.crossings(cross)[1] == {"a": 1, "b": 1}
    assert [ratsnest.crossings(lines)[0] for lines in (touch, along, same)] == [0, 0, 0]
    figures = ratsnest.figures(cross)
    assert figures["crossings"] == 1 and figures["length_mm"] == pytest.approx(5.657, abs=1e-3)


def _board(path: Path, parts: dict[str, tuple[float, float]], nets: dict[str, list[str]]) -> Path:
    """A 40 x 30 mm board (outline at page (128.5, 90)) with ``parts`` (reference -> board-local x, y) and ``nets`` (name -> REF.pad)."""
    pcb = PCB.create(width=40.0, height=30.0, layers=2)
    for reference, (x, y) in parts.items():
        pcb.add_footprint(FOOTPRINTS[reference[0]], reference, x, y)
    for name, pins in nets.items():
        for pin in pins:
            reference, number = pin.split(".")
            assert pcb.assign_net_to_footprint_pad(reference, number, name)
    pcb.save(path)
    return path


# U1 pin 1 is GND here, pin 8 +3V3: C1 stands far from pin 8; the two signals cross until R1 and R2 change places
NETS = {"+3V3": ["U1.8", "C1.1"], "GND": ["U1.4", "C1.2", "R1.2", "R2.2"], "A": ["R1.1", "U1.5"], "B": ["R2.1", "U1.6"]}
PARTS = {"U1": (20.0, 15.0), "C1": (35.0, 5.0), "R1": (30.0, 12.0), "R2": (30.0, 18.0)}


@pytest.fixture
def board(tmp_path: Path) -> Path:
    return _board(tmp_path / "b.kicad_pcb", PARTS, NETS)


def _render(board: Path, out: Path, **kwargs):
    return placement_view.render_board_placement(str(board), str(out), **kwargs)


def test_picture_numbers_marks_and_ground(board: Path, tmp_path: Path) -> None:
    result = _render(board, tmp_path / "out")
    assert result["images"] and all(Path(i["png"]).is_file() for i in result["images"]), result
    assert [i["side"] for i in result["images"]] == ["front"]
    assert result["ground_left_out"] == ["GND"]
    assert result["numbers"]["nets"] == 3
    assert {row["capacitor"] for row in result["attention"]["far_capacitors"]} == {"C1"}
    assert [row["pad"] for row in result["attention"]["supply_pads_without_near_capacitor"]] == ["U1.8"]
    assert "C1" in {row["passive"] for row in result["attention"]["far_passives"]}
    assert result["authoritative"] is False and result["origin_mm"] == [128.5, 90.0]
    with_ground = _render(board, tmp_path / "out", include_ground=True)
    assert with_ground["ground_left_out"] == [] and with_ground["numbers"] == result["numbers"]


def test_nets_and_parts_pick_the_lines(board: Path, tmp_path: Path) -> None:
    assert _render(board, tmp_path, nets=["A"])["numbers"]["lines"] == 1
    picked = _render(board, tmp_path, parts=["C1"])
    assert picked["numbers"]["lines"] == 1 and picked["attention"]["far_passives_count"] == 1
    for kwargs in ({"nets": ["nothing"]}, {"parts": ["Z9"]}):
        assert _render(board, tmp_path, **kwargs)["code"] == "invalid_spec"


def test_compare_gives_both_numbers_and_the_moved_parts(board: Path, tmp_path: Path) -> None:
    other = _board(tmp_path / "c.kicad_pcb", {**PARTS, "R1": (30.0, 18.0), "R2": (30.0, 12.0)}, NETS)
    result = _render(board, tmp_path / "out", compare_to=str(other))
    compare = result["compare"]
    assert {row["reference"] for row in compare["moved"]} == {"R1", "R2"}
    assert compare["difference"]["crossings"] == result["numbers"]["crossings"] - compare["to"]["numbers"]["crossings"]
    assert compare["difference"]["crossings"] != 0
    assert compare["pads_with_other_nets_count"] == 0
    assert [i.get("version") for i in result["images"]] == [None, "compare"]
    assert len({i["png"] for i in result["images"]}) == 2


def test_region_and_tiles(board: Path, tmp_path: Path) -> None:
    assert _render(board, tmp_path, regions=[[0, 0, 10, 10]])["images"][0]["region_mm"] == [0, 0, 10, 10]
    tiled = _render(board, tmp_path, tile_mm=25)
    assert tiled["tiles"]["count"] > 1 and len(tiled["images"]) == tiled["tiles"]["count"]
    assert _render(board, tmp_path, regions=[[100, 100, 120, 120]])["code"] == "region_outside_board"


def test_the_tool_draws_a_pending_proposal_and_keeps_its_token(board: Path, tmp_path: Path) -> None:
    async def call(client: Client, tool: str, **args):
        result = await client.call_tool(tool, args)
        assert not result.is_error, result.content
        return json.loads(result.content[0].text)

    async def run():
        async with Client(build_server()) as client:
            await call(client, "load_toolset", name=["placement"])
            proposal = await call(client, "propose_autoplacement", pcb_path=str(board))
            picture = proposal["picture_call"]
            assert picture["tool"] == "render_board_placement" and picture["arguments"]["proposal"] == proposal["revision_token"]
            before = board.read_bytes()
            drawn = await call(client, picture["tool"], **{**picture["arguments"], "output_dir": str(tmp_path / "out")})
            assert board.read_bytes() == before
            assert {i["version"] for i in drawn["images"]} == {"proposal", "before"}
            moved = {row["reference"]: (row["to"]["x"], row["to"]["y"]) for row in drawn["compare"]["moved"]}
            for ref, pose in proposal["proposed_positions"].items():
                if ref in moved:
                    assert moved[ref] == pytest.approx((pose["x"], pose["y"]), abs=1e-3)
            assert moved
            wrong = await call(client, "render_board_placement", pcb_path=str(board), output_dir=str(tmp_path), proposal="x" * 32)
            assert wrong["code"] == "unknown_proposal"
            confirmed = await call(client, "confirm_autoplacement", revision_token=proposal["revision_token"])
            assert confirmed["status"] != "error", confirmed
            placed = await call(client, "place_footprints", pcb_path=str(board), specs=[{"reference": "R1", "x": 30, "y": 12}])
            assert placed["picture_call"]["arguments"]["pcb_path"] == str(board)

    asyncio.run(run())


def test_a_footprint_that_cannot_be_read_further_is_named_and_the_others_keep_their_pads(board: Path, tmp_path: Path, monkeypatch) -> None:
    real = placement_view.courtyard_area.side_area

    def broken(node, *args, **kwargs):
        if placement_view.rg.reference_of(node) == "U1":
            raise placement_view.rg.RawGeometryError("no such courtyard")
        return real(node, *args, **kwargs)

    whole = _render(board, tmp_path)
    monkeypatch.setattr(placement_view.courtyard_area, "side_area", broken)
    result = _render(board, tmp_path)
    assert result["status"] == "incomplete" and result["ok"] is False and result["images"]
    assert "U1 F.CrtYd" in {row["item"] for row in result["not_read"]}
    assert result["numbers"] == whole["numbers"]


def test_a_check_that_fails_is_not_judged_never_nothing_far(board: Path, tmp_path: Path, monkeypatch) -> None:
    def fail(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(placement_view.decoupling_check, "check_decoupling_placement", fail)
    result = _render(board, tmp_path)
    assert result["status"] == "incomplete" and "boom" in result["not_judged"]["check_decoupling_placement"][0]


def test_an_overlap_is_listed_and_marked(tmp_path: Path) -> None:
    board = _board(tmp_path / "o.kicad_pcb", {**PARTS, "R2": (30.0, 12.5)}, NETS)
    result = _render(board, tmp_path / "out")
    assert [pair["between"] for pair in result["attention"]["overlapping_courtyards"]] == [["R1", "R2"]]
    with Image.open(result["images"][0]["png"]) as picture:
        image = picture.convert("RGB")
    left, top, scale = *result["images"][0]["region_origin_px"], result["images"][0]["px_per_mm"]
    x0, y0 = result["images"][0]["region_mm"][:2]
    red, green, blue = image.getpixel((round(left + (28.7 - x0) * scale), round(top + (12.25 - y0) * scale)))
    assert red > 200 and green < 190 and blue < 190


def test_a_net_name_with_brackets_picks_itself(tmp_path: Path) -> None:
    board = _board(tmp_path / "n.kicad_pcb", PARTS, {"D[0]": NETS["A"], "B": NETS["B"]})
    assert _render(board, tmp_path / "out", nets=["D[0]"])["numbers"]["lines"] == 1


def _pixel(image: dict, at: tuple[float, float]) -> tuple[int, int, int]:
    with Image.open(image["png"]) as picture:
        x0, y0 = image["region_mm"][:2]
        left, top = image["region_origin_px"]
        return picture.convert("RGB").getpixel((round(left + (at[0] - x0) * image["px_per_mm"]), round(top + (at[1] - y0) * image["px_per_mm"])))


def _colours(image: dict) -> set[tuple[int, int, int]]:
    with Image.open(image["png"]) as picture:
        return {colour for _, colour in picture.convert("RGB").getcolors(1 << 24)}


def _append(path: Path, *items: str) -> None:
    root = write_layer.load(path)
    for item in items:
        root.append(parse_string(item))
    write_layer.save(root, path)


def test_a_distance_or_reference_without_room_is_incomplete_and_said(tmp_path: Path) -> None:
    crowd = {f"C{i}": (34.0, 6.0) for i in range(1, 31)}
    nets = {"+3V3": ["U1.8", *(f"{c}.1" for c in crowd)], "GND": ["U1.4", *(f"{c}.2" for c in crowd)]}
    result = _render(_board(tmp_path / "d.kicad_pcb", {"U1": (5.0, 20.0), **crowd}, nets), tmp_path / "out", dpi=60)
    assert result["images"][0]["no_room_for_distance_count"] and result["images"][0]["no_room_for_reference_count"]
    assert "no_room_for_distance" in result["reason"] and "no_room_for_reference" in result["reason"]


def test_nets_and_parts_pick_the_overlaps_too(tmp_path: Path) -> None:
    board = _board(tmp_path / "o.kicad_pcb", {**PARTS, "R2": (30.0, 12.5)}, NETS)
    for kwargs in ({"parts": ["C1"]}, {"nets": ["+3V3"]}):
        assert _render(board, tmp_path / "out", **kwargs)["attention"]["overlapping_courtyards"] == []
    for kwargs in ({"parts": ["R1"]}, {"nets": ["A"]}):
        assert len(_render(board, tmp_path / "out", **kwargs)["attention"]["overlapping_courtyards"]) == 1


def test_an_unknown_outline_is_refused(board: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(placement_view.board_frame, "fields", lambda root, proven: {"origin_mm": None, "origin_problem": "a curve"})
    assert _render(board, tmp_path)["code"] == "outline_unknown"


def test_other_nets_and_unpaired_references_are_said(board: Path, tmp_path: Path) -> None:
    other = _board(tmp_path / "c.kicad_pcb", PARTS, {**NETS, "A": ["R1.1", "U1.7"]})
    result = _render(board, tmp_path / "out", compare_to=str(other))
    assert "do not connect the same pads" in result["reason"] and result["compare"]["pads_with_other_nets_count"] == 2
    _append(other, '(footprint "X:Y" (layer "F.Cu") (at 140 100) (property "Reference" "R1" (at 0 0) (layer "F.SilkS")))')
    result = _render(board, tmp_path / "out", compare_to=str(other))
    assert "not paired" in result["reason"] and result["compare"]["not_paired"] == ["R1"]


def test_unknown_pin_1_and_a_missing_picture_are_said(board: Path, tmp_path: Path, monkeypatch) -> None:
    real = placement_view.read_scene

    def scene(*args):
        found = real(*args)
        found.no_pin_1.append("D1")
        return found

    def fail(*args, **kwargs):
        raise MemoryError("boom")

    monkeypatch.setattr(placement_view, "read_scene", scene)
    assert "pin 1 is not known" in _render(board, tmp_path)["reason"]
    monkeypatch.setattr(placement_view, "_picture", fail)
    result = _render(board, tmp_path)
    assert "are missing: see not_drawn" in result["reason"] and result["not_drawn"] and result["images"] == []


def test_what_either_check_did_not_judge_is_said(tmp_path: Path) -> None:
    nets = {**NETS, "FOO": ["C1.1", "U1.8"], "+3V3": ["U1.7"], "GND": [*NETS["GND"], "R3.1", "R3.2"]}
    result = _render(_board(tmp_path / "g.kicad_pcb", {**PARTS, "R3": (10.0, 5.0)}, nets), tmp_path / "out")
    assert "unclassified_shared_nets" in result["not_judged"]["check_decoupling_placement"]
    assert "not_measured" in result["not_judged"]["check_passive_distance"]
    assert "did not judge everything" in result["summary"] and "check_passive_distance" in result["summary"]


def _ends(board: Path, result: dict) -> dict[tuple[str, str], tuple[float, float]]:
    scene = placement_view.read_scene(write_layer.load(board), tuple(result["origin_mm"]))
    return {(scene.parts[p.part].reference, p.number): p.at for p in scene.pads}


def _is_red(image: dict, a: tuple[float, float], b: tuple[float, float], t: float) -> bool:
    red, green, blue = _pixel(image, (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t))
    return red > 180 and green < 90 and blue < 90


def test_the_far_supply_pad_is_ringed_and_no_red_line_leaves_the_capacitor(board: Path, tmp_path: Path) -> None:
    result = _render(board, tmp_path / "out")
    image, ends = result["images"][0], _ends(board, result)
    a, b = ends["C1", "1"], ends["U1", "8"]
    assert not any(_is_red(image, a, b, t) for t in (0.2, 0.4, 0.6, 0.8))
    red, green, blue = _pixel(image, (b[0] - 7.5 / image["px_per_mm"], b[1]))  # on the ring round the pad
    assert red > 180 and green < 90 and blue < 90


def test_a_far_resistor_keeps_its_red_line(tmp_path: Path) -> None:
    board = _board(tmp_path / "r.kicad_pcb", {**PARTS, "R1": (2.0, 27.0)}, NETS)
    result = _render(board, tmp_path / "out")
    ends = _ends(board, result)
    assert [row["shown_as"] for row in result["attention"]["far_passives"] if row["passive"] == "R1"] == ["red line"]
    assert _is_red(result["images"][0], ends["R1", "2"] if ("R1", "2") in ends else ends["R1", "1"], ends["U1", "5"], 0.2) or _is_red(
        result["images"][0], ends["R1", "1"], ends["U1", "5"], 0.2)


def _flagged(attention: dict) -> list[tuple[str, str]]:
    return sorted([("c", r["capacitor"]) for r in attention["far_capacitors"]] + [("p", r["passive"]) for r in attention["far_passives"]]
                  + [("c" if "capacitor" in r else "p", r.get("capacitor") or r.get("passive")) for r in attention["no_line"] if "pad" not in r])


@pytest.mark.parametrize("kwargs", [{}, {"sides": ["back"]}, {"regions": [[0, 0, 5, 5]]}, {"tile_mm": 20}])
@pytest.mark.parametrize("parts", [PARTS, {**PARTS, "R1": (2.0, 27.0), "C2": (3.0, 3.0)}])
def test_every_flagged_row_is_drawn_or_listed_with_a_reason(tmp_path: Path, parts, kwargs) -> None:
    nets = {**NETS, "+3V3": ["U1.8", "C1.1", *(["C2.1"] if "C2" in parts else [])]}
    board = _board(tmp_path / "e.kicad_pcb", parts, nets)
    rows = decoupling_check.check_decoupling_placement(board, detail=True)["capacitors"]["items"]
    passives = passive_distance.check_passive_distance(board, detail=True)["passives"]
    wanted = sorted([("c", r["capacitor"]) for r in rows if r["status"] != "ok"] + [("p", r["reference"]) for r in passives if r["over_threshold"]])
    attention = _render(board, tmp_path / "out", detail=True, **kwargs)["attention"]
    assert _flagged(attention) == wanted and wanted
    assert all(r["reason"] for r in attention["no_line"])
    if kwargs == {"sides": ["back"]}:
        assert not attention["far_capacitors"] and not attention["supply_pads_without_near_capacitor"]


def test_a_pad_with_a_near_capacitor_gets_nothing_and_one_not_measured_is_not_ringed(tmp_path: Path, monkeypatch) -> None:
    board = _board(tmp_path / "n.kicad_pcb", {**PARTS, "C1": (15.5, 13.0)}, {**NETS, "+3V3": ["U1.1", "C1.1"], "GND": ["C1.2", "U1.4"]})
    attention = _render(board, tmp_path / "out")["attention"]
    assert attention["supply_pads_without_near_capacitor"] == [] and attention["no_line"] == []
    real = placement_view.decoupling_check.check_decoupling_placement

    def skipped(*args, every, **kwargs):
        report = real(*args, every=every, **kwargs)
        kwargs["pins"]["pins"] = {key: [(9.0, 9.0, c) for _gap, _sure, c in found] for key, found in kwargs["pins"]["pins"].items()}
        kwargs["pins"]["unsure_nets"] = {"+3V3"}
        return report

    monkeypatch.setattr(placement_view.decoupling_check, "check_decoupling_placement", skipped)
    attention = _render(board, tmp_path / "out")["attention"]
    assert attention["supply_pads_without_near_capacitor"] == [] and "did not measure" in attention["no_line"][0]["reason"]


def test_a_supply_pad_with_no_capacitor_on_its_net_is_named(tmp_path: Path) -> None:
    board = _board(tmp_path / "s.kicad_pcb", PARTS, {**NETS, "+5V": ["U1.7"]})
    assert _render(board, tmp_path / "out")["not_judged"]["supply_pads_without_a_capacitor_to_measure"] == ["U1.7"]


def test_the_legend_says_what_a_capacitor_line_is(board: Path, tmp_path: Path, monkeypatch) -> None:
    written: list[str] = []
    real = placement_view.ImageDraw.ImageDraw.text
    monkeypatch.setattr(placement_view.ImageDraw.ImageDraw, "text", lambda self, at, text, *a, **k: (written.append(text), real(self, at, text, *a, **k))[1])
    _render(board, tmp_path)
    assert any("nearest pad, not necessarily the one it is meant for" in text for text in written)


def test_a_moved_part_has_its_box_in_both_pictures(board: Path, tmp_path: Path) -> None:
    other = _board(tmp_path / "c.kicad_pcb", {**PARTS, "R1": (30.0, 25.0)}, NETS)
    result = _render(board, tmp_path / "out", compare_to=str(other))
    assert all(placement_view._MOVED in _colours(image) for image in result["images"])
    assert not any(placement_view._MOVED in _colours(image) for image in _render(board, tmp_path / "same")["images"])


def test_keepouts_cut_outs_and_legacy_modules(board: Path, tmp_path: Path) -> None:
    _append(board, '(gr_circle (center 138.5 110) (end 141.5 110) (stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts"))',
            '(zone (net 0) (net_name "") (layers "F.Cu" "B.Cu") (hatch edge 0.5) (keepout (tracks not_allowed) (vias not_allowed) '
            '(pads allowed) (copperpour not_allowed) (footprints allowed)) (polygon (pts (xy 132 112) (xy 140 112) (xy 140 117) (xy 132 117))))',
            )
    result = _render(board, tmp_path / "out", sides=["front"])
    image = result["images"][0]
    red, green, blue = _pixel(image, (7.5 + 0.35, 24.5 + 0.35))
    assert blue > green + 20 and red > green + 10, (red, green, blue)
    assert sum(_pixel(image, (13.0, 20.0))) < 300
    root = write_layer.load(board)
    root.append(parse_string('(module "X:Y" (layer "F.Cu"))'))
    scene = placement_view.read_scene(root, (128.5, 90.0))
    assert "a legacy (module ...)" in {row["item"] for row in scene.unread}


def test_proposals_are_refused_when_stale_or_of_another_board_and_optimization_offers_the_picture(board: Path, tmp_path: Path, monkeypatch) -> None:
    from boardproof.routers import kicad_placer_tools

    monkeypatch.setattr(kicad_placer_tools, "placer_problem", lambda: None)
    monkeypatch.setattr(kicad_placer_tools, "run_place_simple", lambda *a, **k: {"output_pcb": None, "report": {}})
    monkeypatch.setattr(kicad_placer_tools, "placement_delta", lambda *a: {"R1": (140.0, 110.0, 0.0)})
    other = _board(tmp_path / "x.kicad_pcb", PARTS, NETS)
    mcp = MCPServer("test")
    placement.build(mcp)
    tool = {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]
    proposed = tool["propose_placement_optimization"](str(board))
    call = proposed["picture_call"]["arguments"]
    assert call["proposal"] == proposed["revision_token"]
    draw = {**call, "output_dir": str(tmp_path / "out")}
    assert {i["version"] for i in tool["render_board_placement"](**draw)["images"]} == {"proposal", "before"}
    assert tool["render_board_placement"](**{**draw, "pcb_path": str(other)})["code"] == "wrong_board"
    _append(board, '(gr_line (start 0 0) (end 1 1) (stroke (width 0.1) (type default)) (layer "F.SilkS"))')
    assert tool["render_board_placement"](**draw)["code"] == "proposal_stale"


def test_two_boards_of_one_name_get_two_picture_folders(tmp_path: Path) -> None:
    folders = {placement._picture_call(str(tmp_path / d / "b.kicad_pcb"))["picture_call"]["arguments"]["output_dir"] for d in ("one", "two")}
    assert len(folders) == 2


def test_the_summary_says_when_pictures_lack_something_and_when_boards_do_not_compare(board: Path, tmp_path: Path, monkeypatch) -> None:
    result = _render(board, tmp_path / "out")
    assert next(iter(result)) == "summary" and result["summary"].startswith("The pictures are good to use.")
    other = _board(tmp_path / "c.kicad_pcb", PARTS, {**NETS, "A": ["R1.1", "U1.7"], "FOO": ["C1.1", "U1.2"]})
    assert "do not connect the same pads" in _render(board, tmp_path / "out", compare_to=str(other))["summary"]
    monkeypatch.setattr(placement_view, "_picture", lambda *a, **k: (_ for _ in ()).throw(MemoryError("boom")))
    assert _render(board, tmp_path / "out")["summary"].startswith("The pictures lack 1 picture(s)")


def _judge(board: Path, tmp_path: Path, *capacitors: tuple[str, float, bool, float], unsure: tuple[str, ...] = (), all_listed: bool = True):
    """``_supply_pads`` on a check report where U1.8 has these: (reference, gap, same side, gap surely not exceeded)."""
    scene = _render(board, tmp_path) and placement_view.read_scene(write_layer.load(board), (128.5, 90.0))
    items = [{"capacitor": c, "net": "+3V3", "pairs": [{"ic": "U1", "pin": "8", "same_side": same}]} for c, _gap, same, _sure in capacitors]
    every = {"threshold_mm": 1.5, "capacitors": {"items": items, "all_listed": all_listed}}
    served = {"pins": {("U1", "8", "+3V3"): [(gap, sure, c) for c, gap, _same, sure in capacitors]}, "unsure_nets": set(unsure), "bulk": {"C9"}}
    marks = placement_view._Marks()
    placement_view._supply_pads(scene, every, served, marks)
    return marks


def test_what_rings_a_supply_pad(board: Path, tmp_path: Path) -> None:
    def ringed(*capacitors, **kwargs):
        marks = _judge(board, tmp_path, *capacitors, **kwargs)
        return [r["nearest_judged_capacitor"] for r in marks.pads], [r["nearest_judged_capacitor"] for r in marks.no_line]

    never = float("inf")
    assert ringed(("C1", 0.1, False, 0.1)) == (["C1"], [])  # on the other side it serves nothing
    assert ringed(("C1", 5.0, True, 5.0), ("C2", 0.5, False, 0.5)) == (["C1"], [])
    assert ringed(("C1", 0.1, True, never)) == ([], ["C1"])
    assert ringed(("C1", 0.1, True, never), ("C2", 0.5, True, 0.5)) == ([], [])  # C2 is surely near
    assert ringed(("C1", 5.0, True, 5.0), unsure=("+3V3",)) == ([], ["C1"])
    assert ringed(("C1", 5.0, True, 5.0), all_listed=False) == ([], ["C1"])
    assert ringed(("C9", 0.1, True, 0.1), ("C1", 5.0, True, 5.0)) == (["C1"], [])  # another part's bulk one serves and names nothing
    for same, word in ((True, False), (False, True)):
        entry = _judge(board, tmp_path, ("C1", 5.0, same, 5.0)).pads[0]
        assert entry["same_side"] is same and ("other side" in entry["_label"]) is word


def test_a_pad_with_only_another_parts_bulk_capacitor_has_none_to_measure(tmp_path: Path) -> None:
    board = _board(tmp_path / "b.kicad_pcb", {"U1": (5.0, 5.0), "C9": (33.0, 25.0), "R9": (36.0, 25.0)},
                   {"+3V3": ["U1.8", "C9.1", "R9.1"], "GND": ["U1.4", "C9.2"]})
    root = write_layer.load(board)
    for node in (n for n in root.children if n.name == "footprint"):
        for child in node.children:
            if child.name == "property" and child.children[0].value == "Value" and placement_view.rg.reference_of(node) == "C9":
                child.set_value(1, "100u")
            if child.name == "property" and child.children[0].value == "Reference" and str(child.children[1].value) == "R9":
                child.set_value(1, "L1")
    write_layer.save(root, board)
    result = _render(board, tmp_path / "out")
    assert "bulk_capacitors_not_judged" in result["not_judged"]["check_decoupling_placement"], result["not_judged"]
    assert result["attention"]["supply_pads_without_near_capacitor"] == []
    assert not [r for r in result["attention"]["no_line"] if "pad" in r]
    assert result["not_judged"]["supply_pads_without_a_capacitor_to_measure"] == ["U1.8"]


def test_a_capacitor_that_is_not_fitted_serves_no_pad(tmp_path: Path) -> None:
    board = _board(tmp_path / "f.kicad_pcb", {**PARTS, "C1": (15.5, 13.0)}, {**NETS, "+3V3": ["U1.1", "C1.1"], "GND": ["C1.2", "U1.4"]})
    root = write_layer.load(board)
    next(n for n in root.children if n.name == "footprint" and placement_view.rg.reference_of(n) == "C1").append(parse_string("(attr smd dnp)"))
    write_layer.save(root, board)
    result = _render(board, tmp_path / "out")
    assert result["not_judged"]["supply_pads_without_a_capacitor_to_measure"] == ["U1.1"]


def test_the_choice_of_nets_and_parts_holds_for_pads(board: Path, tmp_path: Path, monkeypatch) -> None:
    for kwargs in ({"parts": ["R1"]}, {"nets": ["A"]}):
        assert _render(board, tmp_path, **kwargs)["attention"]["supply_pads_without_near_capacitor"] == []
    assert len(_render(board, tmp_path, parts=["C1"])["attention"]["supply_pads_without_near_capacitor"]) == 1
    real = placement_view.decoupling_check.check_decoupling_placement

    def skipped(*args, every, **kwargs):
        report = real(*args, every=every, **kwargs)
        kwargs["pins"]["unsure_nets"] = {"+3V3"}
        return report

    monkeypatch.setattr(placement_view.decoupling_check, "check_decoupling_placement", skipped)
    assert _render(board, tmp_path, nets=["A"])["attention"]["no_line"] == []


def test_the_capacitor_line_is_drawn(board: Path, tmp_path: Path) -> None:
    result = _render(board, tmp_path / "out")
    image, ends = result["images"][0], _ends(board, result)
    a, b = ends["C1", "1"], ends["U1", "8"]
    with Image.open(image["png"]) as picture:
        pixels = picture.convert("RGB").load()
    left, top, scale, x0, y0 = *image["region_origin_px"], image["px_per_mm"], *image["region_mm"][:2]
    x, y = (round(o + (a[k] + (b[k] - a[k]) * 0.3 - z) * scale) for k, o, z in ((0, left, x0), (1, top, y0)))
    assert any(pixels[x + i, y + j] == placement_view._CAPACITOR_LINE for i in range(-2, 3) for j in range(-2, 3))


def test_bare_supply_pads_are_said_in_the_summary_as_pads(tmp_path: Path) -> None:
    board = _board(tmp_path / "s.kicad_pcb", PARTS, {**NETS, "+5V": ["U1.7"]})
    summary = _render(board, tmp_path / "out")["summary"]
    assert "1 supply pad(s) have no capacitor to measure" in summary and "supply_pads_without" not in summary
    assert "1 supply pad(s)" in _render(board, tmp_path / "out", compare_to=str(board))["summary"]
    narrow = _render(board, tmp_path / "out", regions=[[0, 0, 5, 40]], dpi=100)["images"][0]
    assert narrow["width_px"] >= 12 + placement_view.view._font(13).getlength(placement_view._LEGEND_CAPACITORS)
