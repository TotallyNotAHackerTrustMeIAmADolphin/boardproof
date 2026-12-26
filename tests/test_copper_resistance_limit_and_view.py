"""report_copper_resistance on large nets (issue 704): what paths share, the time limit, and the pictures of the current density."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest
from kicad_tools.sexp import parse_string
from PIL import Image
from shapely.geometry import Point, box

from boardproof import copper_resistance as cr
from boardproof import current_density_view as view
from boardproof import sheet_current as sc
from boardproof import write_layer
from tests import test_copper_width as w
from tests.test_copper_resistance import BIG, T, ask, board, four, only
from tests.test_copper_width import seg, smd, via

# --- nothing changes in the numbers ----------------------------------------------------------------------------------

A, B, HOLE, SIDE = box(-1, -1, 1, 3), box(19, -1, 21, 3), Point(10, 1).buffer(0.3), Point(15, 1).buffer(0.3)


def net(ends: tuple[int, int] = (0, 1), siemens: float = 1.0) -> tuple[list[sc.Sheet], list[tuple[int, int, float]]]:
    """A strip with two holes over a second one that both holes lead to; nodes 2 to 5 are the barrel ends."""
    top = box(0, 0, 20, 2).difference(A.union(B).union(HOLE).union(SIDE))
    low = box(8, 0, 17, 2).difference(HOLE.union(SIDE))
    return ([sc.Sheet(top, siemens, [sc.Contact(A, ends[0]), sc.Contact(B, ends[1]), sc.Contact(HOLE, 2), sc.Contact(SIDE, 3)], "top"),
             sc.Sheet(low, 2 * siemens, [sc.Contact(HOLE, 4), sc.Contact(SIDE, 5)], "low")],
            [(2, 4, 0.1), (3, 5, 0.1)])


def solved(sheets, network, store=None, tolerance: float = 0.01) -> sc.Solution:
    return sc.solve(sheets, network, 6, 0, 1, tolerance, store)


def test_a_condensed_net_is_the_same_system_as_the_whole_one(monkeypatch: pytest.MonkeyPatch) -> None:
    got = []
    for condensed in (False, True):
        monkeypatch.setattr(sc, "_worth_condensing", lambda *_a, c=condensed: c)
        got.append(solved(*net()))
    one, two = got
    assert one.triangles == two.triangles
    assert (two.low_ohm, two.high_ohm) == (pytest.approx(one.low_ohm, rel=1e-10), pytest.approx(one.high_ohm, rel=1e-10))
    np.testing.assert_allclose(two.potential, one.potential, atol=1e-9)
    for a, b in zip(one.meshes, two.meshes, strict=True):
        np.testing.assert_allclose(b.flow, a.flow, atol=1e-8)


def test_the_condensed_matrix_does_not_depend_on_the_order_of_the_elimination(monkeypatch: pytest.MonkeyPatch) -> None:
    import scipy.sparse.linalg

    [mesh, _low] = sc.mesh_sheets(net()[0])
    want = mesh.condensed(False).rim
    real = scipy.sparse.linalg.splu

    class Turned:
        def __init__(self, *a, **k) -> None:
            self.real = real(*a, **k)

        def __getattr__(self, name):
            return getattr(self.real, name)[::-1] if name == "perm_r" else getattr(self.real, name)

    monkeypatch.setattr(scipy.sparse.linalg, "splu", Turned)
    np.testing.assert_allclose(sc._Condensed(mesh, False).rim, want, atol=1e-10)


def test_currents_that_do_not_fit_the_resistance_give_no_figure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sc, "_SMALL", 0)
    real = sc._Condensed.potentials
    monkeypatch.setattr(sc._Condensed, "potentials", lambda self, u: real(self, u) * 1.01)
    with pytest.raises(sc.Unsettled, match="do not fit"):
        solved(*net())


@pytest.mark.parametrize("small", [0, sc._SMALL])
def test_a_shared_mesh_carries_nothing_of_the_path_before(monkeypatch: pytest.MonkeyPatch, small: int) -> None:
    """Other ends and another conductance on the same copper, and then the first path again after its mesh was refined."""
    monkeypatch.setattr(sc, "_SMALL", small)
    store = sc.MeshStore()
    jobs = [net(), net((1, 0), 3.0), net()]
    alone = [solved(*job) for job in jobs]
    for want, job in zip(alone, jobs, strict=True):
        got = solved(*job, store)
        assert (got.low_ohm, got.high_ohm, got.triangles) == (want.low_ohm, want.high_ohm, want.triangles)
        np.testing.assert_array_equal(got.potential, want.potential)
    assert store.taken == 4  # both sheets of the second and the third path
    assert alone[1].high_ohm < 0.9 * alone[0].high_ohm  # the second path is another problem


def test_only_refined_sheets_are_solved_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sc, "_SMALL", 0)
    made, refined, real, refine = [], [], sc._Condensed.__init__, sc._Mesh.refine
    monkeypatch.setattr(sc._Condensed, "__init__", lambda self, mesh, c: (made.append((mesh.sheet.tag, c, mesh.refined)), real(self, mesh, c))[1])
    monkeypatch.setattr(sc._Mesh, "refine", lambda self, m: (refined.append(self.sheet.tag), refine(self, m))[1])
    monkeypatch.setattr(sc, "_worth_condensing", lambda *_a: True)
    store = sc.MeshStore()
    solved(*net(), store)
    first = [m for m in made if not m[2]]
    assert sorted(first) == [("low", False, False), ("low", True, False), ("top", False, False), ("top", True, False)]
    assert refined and len(made) - 4 == 2 * len(refined)
    solved(*net((1, 0)), store)
    assert [m for m in made if not m[2]] == first  # the first meshes of the second path were solved already


def test_copper_with_another_contact_outline_gets_its_own_mesh_and_the_store_stays_small(monkeypatch: pytest.MonkeyPatch) -> None:
    store = sc.MeshStore()
    sheets = net()[0]
    store.meshes(sheets)
    store.meshes([sc.Sheet(sheets[0].copper, 1.0, sheets[0].contacts[:3])])
    assert store.taken == 0 and len(store._kept) == 3
    monkeypatch.setattr(sc, "_KEPT_TRIANGLES", 1)
    [mesh] = store.meshes([sheets[1]])
    assert store.taken == 1 and len(store._kept) == 1 and mesh.sheet.tag == "low"


def test_the_paths_of_one_call_are_what_each_gives_alone(tmp_path: Path) -> None:
    nodes = (*BIG, smd("J3", 110, 86, (2, 2)), smd("K1", 100, 80, (2, 2), layer="B.Cu", net=(3, "GND")), smd("K2", 120, 80, (2, 2), layer="B.Cu", net=(3, "GND")),
             seg((100, 80), (120, 80), 1.5), seg((110, 80), (110, 86), 0.5), seg((100, 80), (120, 80), 1.5, "B.Cu", net=w.GND))
    pcb = board(tmp_path, *nodes)
    paths = [{"net": n, "source": [a], "sink": [b], "current_a": i} for n, a, b, i in
             (("VCC", "J1.1", "J2.1", 1), ("GND", "K1.1", "K2.1", 2), ("VCC", "J1.1", "J3.1", 3), ("VCC", "J2.1", "J1.1", 4))]
    given = {"copper_um": {"F.Cu": 35, "B.Cu": 70}}
    together = cr.report_copper_resistance(pcb, paths, **given)["paths"]
    assert together == [cr.report_copper_resistance(pcb, [p], **given)["paths"][0] for p in paths]
    assert together[1]["resistance_mohm"] == pytest.approx(together[0]["resistance_mohm"] / 2, rel=0.01)  # its own thickness


def test_the_search_that_leaves_out_weak_places_finds_the_same_ones() -> None:
    """A neck in the middle of a 60 mm strip: the search skips the wide ends and still gives every place at the neck."""
    strip = box(0, 0, 60, 4).difference(box(30, -1, 31, 1.5).union(box(30, 2.5, 31, 5)))
    [mesh] = sc.solve([sc.Sheet(strip, 1.0, [sc.Contact(box(-1, 0, 0, 4), 0), sc.Contact(box(60, 0, 61, 4), 1)])], [], 2, 0, 1, 0.05).meshes
    every = sc.crowding(mesh, 0.5, centres=20)
    least = every[0][0] * 0.5
    part = sc.crowding(mesh, 0.5, centres=20, least=least)
    strong = {row for row in every if row[0] >= least}
    assert len(strong) > 20 and strong <= set(part) and len(part) < len(every) / 2
    assert sc.crowding(mesh, 0.5, least=1e9) == []


# --- the time limit ---------------------------------------------------------------------------------------------------

PATHS = [{"net": "VCC", "source": ["J1.1"], "sink": ["J2.1"], "current_a": 10}, {"net": "VCC", "source": ["J2.1"], "sink": ["J1.1"], "current_a": 5}]
DONE = {**PATHS[0], "status": "measured", "resistance_mohm": 9.0, "resistance_range_mohm": [8.9, 9.1], "loss_w": 0.9, "voltage_drop_mv": 90.0, "tightest_spots": []}


def limited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, limit: float = 1.5, part: dict | None = None, pictures: bool = False) -> tuple[dict, float]:
    """``_limited`` with a stand-in for the worker that hands over ``part`` for the first path and then does ``body``."""
    script = tmp_path / "worker.py"
    lines = [json.dumps({"parameters": {"copper_um_from": "stackup"}}), json.dumps(part or {"path": 0, "row": DONE, "why": []})]
    script.write_text("import pathlib, subprocess, sys, time\nfolder = pathlib.Path(sys.argv[1])\n"
                      f"out = open(folder / 'parts.jsonl', 'w')\nout.write({chr(10).join([*lines, '']) !r})\nout.flush()\n{body}\n")
    monkeypatch.setattr(cr, "_worker_command", lambda: [sys.executable, str(script)])
    folder = tmp_path / "work"
    folder.mkdir()
    began = time.monotonic()
    request = {"pcb_path": "x.kicad_pcb", "paths": PATHS, "copper_temp_c": 20.0, "via_plating_um": 20.0, "tolerance_percent": 2.0, "pictures": pictures}
    return cr._limited(request, folder, limit, began), time.monotonic() - began


def test_at_the_limit_the_finished_path_is_returned_and_the_other_is_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pid = tmp_path / "pid"
    body = (f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\nopen({str(pid)!r}, 'w').write(str(child.pid))\n"
            "out.write('{\"path\": 1, \"row\": {\"resistance_mohm\": 5.0')\nout.flush()\ntime.sleep(60)")
    report, took = limited(tmp_path, monkeypatch, body)
    assert took < 10 and report["status"] == "incomplete" and report["parameters"] == {"copper_um_from": "stackup"}
    assert report["paths"][0] == DONE
    assert report["paths"][1] == {**PATHS[1], "status": "not_calculated", "resistance_mohm": None, "resistance_range_mohm": None,
                                  "voltage_drop_mv": None, "loss_w": None, "tightest_spots": []}
    [reason] = report["incomplete_reasons"]
    assert reason.startswith("paths[1] VCC: not calculated: the time limit of 1.5 s") and "mOhm" not in reason
    if os.name != "nt":  # what the worker had started is ended too
        for _ in range(50):
            stat = Path(f"/proc/{pid.read_text()}/stat")
            if not stat.exists() or stat.read_text().split()[2] == "Z":
                break
            time.sleep(0.1)
        else:
            pytest.fail("the grandchild still runs")


def test_a_worker_that_dies_is_not_a_complete_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    report, _took = limited(tmp_path, monkeypatch, "sys.exit('out of memory')", 30)
    assert report["status"] == "incomplete" and [p["status"] for p in report["paths"]] == ["measured", "not_calculated"]
    assert "ended early (exit code 1: out of memory)" in report["incomplete_reasons"][0]


def test_a_path_that_ended_without_a_figure_before_the_limit_keeps_its_own_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    row = {**PATHS[0], **cr._EMPTY, "status": "no_path"}
    report, _took = limited(tmp_path, monkeypatch, "time.sleep(60)", part={"path": 0, "row": row, "why": []})
    assert [p["status"] for p in report["paths"]] == ["no_path", "not_calculated"] and len(report["incomplete_reasons"]) == 1


def test_pictures_cut_off_by_the_limit_leave_the_figure_and_are_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    part = {"path": 0, "row": {**DONE, "images": []}, "why": [cr._NO_PICTURES]}
    report, _took = limited(tmp_path, monkeypatch, "time.sleep(60)", part=part)
    assert report["paths"][0]["resistance_mohm"] == 9.0 and report["paths"][0]["images"] == []
    assert report["incomplete_reasons"][0].startswith("paths[0] VCC: its pictures were not finished: the time limit")


def test_the_real_worker_gives_the_same_report_and_leaves_nothing_behind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = board(tmp_path, *BIG, seg((100, 80), (120, 80), 1.0))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(cr.tempfile, "tempdir", str(scratch))
    here, there = (cr.report_copper_resistance(pcb, PATHS, time_limit_s=limit, image_dir=str(tmp_path / name)) for limit, name in ((None, "a"), (100, "b")))
    assert (here["parameters"].pop("time_limit_s"), there["parameters"].pop("time_limit_s")) == (None, 100)
    assert there["status"] == "measured"
    assert json.dumps(there).replace(json.dumps(str(tmp_path / "b"))[1:-1], json.dumps(str(tmp_path / "a"))[1:-1]) == json.dumps(here)
    for one, two in zip(here["paths"], there["paths"], strict=True):
        assert [Path(i["png"]).read_bytes() for i in one["images"]] == [Path(i["png"]).read_bytes() for i in two["images"]]
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize("kw", [{"time_limit_s": 4}, {"time_limit_s": True}, {"time_limit_s": float("inf")}, {"image_dir": ""}, {"image_dir": "FILE"}])
def test_a_bad_limit_or_folder_is_refused(tmp_path: Path, kw: dict) -> None:
    pcb = board(tmp_path, *BIG, seg((100, 80), (120, 80)))
    kw = {k: str(pcb) if v == "FILE" else v for k, v in kw.items()}
    assert ask(pcb, **kw)["status"] == "error"


# --- the pictures -----------------------------------------------------------------------------------------------------


def pixel(image: dict, x: float, y: float) -> tuple[int, int, int]:
    (x0, y0, x1, y1), (left, top, wide, high) = image["region_mm"], image["region_px"]
    with Image.open(image["png"]) as png:
        return png.convert("RGB").getpixel((left + int((x - x0) / (x1 - x0) * wide), top + int((y - y0) / (y1 - y0) * high)))


def read_off(image: dict, x: float, y: float) -> float:
    """The density at a place, read as a person does: the same colour is sought on the scale bar of the picture."""
    colour = np.array(pixel(image, x, y), dtype=int)
    left, top, _wide, high = image["region_px"]
    with Image.open(image["png"]) as png:
        bar = np.array(png.convert("RGB"), dtype=int)[top + high + 17, left + 30: left + 510]
    off = np.abs(bar - colour).sum(axis=1)
    assert off.min() <= 6, f"{colour} is not a colour of the scale"
    low, end = image["scale_a_per_mm2"]
    return low * (end / low) ** (float(np.flatnonzero(off == off.min()).mean()) / 479)


def coloured(image: dict) -> int:
    left, top, wide, high = image["region_px"]
    with Image.open(image["png"]) as png:
        part = np.array(png.convert("RGB"), dtype=int)[top: top + high, left: left + wide]
    return int(((part.max(axis=2) - part.min(axis=2)) > 30).sum())


def test_a_plain_track_has_the_density_worked_out_by_hand(tmp_path: Path) -> None:
    path = only(ask(board(tmp_path, *BIG, seg((100, 80), (120, 80), 1.0)), image_dir=str(tmp_path / "out")))
    front, back = path["images"]
    assert (front["layer"], front["carries_current"], back["layer"], back["carries_current"]) == ("F.Cu", True, "B.Cu", False)
    for x, y in ((107.3, 80.3), (113.1, 79.7)):
        assert read_off(front, x, y) == pytest.approx(10 / (1.0 * T), rel=0.03)  # 10 A over 1 mm x 35 um
    assert pixel(front, 107.3, 80.6) == pixel(front, 107.3, 79.4) == (255, 255, 255)  # the track ends at 80.5
    assert coloured(back) == 0


def test_every_layer_has_its_picture_with_its_own_thickness(tmp_path: Path) -> None:
    pcb = four(tmp_path, smd("J1", 100, 80, (2, 2)), smd("J2", 120, 80, (2, 2), layer="B.Cu"), via(110, 80),
               seg((100, 80), (110, 80), 1.0), seg((110, 80), (120, 80), 1.0, "B.Cu"), seg((110, 80), (110, 84), 1.0, "In1.Cu"))
    path = only(ask(pcb, copper_um={"F.Cu": 35, "B.Cu": 70}, image_dir=str(tmp_path / "out")))
    images = {i["layer"]: i for i in path["images"]}
    assert list(images) == ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]
    assert read_off(images["F.Cu"], 105, 80.3) == pytest.approx(10 / T, rel=0.03)
    assert read_off(images["B.Cu"], 115, 80.3) == pytest.approx(10 / T / 2, rel=0.03)
    assert [images[n]["carries_current"] for n in ("In1.Cu", "In2.Cu")] == [False, False]
    assert pixel(images["In1.Cu"], 110, 81.5) == view._STILL  # copper that hangs on one via carries nothing
    assert len({str(i["scale_a_per_mm2"]) + str(i["region_mm"]) for i in images.values()}) == 1


def test_a_path_without_a_figure_has_no_picture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = tmp_path / "out"
    broken = ask(board(tmp_path / "a", *BIG, seg((100, 80), (105, 80))), image_dir=str(out))
    assert broken["paths"][0]["status"] == "no_path" and broken["paths"][0]["images"] == []
    pcb = board(tmp_path / "b", *BIG, seg((100, 80), (120, 80)))
    monkeypatch.setattr(sc, "MAX_TRIANGLES", 1)
    assert ask(pcb, image_dir=str(out))["paths"][0]["images"] == [] and not out.exists()


def test_a_picture_that_fails_leaves_the_figure_and_is_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = board(tmp_path, *BIG, seg((100, 80), (120, 80)))
    (tmp_path / "file").write_text("x")
    report = ask(pcb, image_dir=str(tmp_path / "file" / "below"))
    assert report["status"] == "incomplete" and report["paths"][0]["resistance_mohm"] > 0 and report["paths"][0]["images"] == []
    assert "the picture of F.Cu was not written" in report["incomplete_reasons"][0]
    monkeypatch.setattr(view, "draw", lambda _s: 1 / 0)
    report = ask(pcb, image_dir=str(tmp_path / "out"))
    assert report["status"] == "incomplete" and report["paths"][0]["resistance_mohm"] > 0
    assert "could not be drawn: ZeroDivisionError" in report["incomplete_reasons"][0]


def test_the_scale_ends_above_the_peak_and_its_ticks_are_round() -> None:
    assert [view.scale_top(v) for v in (285.7, 100.0, 101, 0.03)] == [500, 100, 200, 0.05]
    assert view.ticks(500) == [0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500]
    ends = view.colours(np.array([1e-9, 0.5, 500, 1e9]), 500)
    assert (ends[0] == ends[1]).all() and (ends[2] == ends[3]).all() and (ends[1] != ends[2]).any()


# --- review of 35c0126 -------------------------------------------------------------------------------------------------


def test_a_track_between_two_pixel_rows_is_not_called_free_of_current(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """0.1 mm wide and 200 mm long at y = 80.03: no pixel centre meets it, but it carries everything."""
    pcb = board(tmp_path, smd("J1", 100, 80, (2, 2)), smd("J2", 300, 80, (2, 2)), seg((100, 80.03), (300, 80.03), 0.1))
    drawn, real = [], view.headline
    monkeypatch.setattr(view, "headline", lambda *a: drawn.append(real(*a)) or drawn[-1])
    path = only(ask(pcb, current=1.0, image_dir=str(tmp_path / "out")))
    front, back = path["images"]
    assert (front["carries_current"], back["carries_current"]) == (True, False)
    assert (front["visible"], back["visible"]) == (False, False)
    assert drawn == [
        "F.Cu, 35 um copper: carries current, but no pixel of this picture meets its copper", "B.Cu, 35 um copper: no current of this path on this layer"]


def test_a_loop_at_one_potential_carries_nothing(tmp_path: Path) -> None:
    pcb = board(tmp_path, smd("J1", 100, 80, (2, 4)), smd("J2", 120, 80, (2, 4)), seg((100, 80), (120, 80), 1.0),
                via(100, 79), via(100, 81), seg((100, 79), (100, 81), 0.5, "B.Cu"))
    images = only(ask(pcb, image_dir=str(tmp_path / "out")))["images"]
    assert [i["carries_current"] for i in images] == [True, False] and coloured(images[1]) == 0


def test_the_tool_passes_the_limit_and_the_folder_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import anyio
    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets import verification

    mcp = MCPServer("test")
    verification.build(mcp)
    tool = {t.name: t.fn for t in mcp._tool_manager.list_tools()}["report_copper_resistance"]  # type: ignore[attr-defined]
    seen = []
    monkeypatch.setattr(cr, "_limited", lambda request, _tmp, limit, _began, **_kw: seen.append((limit, request["pictures"])) or {"paths": []})
    pcb = str(board(tmp_path, *BIG, seg((100, 80), (120, 80))))
    anyio.run(lambda: tool(pcb, PATHS))
    anyio.run(lambda: tool(pcb, PATHS, time_limit_s=33, image_dir=str(tmp_path / "out")))
    assert seen == [(120, False), (33, True)]


def request(pcb: Path) -> dict:
    return {"pcb_path": str(pcb), "paths": PATHS[:1], "copper_temp_c": 20.0, "via_plating_um": 20.0, "copper_um": None, "tolerance_percent": 2.0, "pictures": True}


def test_the_worker_ends_cleanly(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BIG, seg((100, 80), (120, 80)))
    (tmp_path / "request.json").write_text(json.dumps(request(pcb)))
    with subprocess.Popen([*cr._worker_command(), str(tmp_path)], stdin=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        assert child.wait(60) == 0 and child.stderr.read() == b""
    assert "report" in json.loads((tmp_path / "parts.jsonl").read_text().splitlines()[-1])


def test_the_figures_are_handed_over_before_the_drawing_and_the_mark_is_of_the_board_that_was_read(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = board(tmp_path, *BIG, seg((100, 80), (120, 80)))
    names = []
    for change in (False, True):
        parts, before, real, solve_ = [], [], view.draw, sc.solve

        def draw(subject, parts=parts, before=before, real=real):
            before.extend(parts)
            return real(subject)

        def saved_meanwhile(*args, change=change, solve_=solve_):
            if change:
                root = write_layer.load(pcb)
                root.append(parse_string(seg((100, 90), (120, 90), net=w.GND)))
                write_layer.save(root, pcb)
            return solve_(*args)

        monkeypatch.setattr(view, "draw", draw)
        monkeypatch.setattr(sc, "solve", saved_meanwhile)
        report = cr.calculate(request(pcb), tmp_path, parts.append)
        monkeypatch.undo()
        assert before[-1]["row"]["resistance_mohm"] == report["paths"][0]["resistance_mohm"] and before[-1]["why"] == [cr._NO_PICTURES]
        assert [p for p in parts if "path" in p][-1]["why"] == []
        names.append([i["png"] for i in report["paths"][0]["images"]])
    assert names[0] == names[1]


def test_a_folder_name_no_system_takes_is_refused_first(tmp_path: Path) -> None:
    assert ask(board(tmp_path, *BIG, seg((100, 80), (120, 80))), image_dir="a\0b")["status"] == "error"


def test_a_board_that_cannot_be_read_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = board(tmp_path, *BIG, seg((100, 80), (120, 80)))

    def denied(_self: Path) -> bytes:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "read_bytes", denied)
    report = ask(pcb)
    assert report["status"] == "error" and report["reason"].startswith("could not read the board")
