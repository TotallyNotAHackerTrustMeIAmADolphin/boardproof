"""render_board_placement and the connection lines behind it (GitHub issue 926)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from PIL import Image
from kicad_tools.schema.pcb import PCB
from mcp.client import Client

from boardproof import placement_view, ratsnest
from boardproof.server import build_server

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
