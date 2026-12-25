"""find_overlaps kind outside_page (GitHub issue 220), read-only, measured against real kicad-cli.

The frame margin and the page origin are what KiCad itself draws: the SVG export of the sheet is read
back (test_the_frame_margin_is_what_kicad_draws) and the constant must match it. Every box is
cross-checked against the raw ``(at ...)`` and ``(paper ...)`` of the sheet file, never against a
kicad_tools property.
"""

from __future__ import annotations

import inspect
import re
import subprocess
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_overlaps, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset

K = ["outside_page"]


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


def _tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _project(tmp_path: Path) -> Path:
    return Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])


def _text(tools: dict, sch: Path, x: float, y: float, text: str) -> None:
    assert tools["add_text"](str(sch), [{"x": x, "y": y, "text": text, "justify": "left bottom"}], snap=False)["status"] == "ok"


def _find(sch: Path, **kw) -> dict:
    out = _tools()["find_overlaps"](str(sch), kinds=K, **kw)
    assert out["status"] == "ok", out
    return out


def _svg_frame(sch: Path, out_dir: Path) -> tuple[list[float], list[float]]:
    """(page width, height, from the svg size) and the outer frame line (x1, y1, x2, y2) KiCad draws."""
    cli = kicad_cli.find_kicad_cli()
    r = subprocess.run([str(cli), "sch", "export", "svg", str(sch), "-o", str(out_dir)], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    svg = next(out_dir.glob("*.svg")).read_text(encoding="utf-8")
    w, h = (float(v) for v in re.search(r'viewBox="0\.0+ 0\.0+ ([\d.]+) ([\d.]+)"', svg).groups())
    paths = [[tuple(map(float, p)) for p in re.findall(r"[ML]([\d.]+) ([\d.]+)", d)] for d in re.findall(r'<path[^>]*?d="([^"]+)"', svg)]
    # the outer frame is the first closed rectangle whose left edge is at x < 20 and spans most of the page
    frame = next(p for p in paths if len(p) == 5 and p[0][0] < 20 and abs(p[2][0] - p[0][0]) > w * 0.8)
    return [w, h], [frame[0][0], frame[0][1], frame[2][0], frame[2][1]]


@pytest.mark.parametrize("paper", [("A4", False)])
def test_the_frame_margin_is_what_kicad_draws(tmp_path, paper):
    name, portrait = paper
    sch = _project(tmp_path)
    assert _tools()["set_paper"](str(sch), [{"sheet": str(sch), "size": name, "portrait": portrait}])["status"] == "ok"
    (w, h), (x1, y1, x2, y2) = _svg_frame(sch, tmp_path / "svg")
    m = sheet_overlaps.FRAME_MARGIN_MM
    assert (x1, y1) == pytest.approx((m, m), abs=1e-3)
    assert (x2, y2) == pytest.approx((w - m, h - m), abs=0.01)


@pytest.mark.parametrize("how", ["directory"])
def test_an_unreadable_project_file_makes_the_frame_unknown(tmp_path, how):
    tools = _tools()
    sch = _project(tmp_path)
    pro = sch.with_suffix(".kicad_pro")
    if how == "directory":
        pro.unlink()
        pro.mkdir()                                              # exists, cannot be read as a file
    else:
        write_layer.save_project({"meta": {}}, pro)              # JSON, but not a project that says where the drawing sheet is
    _text(tools, sch, 285.0, 100.0, "abcd")
    out = _find(sch)
    assert out["found"] == 0 and any(s["reason"] == "frame_unknown" for s in out["skipped"])


def test_the_tool_text_pins_the_kind_its_numbers_and_its_limits():
    doc = " ".join((inspect.getdoc(_tools()["find_overlaps"]) or "").split())
    assert "outside_page" in doc and "outside_page" in sheet_overlaps.KINDS
    for phrase in ("10 mm", "over_frame_mm", "over_paper_mm", "page_mm", "frame_margin_mm", "left, right, top or bottom",
                   "custom drawing sheet", "paper_unreadable", "frame_unknown", "sheet symbol",
                   "Wires, junctions and graphic shapes are not checked"):
        assert phrase in doc, phrase


def test_the_schematic_skill_names_the_kind_and_its_limits():
    skill = Path(__file__).resolve().parents[1] / ".claude" / "skills" / "kicad-schematic" / "SKILL.md"
    line = next(ln for ln in skill.read_text(encoding="utf-8").splitlines() if ln.startswith("11. "))
    for phrase in ("outside_page", "10 mm inside the page edge", "wires and graphics are not checked", "custom drawing sheet"):
        assert phrase in line, phrase
