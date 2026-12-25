"""The map of the whole board in report_copper_resistance (issue 738): every measured path in one picture per copper layer."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
from kicad_tools.sexp import parse_string
from PIL import Image

from boardproof import copper_resistance as cr
from boardproof import current_density_map as cmap
from boardproof import current_density_view as view
from boardproof import write_layer
from tests import test_copper_width as w
from tests.test_copper_resistance import BIG, T, board
from tests.test_copper_resistance_limit_and_view import limited, pixel
from tests.test_copper_width import seg, smd

GND_ENDS = (smd("J3", 100, 90, (2, 2), net=(w.GND, "GND")), smd("J4", 120, 90, (2, 2), net=(w.GND, "GND")))
VCC = {"net": "VCC", "source": ["J1.1"], "sink": ["J2.1"], "current_a": 10}
GND = {"net": "GND", "source": ["J3.1"], "sink": ["J4.1"], "current_a": 4}


def outlined(pcb: Path, x0: float = 90, y0: float = 70, x1: float = 130, y1: float = 100) -> Path:
    root = write_layer.load(pcb)
    for old in [c for c in root.children if (c.name or "").startswith("gr_")]:
        root.remove(old)
    root.append(parse_string(f'(gr_rect (start {x0} {y0}) (end {x1} {y1}) (stroke (width 0.1) (type solid)) (fill no) (layer "Edge.Cuts"))'))
    write_layer.save(root, pcb)
    return pcb


def two_nets(tmp_path: Path) -> Path:
    return outlined(board(tmp_path, *BIG, *GND_ENDS, seg((100, 80), (120, 80), 1.0), seg((100, 90), (120, 90), 1.0, net=w.GND)))


def read_off(image: dict, x: float, y: float) -> float:
    """The density at a place, sought by its colour on the scale bar of the picture, as a person does."""
    colour = np.array(pixel(image, x, y), dtype=int)
    left, top, _wide, high = image["region_px"]
    with Image.open(image["png"]) as png:
        bar = np.array(png.convert("RGB"), dtype=int)[top + high + 17, left + 30: left + 510]
    off = np.abs(bar - colour).sum(axis=1)
    assert off.min() <= 6, f"{colour} is not a colour of the scale"
    return image["scale_a_per_mm2"][1] * float(np.flatnonzero(off == off.min()).mean()) / 479


def drawn_text(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    seen: list[list[str]] = []
    real = cmap.headlines
    monkeypatch.setattr(cmap, "headlines", lambda *a: seen.append(real(*a)) or seen[-1])
    return seen


def test_paths_of_two_nets_are_in_one_picture_of_the_whole_board(tmp_path: Path) -> None:
    report = cr.report_copper_resistance(two_nets(tmp_path), [VCC, GND], image_dir=str(tmp_path / "out"))
    assert report["status"] == "measured", report["incomplete_reasons"]
    found = report["board_map"]
    assert (found["paths"], found["missing_paths"]) == ([0, 1], [])
    front, back = found["images"]
    assert (front["layer"], back["layer"]) == ("F.Cu", "B.Cu")
    x0, y0, x1, y1 = front["region_mm"]
    assert x0 <= 90 and y0 <= 70 and x1 >= 130 and y1 >= 100
    assert read_off(front, 107.3, 80.2) == pytest.approx(10 / T, rel=0.03)  # each at its own current, 1 mm x 35 um
    assert read_off(front, 107.3, 90.2) == pytest.approx(4 / T, rel=0.04)
    assert pixel(front, 107.3, 85) == (255, 255, 255)
    assert back["highest_a_per_mm2"] == 0 and front["scale_a_per_mm2"] == back["scale_a_per_mm2"]


def test_shared_copper_shows_the_higher_of_two_paths_in_either_order(tmp_path: Path) -> None:
    pcb = outlined(board(tmp_path, *BIG, smd("J5", 110, 80, (1, 1)), seg((100, 80), (120, 80), 1.0)))
    half = {"net": "VCC", "source": ["J1.1"], "sink": ["J5.1"], "current_a": 3}
    for n, paths in enumerate(([VCC, half], [half, VCC])):
        front = cr.report_copper_resistance(pcb, paths, image_dir=str(tmp_path / str(n)))["board_map"]["images"][0]
        assert read_off(front, 104.7, 80.2) == pytest.approx(10 / T, rel=0.03)
        assert read_off(front, 115.3, 80.2) == pytest.approx(10 / T, rel=0.03)


def test_a_path_without_a_figure_is_named_in_the_map_and_in_the_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = outlined(board(tmp_path, *BIG, *GND_ENDS, seg((100, 80), (120, 80), 1.0), seg((100, 90), (105, 90), 1.0, net=w.GND)))
    text = drawn_text(monkeypatch)
    found = cr.report_copper_resistance(pcb, [GND, VCC], image_dir=str(tmp_path / "out"))["board_map"]
    assert found["paths"] == [1] and found["missing_paths"] == [{"path": 0, "net": "GND", "status": "no_path"}]
    assert any("NOT in this map" in line and "paths[0] GND" in line for line in text[-1])
    assert pixel(found["images"][0], 103, 90.2) == (255, 255, 255)  # its copper is not drawn as copper without current


def test_no_measured_path_gives_no_map_and_says_why(tmp_path: Path) -> None:
    pcb = outlined(board(tmp_path, *BIG, seg((100, 80), (105, 80))))
    found = cr.report_copper_resistance(pcb, [VCC], image_dir=str(tmp_path / "out"))["board_map"]
    assert found["images"] == [] and "no path was measured" in found["reason"] and not (tmp_path / "out").exists()


def test_without_a_folder_there_is_no_map(tmp_path: Path) -> None:
    assert "board_map" not in cr.report_copper_resistance(two_nets(tmp_path), [VCC])


def test_every_path_hands_over_the_map_so_far_and_names_the_rest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    text, parts = drawn_text(monkeypatch), []
    request = {"pcb_path": str(two_nets(tmp_path)), "paths": [VCC, GND], "copper_temp_c": 20.0, "via_plating_um": 20.0, "copper_um": None,
               "tolerance_percent": 2.0, "pictures": True}
    cr.calculate(request, tmp_path, parts.append)
    maps = [p["board_map"] for p in parts if "board_map" in p]
    assert [m["paths"] for m in maps] == [[0], [0, 1]]
    assert len({i["png"] for m in maps for i in m["images"]}) == 4 and all((tmp_path / i["png"]).is_file() for m in maps for i in m["images"])
    assert any("NOT in this map" in line and "paths[1] GND" in line for line in text[0])
    assert not any("NOT in this map" in line for line in text[-1])


def test_a_map_cut_off_by_the_limit_names_the_measured_path_it_lacks(tmp_path: Path) -> None:
    row = {**VCC, "status": "measured", "resistance_mohm": 1.0, "images": []}
    first = {"paths": [0], "images": [{"png": "x.png", "layer": "F.Cu"}]}
    report = cr._report([VCC, GND], {0: {"row": row, "why": []}, 1: {"row": {**row, **GND}, "why": []}}, {}, "the limit", first, True)
    assert report["status"] == "incomplete" and report["board_map"]["missing_paths"] == [{"path": 1, "net": "GND", "status": "measured"}]
    assert any("paths[1] GND" in r and "map of the whole board" in r and "the limit" in r for r in report["incomplete_reasons"])


def test_a_map_that_fails_leaves_figures_and_pictures_and_is_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cmap.BoardMap, "add", lambda *_a: 1 / 0)
    report = cr.report_copper_resistance(two_nets(tmp_path), [VCC], image_dir=str(tmp_path / "out"))
    assert report["status"] == "incomplete" and report["paths"][0]["resistance_mohm"] > 0 and len(report["paths"][0]["images"]) == 2
    assert report["board_map"]["images"] == [] and "ZeroDivisionError" in report["incomplete_reasons"][0]


@pytest.mark.parametrize("y", [80.0, 80.04, 80.08, 80.12])
def test_a_track_thinner_than_a_pixel_is_never_drawn_as_copper_without_current(tmp_path: Path, y: float) -> None:
    ends = (smd("J1", 100, y, (0.1, 0.1)), smd("J2", 120, y, (0.1, 0.1)))
    pcb = outlined(board(tmp_path, *ends, seg((100, y), (120, y), 0.1)), 0, 0, 300, 200)
    report = cr.report_copper_resistance(pcb, [{**VCC, "current_a": 1}], image_dir=str(tmp_path / "out"))
    front = report["board_map"]["images"][0]
    assert front["highest_a_per_mm2"] == pytest.approx(1 / 0.1 / 0.035, rel=0.05)
    left, top, _wide, _high = front["region_px"]
    x0, y0, x1, _y1 = front["region_mm"]
    per_mm = front["region_px"][2] / (x1 - x0)
    with Image.open(front["png"]) as png:
        rows = np.array(png.convert("RGB"))[top + int((y - y0) * per_mm) - 2: top + int((y - y0) * per_mm) + 3]
    for x in range(int((101 - x0) * per_mm), int((119 - x0) * per_mm)):  # every column, so the track has no gap
        column = rows[:, left + x].astype(int)
        assert (column.max(axis=1) - column.min(axis=1) > 20).any() or (column.max(axis=1) < 60).any(), f"only gray at column {x}"


def test_thin_copper_of_two_paths_shows_the_higher_one_in_either_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    y, maps = 80.04, []  # no pixel centre meets the track, see the test above
    pads = [smd(ref, x, y, (0.1, 0.1)) for ref, x in (("J1", 100), ("J5", 110), ("J2", 120))]
    pcb = outlined(board(tmp_path, *pads, seg((100, y), (120, y), 0.1)), 0, 0, 300, 200)
    real = cmap.BoardMap.draw
    monkeypatch.setattr(cmap.BoardMap, "draw", lambda self, *a: maps.append(self) or real(self, *a))
    low, high = {**VCC, "sink": ["J5.1"], "current_a": 0.3}, {**VCC, "current_a": 1}
    for n, paths in enumerate(([low, high], [high, low])):
        report = cr.report_copper_resistance(pcb, paths, image_dir=str(tmp_path / str(n)))
        assert report["board_map"]["paths"] == [0, 1], report["incomplete_reasons"]
        drawn = maps[-1]
        row, col = int((y - drawn.box[1]) * drawn.per_mm), int((105 - drawn.box[0]) * drawn.per_mm)
        assert drawn.density["F.Cu"][row - 1: row + 2, col].max() == pytest.approx(1 / 0.1 / 0.035, rel=0.02)


def test_thin_copper_fills_only_pixels_without_a_value_at_their_centre(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    maps, real = [], cmap.BoardMap.draw
    monkeypatch.setattr(cmap.BoardMap, "draw", lambda self, *a: maps.append(self) or real(self, *a))

    def thin(_subject: object, layer: str, box: tuple, per_mm: float) -> list[tuple]:
        rows, cols = (np.array([int((at - box[i]) * per_mm) for at in ats]) for i, ats in ((1, (80.2, 85.0)), (0, (107.3, 107.3))))
        return [(rows, cols, np.array([5000.0, 7000.0]))] if layer == "F.Cu" else []

    monkeypatch.setattr(cmap, "thin_copper", thin)
    cr.report_copper_resistance(two_nets(tmp_path), [VCC], image_dir=str(tmp_path / "out"))
    seen, (x0, y0), per_mm = maps[-1].density["F.Cu"], maps[-1].box[:2], maps[-1].per_mm
    assert seen[int((80.2 - y0) * per_mm), int((107.3 - x0) * per_mm)] == pytest.approx(10 / T, rel=0.03)  # on the 1 mm track
    assert seen[int((85.0 - y0) * per_mm), int((107.3 - x0) * per_mm)] == 7000  # beside it


def test_after_a_path_that_failed_half_way_no_map_is_drawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real, calls = cmap.BoardMap.add, []

    def add(self: cmap.BoardMap, subject: object) -> None:
        calls.append(1)
        real(self, subject)
        if len(calls) == 1:
            raise MemoryError("half way")

    monkeypatch.setattr(cmap.BoardMap, "add", add)
    found = cr.report_copper_resistance(two_nets(tmp_path), [VCC, GND], image_dir=str(tmp_path / "out"))["board_map"]
    assert found["images"] == [] and [m["path"] for m in found["missing_paths"]] == [0, 1]


def test_a_worker_ended_at_the_limit_leaves_its_last_map(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    done = json.dumps({"board_map": {"paths": [0], "images": [{"png": "x.png", "layer": "F.Cu"}]}})
    report, _took = limited(tmp_path, monkeypatch, f"out.write({done + chr(10)!r})\nout.flush()\ntime.sleep(60)", pictures=True)
    assert report["board_map"]["images"] == [{"png": "x.png", "layer": "F.Cu"}]
    assert report["board_map"]["missing_paths"] == [{"path": 1, "net": "VCC", "status": "not_calculated"}]


def test_the_picture_is_as_wide_as_its_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = two_nets(tmp_path)
    real = cmap.headlines
    monkeypatch.setattr(cmap, "headlines", lambda *a: [*real(*a), "W" * 300])
    front = cr.report_copper_resistance(pcb, [VCC], image_dir=str(tmp_path / "out"))["board_map"]["images"][0]
    with Image.open(front["png"]) as png:
        assert png.width >= view._font().getlength("W" * 300)


def test_the_map_changes_no_figure_and_no_picture_of_a_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = two_nets(tmp_path)
    with_map = cr.report_copper_resistance(pcb, [VCC, GND], image_dir=str(tmp_path / "a"))["paths"]
    monkeypatch.setattr(cmap.BoardMap, "add", lambda *_a: None)
    monkeypatch.setattr(cmap.BoardMap, "draw", lambda *_a: [])
    without = cr.report_copper_resistance(pcb, [VCC, GND], image_dir=str(tmp_path / "b"))["paths"]
    assert json.dumps(without).replace(str(tmp_path / "b").replace("\\", "\\\\"), "") == json.dumps(with_map).replace(str(tmp_path / "a").replace("\\", "\\\\"), "")
    for one, two in zip(with_map, without, strict=True):
        assert [Path(i["png"]).read_bytes() for i in one["images"]] == [Path(i["png"]).read_bytes() for i in two["images"]]


def test_a_capped_scale_says_so() -> None:
    values = np.full(10_000, 90.0)
    values[:10] = 5000.0  # a pad corner
    assert cmap.scale_end([values]) == 100
    lines = cmap.headlines("F.Cu", 35.0, 5000.0, 100.0, ["paths[0] VCC 10 A"], [], True)
    assert any("5000" in line and "darkest colour" in line for line in lines)


def test_a_board_without_an_outline_is_drawn_around_its_copper_and_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = two_nets(tmp_path)
    root = write_layer.load(pcb)
    for old in [c for c in root.children if (c.name or "").startswith("gr_")]:
        root.remove(old)
    write_layer.save(root, pcb)
    text = drawn_text(monkeypatch)
    front = cr.report_copper_resistance(pcb, [VCC], image_dir=str(tmp_path / "out"))["board_map"]["images"][0]
    assert read_off(front, 107.3, 80.2) == pytest.approx(10 / T, rel=0.03)
    assert any("outline" in line and "not complete" in line for line in text[-1])


def test_a_long_list_of_paths_is_wrapped_and_never_cut() -> None:
    names = [f"paths[{i}] A_RATHER_LONG_NET_NAME_{i} 20 A" for i in range(20)]
    lines = cmap.headlines("F.Cu", 35.0, 50.0, 100.0, names[:10], names[10:], True)
    assert all(any(n in line for line in lines) for n in names) and max(map(len, lines)) <= 120  # and no name is broken
