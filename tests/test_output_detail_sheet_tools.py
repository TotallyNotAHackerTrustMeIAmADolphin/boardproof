"""Short default answers of find_overlaps, delete_wires and set_properties (GitHub issue 512), as issue 230 does it
(``output_detail``): full counts, the first items, and every item with ``detail=true``. A cut answer says that it is cut,
how many items of each kind there are and how to get the rest; refusals, connectivity changes, dangling items and skipped
items are never cut."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, output_detail, sheet_editing, sheet_overlaps, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset

EVERYTHING = [{"region": [0, 0, 297, 210]}]


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture(scope="module")
def tools() -> dict:
    mcp = MCPServer("t")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _project(tmp_path: Path) -> Path:
    return Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])


def _wires_sheet(tmp_path: Path, tools: dict, n: int) -> Path:
    """``n`` separate horizontal wires, joined to nothing."""
    sch = _project(tmp_path)
    specs = [{"p1": [25.4, 25.4 + 2.54 * i], "p2": [50.8, 25.4 + 2.54 * i], "route": "direct", "snap": False} for i in range(n)]
    assert tools["add_wires"](str(sch), specs)["status"] == "ok"
    return sch


def _parts_sheet(tmp_path: Path, tools: dict, n: int) -> Path:
    sch = _project(tmp_path)
    specs = [{"lib_id": "Device:R", "x": 25.4 + 12.7 * (i % 15), "y": 50.8 + 25.4 * (i // 15), "ref": f"R{i + 1}", "value": "1k"} for i in range(n)]
    assert tools["add_symbols"](str(sch), specs)["status"] == "ok"
    return sch


def _wires(sch: Path) -> list:
    return sheet_editing._kids(write_layer.load(sch), "wire")


# --------------------------------------------------------------------------- find_overlaps


def _finding(kind: str, i: int) -> dict:
    return {"kind": kind, "n": i}


def test_the_places_of_a_cut_list_are_shared_between_the_kinds_and_the_order_stays() -> None:
    many = [_finding("pin_on_wire", i) for i in range(300)] + [_finding("text_text", i) for i in range(3)] + [_finding("symbol_symbol", 0)]
    shown = sheet_overlaps._shared_out(many, 50)
    assert len(shown) == 50 and Counter(f["kind"] for f in shown) == {"pin_on_wire": 46, "text_text": 3, "symbol_symbol": 1}
    assert shown == [f for f in many if f in shown]                       # the order of the full list
    assert [f["n"] for f in shown if f["kind"] == "pin_on_wire"] == list(range(46))
    assert sheet_overlaps._shared_out(many, len(many)) == many and sheet_overlaps._shared_out([], 5) == []
    assert len(sheet_overlaps._shared_out(many, len(many) - 1)) == len(many) - 1


@pytest.fixture(scope="module")
def video(kicad_demos_dir) -> str:
    return str(kicad_demos_dir / "video" / "video.kicad_sch")


@pytest.fixture(scope="module")
def video_full(tools, video) -> dict:
    return tools["find_overlaps"](video, detail=True)


def test_find_overlaps_lists_a_rare_kind_that_the_first_50_findings_lack(tools, tmp_path, monkeypatch) -> None:
    """On the video demo the first 50 hold every kind, so only this test proves that the tool shares the places out."""
    def finding(kind: str, i: int) -> dict:
        return {"kind": kind, "sheet": "demo.kicad_sch", "at": [i, 0], "items": [{"uuid": f"u{i}"}]}

    sch = _project(tmp_path)
    found = [finding("text_text", i) for i in range(output_detail.FINDINGS_LIMIT + 10)] + [finding("label_on_pin", 0)]
    monkeypatch.setattr(sheet_overlaps, "_findings", lambda *_a: (found, []))
    full = tools["find_overlaps"](str(sch), detail=True)["findings"]
    assert "label_on_pin" not in {f["kind"] for f in full[:output_detail.FINDINGS_LIMIT]}   # a plain cut would hide it
    out = tools["find_overlaps"](str(sch))
    assert out["counts"]["label_on_pin"] == out["listed_by_kind"]["label_on_pin"] == 1 and len(out["findings"]) == output_detail.FINDINGS_LIMIT
    assert out["findings"][-1]["kind"] == "label_on_pin"


def test_find_overlaps_never_cuts_what_was_not_read(tools, tmp_path, monkeypatch) -> None:
    sch = _project(tmp_path)
    gaps = [{"reason": f"gap {i}"} for i in range(120)]
    monkeypatch.setattr(sheet_overlaps, "_findings", lambda *_a: ([], gaps))
    assert len(tools["find_overlaps"](str(sch))["skipped"]) == 120


# --------------------------------------------------------------------------- delete_wires


def test_delete_wires_lists_20_and_deletes_all(tmp_path, tools) -> None:
    sch = _wires_sheet(tmp_path, tools, 21)
    full = tools["delete_wires"](str(sch), EVERYTHING, dry_run=True, detail=True)
    dry = tools["delete_wires"](str(sch), EVERYTHING, dry_run=True)
    assert len(full["would_delete"]) == full["count"] == 21 and not [k for k in full if k.endswith("_truncated") or k == "detail_note"]
    assert dry["would_delete"] == full["would_delete"][:20] and dry["would_delete_count"] == dry["count"] == 21
    assert dry["would_delete_truncated"] is True and "detail=true" in dry["detail_note"] and "would_delete" in dry["detail_note"]
    assert "dry_run" not in dry["detail_note"] and len(_wires(sch)) == 21
    real = tools["delete_wires"](str(sch), EVERYTHING)
    assert real["written"] is True and real["deleted"] == dry["would_delete"] and real["deleted_count"] == real["count"] == 21
    assert real["deleted_truncated"] is True and _wires(sch) == []
    # the list of a written call cannot be asked for again: the note says what to do instead
    assert "dry_run" in real["detail_note"] and "cannot be listed afterwards" in real["detail_note"]


def test_delete_wires_of_20_is_not_called_cut(tmp_path, tools) -> None:
    out = tools["delete_wires"](str(_wires_sheet(tmp_path, tools, 20)), EVERYTHING, dry_run=True)
    assert len(out["would_delete"]) == 20 == out["would_delete_count"]
    assert "would_delete_truncated" not in out and "detail_note" not in out


@pytest.fixture
def comb(tmp_path, tools) -> tuple[Path, str]:
    """A chain of 30 wires, each end on the next, and one wire that closes nothing: deleting the first leaves the chain's end dangling."""
    sch = _project(tmp_path)
    points = [[25.4 + 5.08 * i, 25.4 + (2.54 if i % 2 else 0)] for i in range(32)]
    assert tools["add_symbols"](str(sch), [
        {"lib_id": "Device:R", "x": 25.4, "y": 25.4 + 3.81, "ref": "R1", "value": "1k"},
        {"lib_id": "Device:R", "x": points[-1][0], "y": points[-1][1] + 3.81, "ref": "R2", "value": "1k"}])["status"] == "ok"
    assert tools["add_wires"](str(sch), [{"p1": a, "p2": b, "route": "direct", "snap": False} for a, b in zip(points, points[1:], strict=False)])["status"] == "ok"
    first = next(w for w in _wires(sch) if sheet_editing._same(sheet_editing._wire_ends(w)[0], (25.4, 25.4)))
    return sch, sheet_editing._uuid(first)


def test_delete_wires_cuts_the_dangling_wires_it_removed_and_counts_them_per_kind(comb, tools) -> None:
    sch, uid = comb
    args = dict(allow_connectivity_change=True, remove_dangling=True)
    full = tools["delete_wires"](str(sch), [{"uuids": [uid]}], dry_run=True, detail=True, **args)
    assert len(full["dangling_removed"]) == 30 and full["count"] == 1, full
    short = tools["delete_wires"](str(sch), [{"uuids": [uid]}], **args)
    assert short["written"] is True and short["dangling_removed"] == full["dangling_removed"][:20], short
    assert short["dangling_removed_count"] == 30 and short["dangling_removed_truncated"] is True
    assert short["dangling_removed_by_kind"] == {"wire": 30} and "dangling_removed" in short["detail_note"]
    assert "deleted_truncated" not in short and _wires(sch) == []


# --------------------------------------------------------------------------- set_properties


def test_delete_symbols_is_cut_like_delete_wires(tmp_path, tools) -> None:  # issue 608
    sch = _parts_sheet(tmp_path, tools, 21)
    out = tools["delete_symbols"](str(sch), EVERYTHING, dry_run=True)
    assert len(out["would_delete"]) == 20 and out["would_delete_count"] == 21 and "detail=true" in out["detail_note"]
    full = tools["delete_symbols"](str(sch), EVERYTHING, dry_run=True, detail=True)
    assert len(full["would_delete"]) == 21 and "detail_note" not in full


def test_the_tool_texts_name_detail_and_the_cut(tools) -> None:
    for name, words in {
        "find_overlaps": ("detail=true", "By default 50", "shared between the kinds", "listed_by_kind", "skipped is never cut"),
        "delete_wires": ("detail=true", "first 20", "deleted_count", "deleted_truncated", "never cut", "dry_run"),
        "set_properties": ("detail=true", "first 20", "updated_count", "updated_truncated", "updated_by_action", "never cut", "dry_run"),
    }.items():
        text = " ".join((tools[name].__doc__ or "").split())
        assert [w for w in words if w not in text] == [], name
        if name != "find_overlaps":  # a dry run is cut like the call itself
            assert "returns everything" not in text, name
