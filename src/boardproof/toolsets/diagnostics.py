"""Visual diagnostic toolset -- archived backlog "Phase 3.5".

Explicitly a *secondary, non-authoritative* aid per docs/ARCHITECTURE.md's
"geometry over vision" principle. Rendering a board/schematic and looking
at it can catch things geometric checks structurally can't (silkscreen
legibility, overall layout sanity, visually-confusing-but-electrically-
valid wiring) -- but it is never a substitute for pcb_run_drc/sch_run_erc/
pcb_check_collisions, which is why every result here carries an explicit
authoritative: false field.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from mcp.server.mcpserver import MCPServer

from boardproof import sheet_tree, write_layer
from boardproof.kicad_cli import PRL_SENTENCE, KicadCliError, export_sch_pdf, export_svg
from boardproof.png_render import PngRenderError, render_pdf_pages

_PCB_NOTE = (
    "A human-style visual sanity check only, never evidence. pcb_run_drc and "
    "pcb_check_collisions list problems; only verify_board gives a verdict on the board."
)
_SCH_NOTE = (
    "A human-style visual sanity check only, never evidence. sch_run_erc lists ERC "
    "violations; only verify_board gives a verdict on the board."
)


def _unwritable(exc: OSError) -> dict:
    return {"status": "incomplete", "reason": f"output_dir_unwritable: {exc}", "authoritative": False}


def _render(input_path: str | Path, output_dir: str | Path, note: str, **extra_args: str) -> dict:
    input_path = Path(input_path)
    if not input_path.is_file():
        return {"status": "incomplete", "reason": f"file not found: {input_path}", "authoritative": False}
    try:  # created here so a failure is named for what was checked
        Path(output_dir).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return _unwritable(exc)
    before = _mtimes(Path(output_dir), "*.svg")
    try:
        out_dir = export_svg(input_path, output_dir, **extra_args)
    except KicadCliError as exc:
        return {"status": "incomplete", "reason": str(exc), "authoritative": False}
    except OSError as exc:  # e.g. kicad-cli could not start
        return {"status": "incomplete", "reason": f"os_error: {exc}", "authoritative": False}
    # only files this run wrote; an older run's SVG stays on disk and is reported as stale
    # shortcut: coarse-timestamp filesystems (FAT/exFAT, some shares) can misreport a same-tick rewrite as stale;
    # with no fresh SVG left the result is incomplete, never ok. Upgrade to a per-run output folder if that bites.
    images, stale = [], []
    for p, mtime in sorted(_mtimes(Path(out_dir), "*.svg").items()):
        (stale if before.get(p) == mtime else images).append(str(p))
    if not images:
        return {
            "status": "incomplete",
            "reason": "kicad-cli reported success but no .svg files were found in the output directory",
            "authoritative": False,
        }
    result = {"status": "ok", "images": images, "authoritative": False, "note": note}
    if stale:
        result["stale_files"] = stale
    return result


def _mtimes(folder: Path, pattern: str) -> dict[Path, int]:
    return {p: p.stat().st_mtime_ns for p in folder.glob(pattern)}


_PNG_DPI_MIN, _PNG_DPI_MAX = 50, 600


def _png_pages(sch_path: Path, output_dir: Path, dpi: int) -> tuple[Path, list[str]]:
    """Rasterise the schematic's PDF export (one PNG per sheet) at ``dpi``.

    The raster step runs in a child process (boardproof.png_render): PDFium is not thread-safe
    and a native crash there must not take the server down (build ticket 104).
    """
    pdf = export_sch_pdf(sch_path, output_dir / f"{sch_path.stem}.pdf")
    return pdf, render_pdf_pages(pdf, output_dir, sch_path.stem, dpi)


def _sheet_pages(sch_path: Path) -> list[dict] | str:
    """The root and each sheet symbol of the root, ordered by page number, from raw tokens.

    The PDF bookmarks are in the installed KiCad's language, so the page number of each sheet
    instance in the root file names a PNG page. KiCad's plotter orders the pages with
    SCH_SHEET_LIST::SortByHierarchicalPageNumbers (eeschema/sch_plotter.cpp, sch_sheet_path.cpp): a
    parent before its children, so the root is always first whatever its number, and siblings by
    SCH_SHEET::ComparePageNum (numeric for integer page numbers). A reason string when that is not certain.
    """
    try:
        root = write_layer.load(sch_path)
    except Exception as exc:  # noqa: BLE001 -- any parse failure leaves the pages unnamed, never guessed
        return f"root_unreadable: {exc}"
    def page_of(paths: list, *wanted: str | None) -> str | None:
        found = [pg.get_string(0) for p in paths if p.get_string(0) in wanted for pg in p.find_children("page")]
        return found[0] if len(found) == 1 else None

    uuids = root.find_children("uuid")
    root_path = f"/{uuids[0].get_string(0)}" if len(uuids) == 1 else None
    pages = [{"sheet": "/", "file": sch_path.name,
              "page": page_of([p for si in root.find_children("sheet_instances") for p in si.find_children("path")],
                              "/", root_path)}]  # newer files write "/", older ones the root uuid
    for sheet in root.find_children("sheet"):
        paths = [p for inst in sheet.find_children("instances") for proj in inst.find_children("project")
                 for p in proj.find_children("path")]
        pages.append({"sheet": sheet_tree.sheet_name_property(sheet), "file": sheet_tree.sheet_file_property(sheet)[0],
                      "page": page_of(paths, root_path)})
    numbers = [e["page"] for e in pages]
    # ASCII digits only ("\u00b2" is isdigit); "1" and "01" are one number, so their order is undecided
    if not all(n and n.isascii() and n.isdigit() for n in numbers) or len({int(n) for n in numbers}) != len(numbers):
        return f"page numbers not all distinct numbers: {numbers}"
    return pages[:1] + sorted(pages[1:], key=lambda e: int(e["page"]))


def _stale_pngs(output_dir: Path, stem: str, written: list[str]) -> list[str]:
    # Lists output PNGs only, never sheets; kept out of build so the sheet-reader scan stays exact.
    return [str(p) for p in sorted(output_dir.glob(f"{stem}-page*.png")) if str(p) not in written]


def build(mcp: MCPServer) -> list[str]:
    def render_board_diagnostic(pcb_path: str, output_dir: str, layers: str | None = None) -> dict:
        """Render a .kicad_pcb to SVG for human/vision-assisted sanity checking.

        NOT a correctness check -- see pcb_run_drc / pcb_check_collisions for
        that. This is for catching things geometry checks can't, e.g.
        silkscreen legibility or an obviously-wrong-looking layout.
        """
        kwargs = {"layers": layers} if layers else {}
        return _render(pcb_path, output_dir, _PCB_NOTE, **kwargs)

    def render_schematic_diagnostic(sch_path: str, output_dir: str, png_dpi: int | None = None) -> dict:
        """Render a .kicad_sch to SVG for human/vision-assisted sanity checking.

        Optional png_dpi (50-600) also writes one PNG per sheet at that
        resolution (A4 at 200 dpi is about 2339 x 1654 px) under png_images.

        NOT a correctness check -- see sch_run_erc for that. This is for
        catching things ERC can't, e.g. wiring that's electrically valid but
        visually confusing.
        """
        if png_dpi is not None and not (_PNG_DPI_MIN <= png_dpi <= _PNG_DPI_MAX):
            return {
                "status": "incomplete",
                "reason": f"png_dpi must be between {_PNG_DPI_MIN} and {_PNG_DPI_MAX}, got {png_dpi}",
                "authoritative": False,
            }
        result = _render(sch_path, output_dir, _SCH_NOTE)
        if png_dpi is None or result["status"] != "ok":
            return result
        try:
            pdf, result["png_images"] = _png_pages(Path(sch_path), Path(output_dir), png_dpi)
            result["pdf"] = str(pdf)
            pages = _sheet_pages(Path(sch_path))
            if isinstance(pages, list) and len(pages) != len(result["png_images"]):  # e.g. nested sheets
                pages = f"{len(pages)} sheets in the root, {len(result['png_images'])} PNG pages"
            if isinstance(pages, str):
                result["png_sheets_unknown"] = pages
            else:
                result["png_sheets"] = [{"png": png, **e} for png, e in zip(result["png_images"], pages, strict=True)]
            stale = _stale_pngs(Path(output_dir), Path(sch_path).stem, result["png_images"])
            if stale:
                result["stale_files"] = result.get("stale_files", []) + stale
        except KicadCliError as exc:
            return {"status": "incomplete", "reason": str(exc), "authoritative": False}
        except OSError as exc:  # e.g. the PDF's folder cannot be created; the SVGs stay returned
            return {
                "status": "incomplete",
                "refusal": "png_export_failed",
                "reason": f"png_export_failed: {exc}",
                "images": result["images"],
                "authoritative": False,
            }
        except PngRenderError as exc:
            # The SVGs (and the PDF, where kicad-cli wrote it) stay returned.
            pdf = Path(output_dir) / f"{Path(sch_path).stem}.pdf"
            refusal = {
                "status": "incomplete",
                "refusal": "png_render_failed",
                "reason": f"png_render_failed: {exc}",
                "images": result["images"],
                "authoritative": False,
            }
            if pdf.is_file():
                refusal["pdf"] = str(pdf)
            return refusal
        return result

    def render_region(sch_path: str, x1: float, y1: float, x2: float, y2: float, output_dir: str, dpi: int = 300) -> dict:
        """Render one rectangular area of a schematic sheet to a PNG at a stated resolution.

        sch_path: a sheet file; it is exported as the root of its own tree (a sheet that
        another sheet uses may show references as the sheet itself stores them). x1, y1, x2, y2:
        the area in the sheet's own millimetres, x to the right and y downwards from the top-left
        corner of the page, the numbers of the .kicad_sch file; x2 > x1, y2 > y1, inside the page.
        dpi: 50-600, default 300; a region over about 30 million pixels is refused.
        The PNG is written to output_dir; its size is the region size at that dpi.

        NOT a correctness check -- see sch_run_erc for that.
        """
        from boardproof import render_region as _render_region

        return _render_region.render_region(sch_path, x1, y1, x2, y2, output_dir, dpi)

    mcp.add_tool(
        render_board_diagnostic,
        name="render_board_diagnostic",
        description=(
            "Render a PCB to SVG image(s) as a non-authoritative, human-style visual "
            "sanity check (silkscreen legibility, a layout that looks wrong). Always returns "
            "authoritative: false: an image is never evidence. pcb_run_drc and "
            "pcb_check_collisions list problems; neither is a verdict. Only verify_board gives "
            "one, and only its PASS may be reported as routed or done. SVGs of an older run "
            "left in output_dir are not listed in images but named in stale_files. "
            + PRL_SENTENCE
        ),
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            # Re-running with the same output_dir overwrites the same SVG
            # filenames with equivalent content for an unchanged board, so
            # this is idempotent in the sense that matters (no accumulating
            # side effects) even though a literal new file write occurs.
            "idempotentHint": True,
            "openWorldHint": True,  # shells out to the external kicad-cli process
        },
    )
    mcp.add_tool(
        render_schematic_diagnostic,
        name="render_schematic_diagnostic",
        description=(
            "Render a schematic to SVG image(s) as a non-authoritative, human-style "
            "visual sanity check (wiring that is electrically valid but hard to read). Always "
            "returns authoritative: false: an image is never evidence. The SVG is A4-sized "
            "(about 1123 x 794 px); pass png_dpi (50-600, e.g. 200) to also get one PNG per sheet "
            "at that resolution in png_images, and the PDF they came from in pdf. png_sheets names each PNG's sheet "
            "(png, sheet, file, page; the root is sheet / and always first, its sheets follow by page "
            "number) from the page numbers in the root file; when they "
            "do not decide it (nested sheets, missing or repeated numbers) png_sheets_unknown says why. Images of an "
            "older run left in output_dir are not listed but named in stale_files. sch_run_erc lists ERC "
            "violations; it is not a verdict either. Only verify_board gives a verdict on the "
            "board. " + PRL_SENTENCE
        ),
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
    )
    mcp.add_tool(
        render_region,
        name="render_region",
        description=(
            "Render one rectangular area of a schematic sheet to a PNG at a stated resolution, "
            "as a non-authoritative, human-style visual check (a dense corner of a sheet at "
            "300 dpi instead of the whole page). Always returns authoritative: false: an image is "
            "never evidence. The area is given in the sheet's own millimetres (the numbers of the "
            ".kicad_sch file: x to the right, y downwards from the top-left corner of the page; "
            "inside the page, else it is refused), dpi is 50-600 (default 300) and the PNG is "
            "written to output_dir with its size in the result; a region of more than about 30 "
            "million pixels is refused. The sheet is rendered on a scratch copy, so the project "
            "folder is not touched, and as the root of its own tree: it renders what the file "
            "draws, not the hierarchy around it. sch_run_erc lists ERC violations; it is not a "
            "verdict either. Only verify_board gives a verdict on the board."
        ),
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
    )
    def render_board_region(pcb_path: str, regions: list[list[float]], output_dir: str, dpi: int = 300) -> dict:
        """Render rectangular regions of a board as 2D copper PNGs (front and back copper, pads, vias).

        regions: a list of [x1, y1, x2, y2] in the board's own millimetres (the numbers of the
        .kicad_pcb file), each inside the board's Edge.Cuts box. dpi: 50-600, default 300.

        NOT a correctness check -- see pcb_run_drc and verify_board for that.
        """
        from boardproof import board_region

        return board_region.render_board_region(pcb_path, regions, output_dir, dpi)

    mcp.add_tool(
        render_board_region,
        name="render_board_region",
        description=(
            "Render one or more rectangular regions of a PCB as 2D copper PNGs at a stated "
            "resolution, as a non-authoritative, human-style look at a routing stage: front copper "
            "(F.Cu) red on top of back copper (B.Cu) blue in KiCad's default theme, with pads and "
            "vias; drill holes are white. Always returns authoritative: false: an image is never "
            "evidence. Each region is [x1, y1, x2, y2] in the board's own millimetres (the numbers of "
            "the .kicad_pcb file: x to the right, y downwards), x2 > x1, y2 > y1, inside the box of "
            "the board's Edge.Cuts outline read from the file, else the call is refused; dpi is "
            "50-600 (default 300) and a region of more than about 30 million pixels is refused. All "
            "regions of a call come from one kicad-cli export of a scratch copy of the board, so the "
            "project folder is not touched; the PNGs go to output_dir with their sizes in the result. "
            "pcb_run_drc lists problems; it is not a verdict either. Only verify_board gives a "
            "verdict on the board."
        ),
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
    )

    def render_board_routing(
        pcb_path: str, output_dir: str, regions: list[list[float]] | None = None, layers: list[str] | None = None,
        one_picture_per_layer: bool = False, net_names: bool = True, dpi: int | Literal["auto"] | None = None, detail: bool = False,
        tile_mm: float | list[float] | None = None, tile_overlap_mm: float | None = None, plan: bool = False,
    ) -> dict:
        """Look at the tracks while routing by hand: the board without its pours as PNGs, half transparent tracks, a dot at each track end, net names.

        regions: a list of [x1, y1, x2, y2] in the board's own millimetres, each touching the board; none: the whole board.
        layers: copper layer names; none: all. one_picture_per_layer: a PNG per layer instead of all in one. dpi: 50-2400 or "auto". detail: the lists in full.
        tile_mm: a number or [width, height]: draw the whole board in tiles; tile_overlap_mm: at least this much overlap.
        plan: pad names, a board-local millimetre grid and the open connections, to plan tracks on.

        NOT a correctness check -- see pcb_run_drc and verify_board for that.
        """
        from boardproof import board_routing_view

        return board_routing_view.render_board_routing(pcb_path, output_dir, regions, layers, one_picture_per_layer, net_names, dpi, detail, tile_mm, tile_overlap_mm, plan)

    mcp.add_tool(
        render_board_routing,
        name="render_board_routing",
        description=(
            "The tool to look at the tracks while routing by hand: renders the routing of a PCB WITHOUT its pours as PNGs; open the "
            "picture of one area before you lay the next. It shows what the pours hide in render_board_region: doubled "
            "tracks, small steps, leftover pieces. Tracks and arcs are half transparent in KiCad's default colour of their layer (two on "
            "top of each other look darker), with a dot at every track end, the pads, the vias with their holes (plated "
            "through pads and through vias grey; a blind, buried or micro via, or an unplated pad on several layers, in the colours "
            "of its two end layers) and one name per net and layer where there is room. A gap in the picture does not show a "
            "missing connection, because a pour may close it; the strip under each picture says that the pours are not shown. For the whole board or for "
            "regions [x1, y1, x2, y2] in the board's own millimetres (the numbers of the .kicad_pcb file: x to the right, y "
            "downwards); all copper layers or those in layers; all in one picture, or one_picture_per_layer. The region "
            "starts at the top left pixel, region_px gives its size. dpi is 50-2400 (default 300) or \"auto\", which "
            "follows the size of each region (longer side about 2000 pixels, 300 to 2400 dpi): take it for a small region, where 300 leaves no room for net names. "
            "A picture of more than about 30 million pixels is refused. "
            "tile_mm (a number or [width, height], from 1) draws the whole board in tiles of one size instead of regions, each overlapping the next by at least "
            "tile_overlap_mm (default 2), at dpi \"auto\" unless given. They cover covers_mm: board_box_mm (outline, tracks, vias and pads that could be read) and 1 mm round it. "
            "tiles gives count, rows, columns and tile_mm; images has one short entry per picture (all its fields with detail=true) with its tile (r1c1 is the top left) and region_mm: open every one. A tile "
            "that could not be drawn or written is in tiles.not_drawn and the result is incomplete. More than 200 pictures are refused. "
            "plan=true draws a picture to plan add_traces on, at dpi \"auto\" unless given: a label like \"U4.12 NET\" on each "
            "pad (pads_without_label names those with no room, or whose net did not fit: take a smaller region), grid lines "
            "on whole millimetres with their values at the top and left edge in the BOARD-LOCAL frame that add_traces takes "
            "(regions stay in file coordinates: add plan.origin_mm to a board-local point; region_local_mm gives each picture "
            "back in board-local ones), and a thin green line per open connection as one kicad-cli DRC with refilled zones on "
            "a scratch copy reports it, between the places KiCad gives for the two items, which for a long track or a zone "
            "need not be the nearest points. If the open connections cannot all be told, the result is incomplete. "
            "Not drawn but counted: zones, and graphics and texts on copper. Not shown: backdrills. An item that cannot be read "
            "is listed in not_read, and the result is then incomplete, with the pictures; pads_drawn_as_box have a form that is only "
            "known by its box; a ring KiCad may leave off (remove_unused_layers) is only outlined; names_without_room lists the "
            "net names left out for lack of room; a pad or via on an unconnected-(...) net gets no name and is not listed. These lists "
            "stop at 20 items unless detail=true; not_read always holds every item. The board is only read. Always returns authoritative: false: an image is never evidence. pcb_run_drc lists problems; it is not a "
            "verdict either. Only verify_board gives a verdict on the board."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    return ["render_board_diagnostic", "render_schematic_diagnostic", "render_region", "render_board_region", "render_board_routing"]
