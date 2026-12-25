"""snap_footprints_to_grid: the anchor of the grid (issue 135).

Measured on simple_led (Edge.Cuts rect from page (136, 77.5); R1 at raw (148.5, 85.5)): the library
reports R1 as local (12.5, 8.0), the snap rounds the local value, so grid_mm 5 moved R1 to raw
(146.0, 87.5), which is not a multiple of 5 in page coordinates. That stays the default
(anchor "outline"). anchor "absolute" snaps the PAGE coordinate to the grid whose origin is the
board's user grid origin (raw (setup (grid_origin x y)), page (0, 0) when absent). Every
expectation here is a raw (at) read back with kicad_tools' S-expression parser.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import write_layer
from boardproof.toolsets import placement as placement_toolset

FIXTURE = Path(__file__).parent / "fixtures" / "simple_led.kicad_pcb"
REFS = ["J1", "R1", "D1"]


@pytest.fixture
def fns() -> dict:
    mcp = MCPServer("test")
    placement_toolset.build(mcp)
    return {t.name: t for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture
def board(tmp_path: Path) -> Path:
    dest = tmp_path / "simple_led.kicad_pcb"
    shutil.copy(FIXTURE, dest)
    return dest


def _raw_at(pcb: Path, ref: str) -> tuple[float, ...]:
    from kicad_tools.sexp import parse_file

    for fp in parse_file(pcb).find_all("footprint"):
        if any(t.values and t.values[0] == "reference" and t.values[1] == ref for t in fp.find_all("fp_text")):
            return tuple(float(v) for v in fp.find("at").values)
    raise AssertionError(f"{ref} not found")


def _edit(pcb: Path, mutate) -> None:
    from kicad_tools.schema import PCB

    board = PCB.load(pcb)
    mutate(board._sexp)
    write_layer.save_pcb(board, pcb)


def _set_grid_origin(pcb: Path, text: str, monkeypatch=None) -> None:
    """Add the token through the write layer. A malformed one is a file KiCad itself cannot load, so
    the layer's load check refuses it; for those cases (monkeypatch given) the check is stubbed out
    for this one save only, as test_line_breaks does."""
    from kicad_tools.sexp import parse_string

    if monkeypatch is not None:
        with monkeypatch.context() as m:
            m.setattr(write_layer, "parse_check", lambda *a, **k: [])
            _edit(pcb, lambda root: root.find("setup").append(parse_string(text)))
        return
    _edit(pcb, lambda root: root.find("setup").append(parse_string(text)))


def _snap(fns: dict, board: Path, refs=None, grid=5.0, **kw) -> dict:
    return fns["snap_footprints_to_grid"].fn(pcb_path=str(board), refs=refs or REFS, grid_mm=grid, **kw)


# -- refusals write nothing -------------------------------------------------------------


@pytest.mark.parametrize("bad", [""])
def test_a_bad_anchor_is_refused_and_nothing_is_written(fns: dict, board: Path, bad) -> None:
    before = board.read_bytes()
    result = _snap(fns, board, anchor=bad)
    assert result["status"] == "error"
    assert "anchor" in result["reason"] and '"outline"' in result["reason"] and '"absolute"' in result["reason"]
    assert board.read_bytes() == before


@pytest.mark.parametrize(
    "text",
    ["(grid_origin a b)", "(grid_origin 1 2 3)", "(grid_origin nan 1)"],
)
def test_absolute_refuses_a_malformed_grid_origin_and_writes_nothing(
    fns: dict, board: Path, text: str, monkeypatch
) -> None:
    _set_grid_origin(board, text, monkeypatch)
    before = board.read_bytes()
    result = _snap(fns, board, anchor="absolute")
    assert result["status"] == "error"
    assert "grid_origin" in result["reason"]
    assert board.read_bytes() == before


def test_outline_never_reads_the_grid_origin(fns: dict, board: Path, monkeypatch) -> None:
    # a malformed grid_origin is a file KiCad cannot load, so the outline snap could not save it
    # anyway; what is pinned is that the default path does not consult the token at all.
    def boom(_path):
        raise AssertionError("the outline anchor must not read grid_origin")

    monkeypatch.setattr(placement_toolset, "_read_grid_origin", boom)
    assert _snap(fns, board)["status"] == "ok"
    assert _raw_at(board, "R1") == (146.0, 87.5, 0.0)


def test_absolute_still_refuses_an_unknown_reference_and_writes_nothing(fns: dict, board: Path) -> None:
    before = board.read_bytes()
    result = _snap(fns, board, refs=["R1", "NOPE"], anchor="absolute")
    assert result["status"] == "error" and "NOPE" in result["reason"]
    assert board.read_bytes() == before


def test_absolute_still_refuses_a_nonpositive_grid(fns: dict, board: Path) -> None:
    before = board.read_bytes()
    assert _snap(fns, board, grid=0.0, anchor="absolute")["status"] == "error"
    assert board.read_bytes() == before


def test_the_description_names_both_anchors_and_the_default(fns: dict) -> None:
    text = " ".join(fns["snap_footprints_to_grid"].description.split())
    assert "anchored at the outline corner" in text
    assert 'anchor="absolute"' in text and "grid_origin" in text
    assert "the grid origin KiCad stores in the board" in text
    assert "the editor's grid instead" not in text
    assert 'default "outline"' in text


def test_the_schema_has_an_optional_anchor_with_default_outline(fns: dict) -> None:
    schema = fns["snap_footprints_to_grid"].parameters
    assert "anchor" not in schema.get("required", [])
    assert schema["properties"]["anchor"]["default"] == "outline"
