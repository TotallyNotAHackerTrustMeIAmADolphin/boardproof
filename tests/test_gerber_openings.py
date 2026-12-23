"""gerber_openings (GitHub issue 467): the reader refuses what it does not know, and agrees with KiCad's own geometry."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path

import pytest
from shapely.geometry import Point

from boardproof import gerber_openings, kicad_cli
from boardproof.gerber_openings import GerberError, parse

HEAD = "%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG01*\n%ADD10C,1.000000*%\n%ADD11R,2.000000X1.000000*%\n%ADD12O,3.000000X1.000000*%\n"
END = "M02*\n"


def dark(body: str):
    return parse(HEAD + body + END)


def test_flashes_have_their_size_and_y_points_down() -> None:
    assert dark("D10*\nX5000000Y-7000000D03*\n").contains(Point(5, 7))
    assert dark("D10*\nX0Y0D03*\n").area == pytest.approx(math.pi / 4, rel=1e-3)
    assert dark("D11*\nX0Y0D03*\n").bounds == pytest.approx((-1, -0.5, 1, 0.5))
    assert dark("D12*\nX0Y0D03*\n").area == pytest.approx(2 + math.pi / 4, rel=1e-3)


def test_regions_with_arcs_strokes_and_clear_polarity() -> None:
    circle = "G36*\nG01*\nX1000000Y0D02*\nG75*\nG03*\nX1000000Y0I-1000000J0D01*\nG01*\nG37*\n"
    assert dark(circle).area == pytest.approx(math.pi, rel=1e-3)
    half = "G36*\nG01*\nX1000000Y0D02*\nG75*\nG02*\nX-1000000Y0I-1000000J0D01*\nG01*\nX1000000Y0D01*\nG37*\n"
    assert dark(half).area == pytest.approx(math.pi / 2, rel=1e-3)
    assert dark(half).contains(Point(0, 0.5))  # clockwise from the right, y up in the file: the lower half
    square = "X{0}000000Y0D02*\nX{1}000000Y0D01*\nX{1}000000Y1000000D01*\nX{0}000000Y1000000D01*\nX{0}000000Y0D01*\n"
    two = "G36*\nG01*\n" + square.format(0, 1) + square.format(5, 6) + "G37*\n"  # one region, two contours
    assert dark(two).area == pytest.approx(2.0)
    assert dark("D10*\nX0Y0D02*\nX4000000Y0D01*\n").area == pytest.approx(4 + math.pi / 4, rel=1e-3)
    assert dark("D11*\nX0Y0D03*\n%LPC*%\nD10*\nX0Y0D03*\n").area == pytest.approx(2 - math.pi / 4, rel=1e-3)


@pytest.mark.parametrize("text, reason", [
    (HEAD + "D10*\nX0Y0D03*\n", "cut off"),
    (HEAD + "D10*\nX0Y0D0", "ends inside"),
    (HEAD + "%AMRect*21,1,1,1,0,0,0*%\n" + END, "not supported"),
    (HEAD + "%ADD13C,1.0X0.5*%\n" + END, "not supported"),
    (HEAD + "%SRX2Y2I1J1*%\n" + END, "not supported"),
    (HEAD + "%LMX*%\n" + END, "not supported"),
    (HEAD + "G74*\n" + END, "not supported"),
    (HEAD + "D99*\n" + END, "not defined"),
    (HEAD + "D11*\nX0Y0D02*\nX1000000Y0D01*\n" + END, "not round"),
    (HEAD + "G36*\nX0Y0D02*\nX1000000Y0D01*\nX1000000Y1000000D01*\nG37*\n" + END, "not closed"),
    (HEAD + "G36*\nX0Y0D02*\n" + END, "inside a region"),
    (HEAD.replace("MOMM", "MOIN") + "D10*\nX0Y0D03*\n" + END, "inches"),
    ("%LPD*%\n%ADD10C,1.0*%\nD10*\nX0Y0D03*\n" + END, "format"),
    (HEAD + "X0Y0D03*\n" + END, "without an aperture"),
    (HEAD + "D10*\nG02*\nX0Y0D02*\nX1000000Y0I500000J0D01*\n" + END, "G75"),
    (HEAD + END + "D10*\n", "after the end"),
])
def test_what_the_reader_does_not_know_is_refused(text: str, reason: str) -> None:
    with pytest.raises(GerberError, match=reason):
        parse(text)


def test_a_missing_plot_or_a_failed_export_raises() -> None:
    with pytest.raises(kicad_cli.KicadCliError):
        gerber_openings.read_openings(Path(__file__))  # not a board


def test_a_layer_without_a_file_raises(tmp_path, monkeypatch, kicad_demo) -> None:
    monkeypatch.setitem(kicad_cli.GERBER_FUNCTIONS, "B.Paste", "SolderPaste,Nowhere")
    with pytest.raises(kicad_cli.KicadCliError, match="B.Paste"):
        gerber_openings.read_openings(kicad_demo("stickhub") / "StickHub.kicad_pcb")


@pytest.mark.parametrize("folder, name", [  # two boards without mask or paste graphics, which the oracle does not draw
    ("cm5_minima", "CM5_MINIMA_3.kicad_pcb"), ("royalblue54L_feather", "RoyalBlue54L-Feather.kicad_pcb"),
])
def test_openings_agree_with_kicads_own_pad_geometry(tmp_path, kicad_demo, folder, name) -> None:
    """KiCad's pcbnew says for points around every pad whether they are open; points within 5 um of an edge are left out."""
    from tests import _kicad_oracle

    board = kicad_demo(folder) / name
    openings = gerber_openings.read_openings(board)
    from boardproof import raw_geometry

    points = []
    for fp in raw_geometry.read_footprints(board):
        for pad in fp.pads:
            w, h = pad.size_mm
            for dx, dy in ((0, 0), (0.45, 0.45), (-0.45, 0.45), (0.55, 0), (0, 0.55), (0.7, 0.7)):
                points.append(raw_geometry.place(pad.at_mm, pad.angle_deg, (w * dx, h * dy)))
    assert len(points) > 1000
    listed = tmp_path / "points.json"
    listed.write_text(json.dumps([[round(x * 1e6), round(y * 1e6)] for x, y in points]), encoding="utf-8")
    named = os.environ.get("KICAD_PYTHON_PATH")  # the cloud container: /usr/bin/python3 there cannot import wx
    python = Path(named) if named else _kicad_oracle.kicad_python()
    script = _kicad_oracle.DUMP_SCRIPT.with_name("_pcbnew_mask_oracle.py")
    kicad = _kicad_oracle._run_pcbnew_script(python, script, [board, listed], tmp_path)
    for layer, answers in kicad.items():
        parts = getattr(openings[layer], "geoms", [openings[layer]])
        from shapely import STRtree

        tree, edges = STRtree(list(parts)), STRtree([p.boundary for p in parts])
        wrong = [
            point for point, answer in zip(points, answers, strict=True)
            if not len(edges.query(Point(point), predicate="dwithin", distance=0.005))
            and bool(len(tree.query(Point(point), predicate="within"))) != answer
        ]
        assert not wrong, (layer, len(wrong), wrong[:5])
    assert any(kicad["F.Mask"]) and any(kicad["F.Paste"])
