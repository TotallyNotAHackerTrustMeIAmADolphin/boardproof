"""The check part_pairs of report_board_tidiness (src/boardproof/board_tidiness.py; GitHub issue 540).

Boards: the ``simple_led`` fixture (outline x 136 to 161, y 77.5 to 97.5) plus footprints added through the write layer.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.test_alignment_offsets import _uuid, board

from boardproof import board_tidiness as bt


def conn(ref, x, y, angle=0, value="FUSE", lib="F:Holder", side="F.Cu", pads=((-1, 0), (1, 0))) -> str:
    """A footprint with a value; a pad's stored angle is board-absolute, so it carries the footprint's."""
    body = " ".join(f'(pad "{i}" smd rect (at {px} {py} {angle}) (size 0.8 0.9) (layers "{side}") {_uuid()})'
                    for i, (px, py) in enumerate(pads, 1))
    prop = "" if value is None else f'(property "Value" "{value}" (at 0 0 0) (layer "F.Fab") {_uuid()})'
    return (f'(footprint "{lib}" (layer "{side}") {_uuid()} (at {x} {y} {angle}) '
            f'(property "Reference" "{ref}" (at 0 0 0) (layer "F.SilkS") {_uuid()}) {prop} {body})')


def report(tmp_path: Path, *parts: str, **kw) -> dict:
    kw.setdefault("detail", True)
    return bt.report_board_tidiness(board(tmp_path, *parts), ["part_pairs"], **kw)


def pairs(tmp_path: Path, *parts: str, **kw) -> list[dict]:
    return report(tmp_path, *parts, **kw)["checks"]["part_pairs"]["findings"]


# --- the board's middle (x 148.5, y 87.5; 25 x 20 mm) ---


def test_a_pair_almost_mirrored_about_the_board_is_named(tmp_path: Path) -> None:
    [f] = pairs(tmp_path, conn("J1", 139, 80), conn("J2", 156, 80))
    assert (f["kind"], f["parts"], f["axis"], f["offset_mm"], f["nearest_alignment_mm"]) == ("pair_off_centre", ["J1", "J2"], "x", -1.0, [148.5])
    assert "middle at x 147.5000, 1.0000 mm from the board's middle x 148.5000" in f["line"]


def test_a_board_whose_outline_cannot_be_measured_is_incomplete(tmp_path: Path, monkeypatch) -> None:
    from boardproof import raw_geometry

    parts = conn("F1", 200, 50), conn("F2", 230, 50)
    for box, problems, why in ((None, (), "no outline"), ((0, 0, 1, 1), ("collinear arc",), "collinear arc")):
        monkeypatch.setattr(raw_geometry, "read_board_outline", lambda _r, b=box, p=problems: raw_geometry.BoardOutline((), b, p))
        out = report(tmp_path / why[:2], *parts)
        assert out["status"] == "incomplete" and why in out["not_measured"][0]["reasons"][0]
        assert "middle" in out["not_measured"][0]["reasons"][0]


# --- parameters, texts, size ---


@pytest.mark.parametrize("kw", [
    {"pair_patterns": [1]},
])
def test_bad_parameters_are_refused(tmp_path: Path, kw: dict) -> None:
    assert report(tmp_path, **kw)["status"] == "error"


def test_a_named_group_is_never_many(tmp_path: Path) -> None:
    parts = [conn(f"X{i}", 200 + 20 * i, 50 + (i == 9) * 2.5) for i in range(1, 10)]
    assert [f["kind"] for f in pairs(tmp_path, *parts, pair_patterns=["X*"])] == ["pair_off_line"]


def test_the_grid_counts_from_its_origin_and_a_row_is_left_to_part_rows(tmp_path: Path, monkeypatch) -> None:
    from boardproof import raw_geometry

    origins = raw_geometry.BoardOrigins((0.0, 0.0), (0.2, 0.0))
    monkeypatch.setattr(raw_geometry, "read_origins", lambda _r: origins)
    row = [conn(f"R{i}", 200 + 4 * i, 50, value="1k", lib="R:R") for i in (1, 2, 3)]
    found = pairs(tmp_path, conn("F1", 200.2, 90), conn("F2", 230, 90), *row, grid_mm=0.5)
    assert [(f["parts"], f["offset_xy_mm"]) for f in found] == [(["F2"], [-0.2, 0.0])]


def test_a_part_without_pads_is_not_counted_as_absent(tmp_path: Path) -> None:
    reasons = report(tmp_path, conn("X1", 200, 50), conn("X2", 230, 51, pads=()), pair_patterns=["X*"])["not_measured"][0]["reasons"]
    assert any(r.startswith("pair_patterns 'X*': 1 part(s) with pads on the front, 0 on the back") for r in reasons)
