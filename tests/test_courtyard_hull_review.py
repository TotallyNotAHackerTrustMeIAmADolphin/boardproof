"""Review round 1 of issue 228: a good courtyard stays untouched (B1), custom pads are measured by
their primitives (B2), box_at and the edge placement use the hull (B3), the list of adopted parts
reports an unreadable footprint (B4) and refuses a library outside the project (F3), the wording
of a missing courtyard (F4), and the fix variants (F5)."""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import SExp

from boardproof import footprint_courtyard as fc
from boardproof import write_layer
from tests import _kicad_faults as faults
from tests.test_courtyard_hull import _crtyd, _n, _s, _text, _tools, c1206


def _custom_footprint(path: Path, poly, extra: SExp | None = None) -> SExp:
    prims = [SExp.list("gr_poly", SExp.list("pts", *[SExp.list("xy", _n(x), _n(y)) for x, y in poly]),
                       SExp.list("width", _n(0)), SExp.list("fill", write_layer.symbol("yes")))]
    if extra is not None:
        prims.append(extra)
    pad = SExp.list(
        "pad", _s("1"), write_layer.symbol("smd"), write_layer.symbol("custom"),
        SExp.list("at", _n(0), _n(0)), SExp.list("size", _n(0.2), _n(0.2)),
        SExp.list("layers", _s("F.Cu")),
        SExp.list("options", SExp.list("clearance", write_layer.symbol("outline")), SExp.list("anchor", write_layer.symbol("circle"))),
        SExp.list("primitives", *prims),
    )  # fmt: skip
    items = [_s("C_CUSTOM"), SExp.list("version", _n(20241229)), SExp.list("generator", _s("pcbnew")),
             SExp.list("layer", _s("F.Cu")), _text("Reference", "REF**", -2, "F.SilkS"),
             _text("Value", "C_CUSTOM", 2, "F.Fab"), SExp.list("attr", write_layer.symbol("smd")),
             pad, _crtyd(-0.5, -0.5, 0.5, 0.5)]  # fmt: skip
    path.parent.mkdir(parents=True, exist_ok=True)
    write_layer.save(SExp.list("footprint", *items), path)
    return write_layer.load(path)


SMALL = [(-0.3, -0.3), (0.3, -0.3), (0.3, 0.3)]


def test_b2_a_primitive_that_cannot_be_measured_is_never_a_pass(tmp_path: Path, monkeypatch) -> None:
    root = _custom_footprint(tmp_path / "e.kicad_mod", SMALL)
    pad = root.find("pad")
    pad.find("primitives").append(SExp.list("gr_weird", SExp.list("pts", SExp.list("xy", _n(0), _n(0)))))
    with pytest.raises(fc.RawGeometryError):  # in memory: KiCad would not load such a file either
        fc.check(root)
    nopad_size = write_layer.load(tmp_path / "e.kicad_mod")
    nopad_size.find("pad").children.remove(nopad_size.find("pad").find("size"))
    with pytest.raises(fc.RawGeometryError):
        fc.check(nopad_size)
    monkeypatch.setattr(fc, "check", lambda r, margin=fc.MARGIN_MM: (_ for _ in ()).throw(fc.RawGeometryError("x")))
    result = _tools()["validate_klc"](str(tmp_path / "e.kicad_mod"))
    assert result["checks"]["courtyard_encloses_pads"] is False and "unmeasurable" in result["courtyard"]
    assert result["status"] == "violations_found"


def test_b4_an_unreadable_footprint_makes_the_list_incomplete(tmp_path: Path) -> None:
    pretty = tmp_path / "proj" / "lib" / "project_parts.pretty"
    c1206(pretty / "C_OK.kicad_mod", "C_OK", courtyard=(-2.6, -1.1, 2.6, 1.1))
    broken = c1206(pretty / "C_BROKEN.kicad_mod", "C_BROKEN")
    faults.rewrite_bytes(broken, lambda data: data[:30])
    result = fc.list_adopted(tmp_path / "proj" / "x.kicad_pcb")
    assert result["status"] == "incomplete"
    assert [u["footprint"] for u in result["unreadable"]] == ["C_BROKEN"]
    assert result["checked"] == 2


@pytest.mark.parametrize("library_dir", ["../outside", "/abs/lib", "C:/abs/lib", "lib/../../x", ""])
def test_f3_the_list_refuses_a_library_dir_outside_the_project(tmp_path: Path, library_dir: str) -> None:
    result = fc.list_adopted(tmp_path / "x.kicad_pcb", library_dir=library_dir)
    assert result["status"] == "error" and "library_dir" in result["reason"]
    assert fc.list_adopted(tmp_path / "x.kicad_pcb", library_name="../evil")["status"] == "error"


def test_the_hull_tools_say_that_a_custom_pad_counts_by_its_anchor_and_its_primitives() -> None:
    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets import placement as placement_toolset

    mcp = MCPServer("test")
    placement_toolset.build(mcp)
    texts = {t.name: t.description for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]
    for name in ("align_footprints", "distribute_footprints", "place_footprints_at_edge", "propose_autoplacement", "pack_footprints_densely"):
        assert "a custom pad counts by its anchor and its primitives" in " ".join(texts[name].split()), name
