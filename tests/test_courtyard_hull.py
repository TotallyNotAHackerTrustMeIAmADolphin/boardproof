"""Courtyard must enclose every pad (issue 228): the raw check, the adoption fix, validate_klc, the
list of already adopted parts, and pack/align/distribute by the hull of courtyard and pads.

The measured case of a peer board: a 1206 capacitor footprint with a courtyard of 3.2 x 1.6 mm and
pads that reach 4.67 x 1.73 mm. Footprints are built through ``kicad_tools``' object model and saved
through the write layer.
"""

from __future__ import annotations

import pytest
from pathlib import Path

from kicad_tools.sexp import SExp
from mcp.server.mcpserver import MCPServer

from boardproof import footprint_courtyard as fc
from boardproof import write_layer
from boardproof.toolsets import library as library_toolset

def _s(value: str) -> SExp:
    return write_layer.string(value)


def _n(value: float) -> SExp:
    return write_layer.number(value)


def _pad(number: str, x: float, w: float = 1.5, h: float = 1.73, angle: float | None = None) -> SExp:
    at = [_n(x), _n(0)] + ([_n(angle)] if angle is not None else [])
    return SExp.list(
        "pad", _s(number), write_layer.symbol("smd"), write_layer.symbol("rect"),
        SExp.list("at", *at), SExp.list("size", _n(w), _n(h)),
        SExp.list("layers", _s("F.Cu"), _s("F.Mask"), _s("F.Paste")),
    )  # fmt: skip


def _crtyd(x0: float, y0: float, x1: float, y1: float) -> SExp:
    return SExp.list(
        "fp_rect", SExp.list("start", _n(x0), _n(y0)), SExp.list("end", _n(x1), _n(y1)),
        SExp.list("stroke", SExp.list("width", _n(0.05)), SExp.list("type", write_layer.symbol("solid"))),
        SExp.list("fill", write_layer.symbol("none")), SExp.list("layer", _s("F.CrtYd")),
    )  # fmt: skip


def _text(kind: str, text: str, y: float, layer: str) -> SExp:
    return SExp.list(
        "property", _s(kind), _s(text), SExp.list("at", _n(0), _n(y), _n(0)), SExp.list("layer", _s(layer)),
        SExp.list("effects", SExp.list("font", SExp.list("size", _n(1), _n(1)))),
    )  # fmt: skip


def c1206(path: Path, name: str = "C_1206", *, courtyard: tuple[float, float, float, float] | None = (-1.6, -0.8, 1.6, 0.8)) -> Path:
    """The peer's footprint: pads 1.5 x 1.73 at x = -1.585 and 1.585 (a 4.67 mm reach), a courtyard 3.2 x 1.6."""
    items = [
        _s(name), SExp.list("version", _n(20241229)), SExp.list("generator", _s("pcbnew")),
        SExp.list("layer", _s("F.Cu")), _text("Reference", "REF**", -2, "F.SilkS"),
        _text("Value", name, 2, "F.Fab"), SExp.list("attr", write_layer.symbol("smd")),
        _pad("1", -1.585), _pad("2", 1.585),
    ]  # fmt: skip
    if courtyard is not None:
        items.append(_crtyd(*courtyard))
    path.parent.mkdir(parents=True, exist_ok=True)
    write_layer.save(SExp.list("footprint", *items), path)
    return path


def test_the_peers_1206_courtyard_does_not_enclose_its_pads(tmp_path: Path) -> None:
    root = write_layer.load(c1206(tmp_path / "C_1206.kicad_mod"))
    result = fc.check(root)
    assert result["encloses"] is False
    assert result["courtyard_box"] == [-1.6, -0.8, 1.6, 0.8]
    assert result["pads_box"] == pytest.approx([-2.335, -0.865, 2.335, 0.865])  # 4.67 x 1.73
    assert result["uncovered_pads"] == ["1", "2"]


# --------------------------------------------------------------------------- validate_klc


def _tools() -> dict:
    mcp = MCPServer("test")
    library_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- list of adopted parts


def test_list_with_no_library_says_so(tmp_path: Path) -> None:
    result = fc.list_adopted(tmp_path / "x.kicad_pcb")
    assert result["status"] == "incomplete" and "project_parts.pretty" in result["reason"]
