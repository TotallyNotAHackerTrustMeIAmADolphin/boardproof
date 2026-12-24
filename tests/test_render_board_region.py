"""render_board_region (GitHub issue 381): regions of a board as 2D copper PNGs, front and back copper in
distinct colours. Real kicad-cli on a copy of the pic_programmer demo (KICAD_DEMOS_REQUIRED=1 makes a missing
demo fail instead of skip)."""

from __future__ import annotations

from pathlib import Path

from mcp.server.mcpserver import MCPServer
from PIL import Image

from boardproof import raw_geometry
from boardproof.toolsets import diagnostics

FRONT = (200, 52, 52)  # F.Cu in KiCad's built-in default theme


def _tool():
    mcp = MCPServer("test")
    diagnostics.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}["render_board_region"]  # type: ignore[attr-defined]


def _board(kicad_demo) -> Path:
    return kicad_demo("pic_programmer") / "pic_programmer.kicad_pcb"


def test_the_crop_lands_on_a_front_track_read_from_its_raw_tokens(kicad_demo, tmp_path):
    from boardproof import write_layer

    board = _board(kicad_demo)
    root = write_layer.load(board)
    segments = [  # F.Cu segments over 4 mm long, from the raw (start)/(end) tokens
        (node.find("start").values[:2], node.find("end").values[:2])
        for node in root.children
        if not node.is_atom and node.name == "segment" and node.find("layer").values[0] == "F.Cu"
    ]
    horizontal = next(s for s in segments if s[0][1] == s[1][1] and abs(s[1][0] - s[0][0]) > 4)
    vertical = next(s for s in segments if s[0][0] == s[1][0] and abs(s[1][1] - s[0][1]) > 4)
    off = round(1.5 / 25.4 * 300)  # 1.5 mm to each side: off a 0.5 mm track
    # A horizontal track pins the crop's y, a vertical one its x.
    for (sx, sy), (ex, ey), across in ((*horizontal, (0, off)), (*vertical, (off, 0))):
        mx, my = (sx + ex) / 2, (sy + ey) / 2
        result = _tool()(str(board), [[mx - 2, my - 2, mx + 2, my + 2]], str(tmp_path), dpi=300)
        assert result["status"] == "ok", result
        image = Image.open(result["images"][0]["png"]).convert("RGB")
        c = image.width // 2
        assert image.getpixel((c, c)) == FRONT  # the track's centre line
        assert image.getpixel((c - across[0], c - across[1])) != FRONT
        assert image.getpixel((c + across[0], c + across[1])) != FRONT


def test_a_region_outside_the_board_is_refused_and_nothing_is_written(kicad_demo, tmp_path):
    board = _board(kicad_demo)
    x0, y0, x1, y1 = raw_geometry.read_board_outline(board).bbox_mm
    out = tmp_path / "out"
    result = _tool()(str(board), [[x0, y0, x1 + 5, y1]], str(out))
    assert result["status"] == "incomplete"
    assert result["code"] == "region_outside_board"
    assert result["authoritative"] is False
    assert not out.exists()


def test_an_empty_region_list_or_box_is_refused(kicad_demo, tmp_path):
    board = _board(kicad_demo)
    x0, y0, _, _ = raw_geometry.read_board_outline(board).bbox_mm
    tool = _tool()
    assert tool(str(board), [], str(tmp_path))["code"] == "invalid_spec"
    assert tool(str(board), [[x0 + 5, y0 + 5, x0 + 5, y0 + 9]], str(tmp_path))["code"] == "invalid_spec"
    assert tool(str(board), [[x0, y0, x0 + 9]], str(tmp_path))["code"] == "invalid_spec"


def test_a_missing_board_is_refused(tmp_path):
    result = _tool()(str(tmp_path / "nope.kicad_pcb"), [[0, 0, 1, 1]], str(tmp_path))
    assert result["code"] == "file_not_found"
    assert result["authoritative"] is False
