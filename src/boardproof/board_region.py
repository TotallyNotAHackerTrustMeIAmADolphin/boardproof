"""render_board_region (GitHub issue 381): rectangular regions of a board as 2D copper PNGs.

The board copy is exported once with ``kicad-cli pcb export pdf --mode-single --layers B.Cu,F.Cu`` (front copper
drawn last, so on top) in KiCad's built-in default theme, and every region is cropped from that one PDF by
``png_render.render_pdf_regions`` in one child process, as ``render_region`` does for schematics.

Coordinate mapping, measured with kicad-cli 10.0.7 on the pic_programmer demo: the PDF page is the board's paper
(A4: 841.896 x 595.296 points), origin top-left, y downwards like the board's own coordinates, one millimetre is
``72 / 25.4`` points; cropping the raw Edge.Cuts box gives exactly the board. Region bounds are checked against that
box read from the raw tokens (``raw_geometry.read_board_outline``), never against ``kicad_tools`` properties.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any

from boardproof import kicad_cli, png_render, raw_geometry
from boardproof.sheet_authoring import SheetAuthoringError
from boardproof.render_region import DPI_MAX, DPI_MIN, MAX_PIXELS, POINTS_PER_MM, _name, _number, _page_size_mm, png_size

_EPS = 1e-6
NOTE = ("A human-style visual check only, never evidence: front copper (F.Cu) red, back copper (B.Cu) blue in "
        "KiCad's default theme, with pads and vias; drill holes are white. pcb_run_drc lists problems; only "
        "verify_board gives a verdict on the board.")


def _refuse(code: str, reason: str, **details: Any) -> dict[str, Any]:
    return {"status": "incomplete", "ok": False, "code": code, "reason": reason, "authoritative": False, **details}


def read_regions(regions: Any, dpi: Any, dpi_max: int = DPI_MAX) -> list[tuple[float, float, float, float]] | dict[str, Any]:
    """The checked ``[x1, y1, x2, y2]`` boxes of ``regions``, or the refusal; also for ``render_board_routing``."""
    if not isinstance(regions, list) or not regions:
        return _refuse("invalid_spec", "regions must be a non-empty list of [x1, y1, x2, y2] in board millimetres")
    if isinstance(dpi, bool) or not isinstance(dpi, int) or not DPI_MIN <= dpi <= dpi_max:
        return _refuse("invalid_spec", f"dpi must be an integer from {DPI_MIN} to {dpi_max}; got {dpi!r}")
    boxes: list[tuple[float, float, float, float]] = []
    for k, region in enumerate(regions):
        if not isinstance(region, (list, tuple)) or len(region) != 4:
            return _refuse("invalid_spec", f"region {k} must be [x1, y1, x2, y2]; got {region!r}")
        try:
            box = tuple(_number(v, n) for v, n in zip(region, ("x1", "y1", "x2", "y2"), strict=True))
        except SheetAuthoringError as exc:
            return _refuse("invalid_spec", f"region {k}: {exc}")
        if box[2] <= box[0] or box[3] <= box[1]:
            return _refuse("invalid_spec", f"region {k} is empty: it needs x2 > x1 and y2 > y1; got {list(box)}")
        pixels = (box[2] - box[0]) / 25.4 * dpi * (box[3] - box[1]) / 25.4 * dpi
        if pixels > MAX_PIXELS:
            return _refuse("region_too_large", f"region {k} would be about {pixels / 1e6:.0f} million pixels at {dpi} dpi; "
                           f"the limit is {MAX_PIXELS // 10**6} million: take a smaller region or a lower dpi")
        boxes.append(box)  # type: ignore[arg-type]
    return boxes


def render_board_region(pcb_path: str, regions: Any, output_dir: str, dpi: Any = 300) -> dict[str, Any]:
    """Read-only for the board: each ``[x1, y1, x2, y2]`` mm region of ``pcb_path`` as a PNG in ``output_dir``."""
    boxes = read_regions(regions, dpi)
    if isinstance(boxes, dict):
        return boxes
    board = Path(pcb_path)
    if not board.is_file() or board.suffix != ".kicad_pcb":
        return _refuse("file_not_found", f"board not found: {board}")
    try:
        outline = raw_geometry.read_board_outline(board)
    except (raw_geometry.RawGeometryError, ValueError, OSError) as exc:
        return _refuse("board_unreadable", f"the board outline could not be read: {exc}")
    if outline.bbox_mm is None or outline.problems:  # fail closed: without an exact box "inside the board" is unknown
        return _refuse("board_outline_unknown", "the board's Edge.Cuts box could not be measured exactly; nothing was rendered",
                       problems=list(outline.problems))
    bx0, by0, bx1, by1 = outline.bbox_mm
    for k, box in enumerate(boxes):
        if box[0] < bx0 - _EPS or box[1] < by0 - _EPS or box[2] > bx1 + _EPS or box[3] > by1 + _EPS:
            return _refuse("region_outside_board", f"region {k} {list(box)} mm is not inside the board's Edge.Cuts box "
                           f"{[bx0, by0, bx1, by1]} mm", board_box_mm=[bx0, by0, bx1, by1])

    with tempfile.TemporaryDirectory(prefix="boardproof-board-region-") as tmp:
        copy = Path(tmp) / board.name  # kicad-cli never sees the project folder
        shutil.copyfile(board, copy)
        pdf = Path(tmp) / "board.pdf"
        try:
            proc = kicad_cli._run(["pcb", "export", "pdf", "--mode-single", "--layers", "B.Cu,F.Cu",
                                   "--theme", "_builtin_default", "-o", str(pdf), str(copy)])
        except kicad_cli.KicadCliError as exc:
            return _refuse("kicad_cli_failed", str(exc))
        if proc.returncode != 0 or not pdf.is_file():
            return _refuse("kicad_cli_failed", f"kicad-cli pcb export pdf failed (exit {proc.returncode}): {proc.stderr}")
        page = _page_size_mm(pdf)
        if page is None or bx1 > page[0] + _EPS or by1 > page[1] + _EPS or bx0 < 0 or by0 < 0:
            return _refuse("board_off_page", "the board does not lie on the plotted page (or the page size is unreadable), "
                           "so a crop would miss copper; nothing was rendered")
        rendered = png_render.render_pdf_regions(pdf, [(1, tuple(v * POINTS_PER_MM for v in b)) for b in boxes], dpi)  # type: ignore[misc]
    images = []
    out_dir = Path(output_dir)
    for k, box in enumerate(boxes):
        data = rendered.images[k]
        if data is None:
            return _refuse("png_render_failed", f"png_render_failed: region {k}: {rendered.failures.get(k)}", images=images)
        target = out_dir / _name(board.stem, box, dpi)
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        except OSError as exc:
            return _refuse("output_dir_unusable", f"the PNG could not be written to {out_dir}: {exc}", images=images)
        width, height = png_size(data)
        images.append({"png": str(target), "region_mm": list(box), "width_px": width, "height_px": height})
    return {"status": "ok", "ok": True, "authoritative": False, "images": images, "dpi": dpi,
            "board_box_mm": [bx0, by0, bx1, by1], "note": NOTE}
