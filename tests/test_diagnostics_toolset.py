"""Tests for the visual diagnostics toolset (archived backlog Phase 3.5).

Renders the real simple_led fixtures via the real kicad-cli install on this
machine (same pattern as tests/test_kicad_cli.py) -- no mocking, since the
whole point is confirming kicad-cli actually produces usable images.
"""

from __future__ import annotations

from pathlib import Path

from mcp.server.mcpserver import MCPServer

from boardproof.toolsets import diagnostics as diagnostics_toolset

FIXTURES = Path(__file__).parent / "fixtures"


def _build_and_get_fns(mcp: MCPServer, module) -> dict:
    module.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def test_build_registers_expected_tools():
    mcp = MCPServer("test")
    names = diagnostics_toolset.build(mcp)
    assert set(names) == {"render_board_diagnostic", "render_schematic_diagnostic", "render_region", "render_board_region", "render_board_routing"}


def test_render_board_diagnostic_produces_svgs_and_is_non_authoritative(tmp_path):
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp, diagnostics_toolset)
    result = tools["render_board_diagnostic"](str(FIXTURES / "simple_led.kicad_pcb"), str(tmp_path))
    assert result["status"] == "ok"
    assert result["authoritative"] is False
    assert "pcb_run_drc" in result["note"]
    assert result["images"]
    for img in result["images"]:
        assert Path(img).is_file()
        assert Path(img).suffix == ".svg"


def test_render_schematic_diagnostic_produces_svgs_and_is_non_authoritative(tmp_path):
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp, diagnostics_toolset)
    result = tools["render_schematic_diagnostic"](str(FIXTURES / "simple_led.kicad_sch"), str(tmp_path))
    assert result["status"] == "ok"
    assert result["authoritative"] is False
    assert "sch_run_erc" in result["note"]
    assert result["images"]
    for img in result["images"]:
        assert Path(img).is_file()


def test_render_board_diagnostic_missing_file_is_incomplete_not_an_exception(tmp_path):
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp, diagnostics_toolset)
    result = tools["render_board_diagnostic"](str(tmp_path / "does_not_exist.kicad_pcb"), str(tmp_path))
    assert result["status"] == "incomplete"
    assert result["authoritative"] is False


def test_render_schematic_diagnostic_missing_file_is_incomplete_not_an_exception(tmp_path):
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp, diagnostics_toolset)
    result = tools["render_schematic_diagnostic"](str(tmp_path / "does_not_exist.kicad_sch"), str(tmp_path))
    assert result["status"] == "incomplete"
    assert result["authoritative"] is False


def test_render_schematic_diagnostic_png_dpi_gives_png_of_requested_size(tmp_path):
    from PIL import Image

    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp, diagnostics_toolset)
    result = tools["render_schematic_diagnostic"](
        str(FIXTURES / "simple_led.kicad_sch"), str(tmp_path), png_dpi=200
    )
    assert result["status"] == "ok"
    assert result["authoritative"] is False
    assert result["png_images"]
    for img in result["png_images"]:
        assert Path(img).suffix == ".png"
        w, h = Image.open(img).size
        # A4 landscape is 11.69 x 8.27 in; 200 dpi gives about 2339 x 1654 px.
        assert abs(w - 2339) <= 4 and abs(h - 1654) <= 4
    assert result["images"]  # the SVG stays


def test_render_schematic_diagnostic_default_has_no_png(tmp_path):
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp, diagnostics_toolset)
    result = tools["render_schematic_diagnostic"](str(FIXTURES / "simple_led.kicad_sch"), str(tmp_path))
    assert "png_images" not in result


def test_render_schematic_diagnostic_png_dpi_out_of_range_is_incomplete(tmp_path):
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp, diagnostics_toolset)
    for bad in (0, 10, 5000):
        result = tools["render_schematic_diagnostic"](
            str(FIXTURES / "simple_led.kicad_sch"), str(tmp_path), png_dpi=bad
        )
        assert result["status"] == "incomplete"
        assert "png_dpi" in result["reason"]


def test_render_schematic_diagnostic_description_mentions_png_dpi():
    mcp = MCPServer("test")
    diagnostics_toolset.build(mcp)
    desc = {t.name: t.description for t in mcp._tool_manager.list_tools()}["render_schematic_diagnostic"]  # type: ignore[attr-defined]
    assert "png_dpi" in desc
    assert "PNG" in desc
    assert "png_dpi (50-600, e.g. 200)" in desc  # the range and the example (issue 185)


def _schematic_fn():
    mcp = MCPServer("test")
    return _build_and_get_fns(mcp, diagnostics_toolset)["render_schematic_diagnostic"]


def test_two_concurrent_png_dpi_renders_both_return(tmp_path):
    """Build ticket 104: two parallel png_dpi calls ended the whole process in PDFium."""
    import threading

    fn = _schematic_fn()
    results: dict[int, dict] = {}

    def run(n: int) -> None:
        results[n] = fn(str(FIXTURES / "simple_led.kicad_sch"), str(tmp_path / f"o{n}"), png_dpi=200)

    threads = [threading.Thread(target=run, args=(n,)) for n in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=300)
    assert set(results) == {0, 1}
    for r in results.values():
        assert r["status"] == "ok" and r["png_images"]
        assert all(Path(p).is_file() for p in r["png_images"])


def _fake_worker(tmp_path, body: str):
    w = tmp_path / "fake_worker.py"
    w.write_text(body, encoding="utf-8")
    return w


def test_crashing_png_renderer_gives_png_render_failed_and_keeps_svg(tmp_path, monkeypatch):
    from boardproof import png_render

    monkeypatch.setattr(
        png_render, "_WORKER", _fake_worker(tmp_path, "import os\nos._exit(139)\n")
    )
    out = tmp_path / "out"
    result = _schematic_fn()(str(FIXTURES / "simple_led.kicad_sch"), str(out), png_dpi=100)
    assert result["status"] == "incomplete"
    assert result["refusal"] == "png_render_failed"
    assert "139" in result["reason"]
    assert result["images"] and all(p.endswith(".svg") for p in result["images"])
    assert result["authoritative"] is False
    assert not list(out.glob("*.png"))


def test_hung_png_renderer_is_killed_at_timeout(tmp_path, monkeypatch):
    from boardproof import png_render

    monkeypatch.setattr(png_render, "_WORKER", _fake_worker(tmp_path, "import time\ntime.sleep(60)\n"))
    monkeypatch.setattr(png_render, "PNG_TIMEOUT_SECONDS", 1)
    result = _schematic_fn()(str(FIXTURES / "simple_led.kicad_sch"), str(tmp_path / "out"), png_dpi=100)
    assert result["refusal"] == "png_render_failed"
    assert "timed out" in result["reason"]
    assert result["images"]


def test_png_renderer_runs_isolated_and_cleans_its_temp_dir(tmp_path, monkeypatch):
    import subprocess
    import tempfile

    from boardproof import png_render

    seen = {}
    real_run = subprocess.run

    def spy(cmd, **kw):
        seen["cmd"] = cmd
        return real_run(cmd, **kw)

    monkeypatch.setattr(png_render.subprocess, "run", spy)
    monkeypatch.setattr(png_render, "_WORKER", _fake_worker(tmp_path, "import os\nos._exit(3)\n"))
    # A private temp directory: other tests (and other xdist workers) create png_render_* directories in the shared one.
    scoped = tmp_path / "scoped_tmp"
    scoped.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scoped))
    before = set(scoped.glob("png_render_*"))
    _schematic_fn()(str(FIXTURES / "simple_led.kicad_sch"), str(tmp_path / "out"), png_dpi=100)
    assert seen["cmd"][1] == "-I"
    assert set(scoped.glob("png_render_*")) == before


def _direct(tmp_path, out_name="out"):
    from boardproof import png_render

    return png_render.render_pdf_pages(tmp_path / "x.pdf", tmp_path / out_name, "s", 100)


def test_png_renderer_waits_for_the_pdfium_lock_before_spawning(tmp_path, monkeypatch):
    import threading
    import time

    from boardproof import png_render

    spawned = threading.Event()
    real_run = png_render.subprocess.run

    def spy(cmd, **kw):
        spawned.set()
        return real_run(cmd, **kw)

    monkeypatch.setattr(png_render.subprocess, "run", spy)
    monkeypatch.setattr(png_render, "_WORKER", _fake_worker(tmp_path, "import os\nos._exit(3)\n"))
    errors = []

    def go():
        try:
            _direct(tmp_path)
        except png_render.PngRenderError as exc:
            errors.append(exc)

    with png_render.PDFIUM_LOCK:
        t = threading.Thread(target=go)
        t.start()
        time.sleep(1.0)
        assert not spawned.is_set()
    t.join(timeout=60)
    assert spawned.is_set() and len(errors) == 1


def test_png_renderer_unusable_output_is_png_render_failed(tmp_path, monkeypatch):
    import pytest

    from boardproof import png_render

    for i, (body, message) in enumerate(
        [
            ("print('[]')\n", "wrote no PNG files"),  # empty page list
            ("print('garbage')\n", "no usable page list"),  # not JSON
            ("print('[\"never-written.png\"]')\n", "wrote no PNG files"),  # names a file it never wrote
            (  # a.png written, b.png named but missing: nothing may be moved
                "import os,sys\nopen(os.path.join(sys.argv[2],'a.png'),'wb').write(b'x')\n"
                "print('[\"a.png\",\"b.png\"]')\n",
                "wrote no PNG files",
            ),
        ]
    ):
        monkeypatch.setattr(png_render, "_WORKER", _fake_worker(tmp_path, body))
        with pytest.raises(png_render.PngRenderError, match=message):
            _direct(tmp_path, f"out{i}")


_TWO_PNG_WORKER = (
    "import sys, json, os\n"
    "d = sys.argv[2]\n"
    "for n in ('a.png', 'b.png'):\n"
    "    open(os.path.join(d, n), 'wb').write(b'x')\n"
    "print(json.dumps(['a.png', 'b.png']))\n"
)


def test_unwritable_output_dir_is_png_render_failed_not_a_raw_error(tmp_path, monkeypatch):
    import pytest

    from boardproof import png_render

    monkeypatch.setattr(png_render, "_WORKER", _fake_worker(tmp_path, _TWO_PNG_WORKER))
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(png_render.PngRenderError):
        png_render.render_pdf_pages(tmp_path / "x.pdf", blocker / "sub", "s", 100)


def test_failed_move_leaves_no_half_moved_png_set(tmp_path, monkeypatch):
    import shutil

    import pytest

    from boardproof import png_render

    monkeypatch.setattr(png_render, "_WORKER", _fake_worker(tmp_path, _TWO_PNG_WORKER))
    real_move = shutil.move
    calls = []

    def flaky(src, dst):
        calls.append(src)
        if len(calls) == 2:
            raise PermissionError("denied")
        return real_move(src, dst)

    monkeypatch.setattr(png_render.shutil, "move", flaky)
    out = tmp_path / "out"
    with pytest.raises(png_render.PngRenderError, match="denied"):
        png_render.render_pdf_pages(tmp_path / "x.pdf", out, "s", 100)
    assert not list(out.glob("*.png"))


def test_failed_cleanup_unlink_still_surfaces_png_render_error(tmp_path, monkeypatch):
    import shutil

    import pytest

    from boardproof import png_render

    monkeypatch.setattr(png_render, "_WORKER", _fake_worker(tmp_path, _TWO_PNG_WORKER))
    real_move = shutil.move
    calls = []

    def flaky(src, dst):
        calls.append(src)
        if len(calls) == 2:
            raise PermissionError("denied")
        return real_move(src, dst)

    monkeypatch.setattr(png_render.shutil, "move", flaky)
    real_unlink = Path.unlink

    def bad_unlink(self, *a, **k):
        if self.suffix == ".png" and self.parent.name == "out":
            raise PermissionError("locked")
        return real_unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", bad_unlink)
    with pytest.raises(png_render.PngRenderError, match="denied"):
        png_render.render_pdf_pages(tmp_path / "x.pdf", tmp_path / "out", "s", 100)


def test_render_diagnostics_unwritable_output_dir_is_incomplete_not_an_exception(tmp_path):
    blocker = tmp_path / "f"
    blocker.write_text("a regular file, not a directory")
    out = str(blocker / "sub")
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp, diagnostics_toolset)
    for name, src in (("render_board_diagnostic", "simple_led.kicad_pcb"), ("render_schematic_diagnostic", "simple_led.kicad_sch")):
        result = tools[name](str(FIXTURES / src), out)
        assert result["status"] == "incomplete", name
        assert result["authoritative"] is False
        assert result["reason"].startswith("output_dir_unwritable:"), result["reason"]


def test_render_schematic_png_pdf_dir_unwritable_is_incomplete_not_an_exception(tmp_path, monkeypatch):
    def failing_pdf(sch, pdf_path, *a, **k):
        raise FileExistsError(17, "Cannot create a file when that file already exists", str(pdf_path.parent))

    monkeypatch.setattr(diagnostics_toolset, "export_sch_pdf", failing_pdf)
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp, diagnostics_toolset)
    result = tools["render_schematic_diagnostic"](str(FIXTURES / "simple_led.kicad_sch"), str(tmp_path), png_dpi=100)
    assert result["status"] == "incomplete"
    assert result["authoritative"] is False
    assert result["refusal"] == "png_export_failed"
    assert result["reason"].startswith("png_export_failed:"), result["reason"]
    assert result["images"] and all(Path(i).is_file() for i in result["images"])


def test_render_kicad_cli_start_oserror_is_neutral_os_error(tmp_path, monkeypatch):
    def failing_svg(*a, **k):
        raise FileNotFoundError(2, "The system cannot find the file specified", "kicad-cli")

    monkeypatch.setattr(diagnostics_toolset, "export_svg", failing_svg)
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp, diagnostics_toolset)
    result = tools["render_board_diagnostic"](str(FIXTURES / "simple_led.kicad_pcb"), str(tmp_path / "out"))
    assert result["status"] == "incomplete"
    assert result["authoritative"] is False
    assert result["reason"].startswith("os_error:"), result["reason"]


def test_garbage_pdf_is_png_render_failed_not_an_exception(tmp_path, monkeypatch):
    """Issue 185 (former 85, item 1): a corrupt PDF gives an incomplete result, never a raised error."""

    def garbage_pdf(sch, out):
        Path(out).write_bytes(b"not a pdf at all")
        return Path(out)

    monkeypatch.setattr(diagnostics_toolset, "export_sch_pdf", garbage_pdf)
    result = _schematic_fn()(str(FIXTURES / "simple_led.kicad_sch"), str(tmp_path), png_dpi=100)
    assert result["status"] == "incomplete"
    assert result["refusal"] == "png_render_failed"
    assert result["authoritative"] is False


def test_stale_svg_and_png_are_reported_not_listed_and_the_pdf_is_named(tmp_path):
    """Issue 185 (former 85, item 2): files of an older run are never listed as this run's images."""
    (tmp_path / "old.svg").write_text("<svg/>")
    stale_png = tmp_path / "simple_led-page9.png"
    stale_png.write_bytes(b"x")
    result = _schematic_fn()(str(FIXTURES / "simple_led.kicad_sch"), str(tmp_path), png_dpi=60)
    assert result["status"] == "ok"
    assert str(tmp_path / "old.svg") not in result["images"]
    assert str(stale_png) not in result["png_images"]
    assert sorted(result["stale_files"]) == sorted([str(tmp_path / "old.svg"), str(stale_png)])
    assert result["pdf"] == str(tmp_path / "simple_led.pdf")


def test_hierarchical_tree_gives_one_png_per_sheet(tmp_path):
    """Issue 185 (former 85, item 3): a three-sheet tree gives as many PNGs as SVGs."""
    from boardproof import sheet_authoring
    from boardproof.toolsets import project as project_toolset

    root = Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])
    assert sheet_authoring.create_sheets(str(root), [{"file": "a.kicad_sch"}, {"file": "b.kicad_sch"}])["status"] == "ok"
    pin = [{"name": "A", "direction": "input"}]
    for name, y in (("a.kicad_sch", 50.8), ("b.kicad_sch", 101.6)):
        assert sheet_authoring.add_sheet_symbols(
            str(root), [{"file": name, "name": name[0].upper(), "x": 101.6, "y": y, "pins": pin}])["status"] == "ok"
    result = _schematic_fn()(str(root), str(tmp_path / "out"), png_dpi=50)
    assert result["status"] == "ok"
    assert len(result["images"]) == 3
    assert len(result["png_images"]) == len(result["images"])
    # Issue 453 item 1: each PNG page is named by the page number of its sheet instance in the root.
    assert [(s["png"], s["sheet"], s["file"], s["page"]) for s in result["png_sheets"]] == [
        (result["png_images"][0], "/", root.name, "1"),
        (result["png_images"][1], "A", "a.kicad_sch", "2"),
        (result["png_images"][2], "B", "b.kicad_sch", "3"),
    ]


def test_a_rerun_into_the_same_dir_lists_the_rewritten_svgs_not_stale(tmp_path):
    """Issue 185 review: a file this run rewrote is listed even though it existed before."""
    import os

    fn = _schematic_fn()
    first = fn(str(FIXTURES / "simple_led.kicad_sch"), str(tmp_path))
    for p in first["images"]:
        os.utime(p, ns=(1_000_000_000, 1_000_000_000))  # an older run's timestamp
    second = fn(str(FIXTURES / "simple_led.kicad_sch"), str(tmp_path))
    assert second["status"] == "ok"
    assert second["images"] == first["images"]
    assert "stale_files" not in second


def test_descriptions_name_stale_files_and_pdf():
    mcp = MCPServer("test")
    diagnostics_toolset.build(mcp)
    desc = {t.name: t.description for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]
    assert "stale_files" in desc["render_schematic_diagnostic"]
    assert "the PDF they came from in pdf" in desc["render_schematic_diagnostic"]
    assert "png_sheets" in desc["render_schematic_diagnostic"]
    assert "the root is sheet / and always first, its sheets follow by page number" in desc["render_schematic_diagnostic"]
    assert "stale_files" in desc["render_board_diagnostic"]


def test_png_sheets_single_sheet_and_count_mismatch_is_unknown(tmp_path, monkeypatch):
    """Issue 453 item 1: a page count that does not match the PNGs names nothing (fail closed)."""
    fn = _schematic_fn()
    one = fn(str(FIXTURES / "simple_led.kicad_sch"), str(tmp_path / "a"), png_dpi=50)
    assert one["status"] == "ok"
    assert [(s["sheet"], s["page"]) for s in one["png_sheets"]] == [("/", "1")]
    two = [{"sheet": "/", "file": "x", "page": "1"}, {"sheet": "S", "file": "s", "page": "2"}]
    monkeypatch.setattr(diagnostics_toolset, "_sheet_pages", lambda p: two)
    res = fn(str(FIXTURES / "simple_led.kicad_sch"), str(tmp_path / "b"), png_dpi=50)
    assert res["status"] == "ok"
    assert "png_sheets" not in res
    assert res["png_sheets_unknown"] == "2 sheets in the root, 1 PNG pages"


def _pages_root(tmp_path, root_page, child_pages):
    """A root with sheets in file order a, b, c whose pages are rewritten through the write layer."""
    from boardproof import sheet_authoring, write_layer
    from boardproof.toolsets import project as project_toolset

    root = Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])
    names = [f"{c}.kicad_sch" for c in "abc"[: len(child_pages)]]
    assert sheet_authoring.create_sheets(str(root), [{"file": n} for n in names])["status"] == "ok"
    pin = [{"name": "A", "direction": "input"}]
    for i, n in enumerate(names):
        assert sheet_authoring.add_sheet_symbols(
            str(root), [{"file": n, "name": n[0].upper(), "x": 101.6, "y": 50.8 * (i + 1), "pins": pin}])["status"] == "ok"
    tree = write_layer.load(root)
    for si in tree.find_children("sheet_instances"):
        for p in si.find_children("path"):
            p.find_children("page")[0].children[0].value = root_page
    for sheet, page in zip(tree.find_children("sheet"), child_pages, strict=True):
        for inst in sheet.find_children("instances"):
            for proj in inst.find_children("project"):
                for p in proj.find_children("path"):
                    p.find_children("page")[0].children[0].value = page
    write_layer.save(tree, root)
    return root


def test_sheet_pages_root_first_then_children_by_page_number(tmp_path):
    """Issue 453 review: KiCad plots the root first (SortByHierarchicalPageNumbers), whatever its number."""
    root = _pages_root(tmp_path, "3", ["2", "1"])
    pages = diagnostics_toolset._sheet_pages(root)
    assert [(e["sheet"], e["page"]) for e in pages] == [("/", "3"), ("B", "1"), ("A", "2")]


def test_sheet_pages_unicode_digit_and_leading_zero_duplicate_are_unknown(tmp_path):
    assert isinstance(diagnostics_toolset._sheet_pages(_pages_root(tmp_path / "u", "1", ["\u00b2"])), str)
    assert isinstance(diagnostics_toolset._sheet_pages(_pages_root(tmp_path / "z", "1", ["01"])), str)
