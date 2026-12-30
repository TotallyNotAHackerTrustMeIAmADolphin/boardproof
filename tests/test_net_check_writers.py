"""Every copper writer reports KiCad's propagated net (issue 429).

Stubbed: each writer's module confirm is replaced by one that writes a revision with one moved
segment, and kicad-cli's saving run puts that segment on another net. Real: the shared helper on
the tiny_tapeout demo with case V1 of issue 332 (a track touching only HK_CSB copper written as VBUS).
"""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import pytest
from mcp.client.client import Client
from mcp.server.mcpserver import MCPServer

from boardproof import (bundle_pitch, dangling_copper, net_propagation, pour_step, track_edit, track_merge,
                        track_widening, via_fill_move, via_reduction, write_layer)
from boardproof import checkpoint
from boardproof.server import build_server
from boardproof.toolsets import routing as routing_toolset
from tests._fixture_copy import copy_fixture
from tests.test_net_propagation import _base, _first_segment, _stub_kicad

assert bundle_pitch  # confirmed through confirm_track_edit (propose_bundle_pitch issues its token)


def _tools() -> dict:
    mcp = MCPServer("test")
    routing_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _move_first_segment(root) -> str:
    seg = _first_segment(root)
    end = seg.find("end")
    write_layer.set_number(end, 0, float(end.values[0]) + 0.001)
    return str(seg.find("uuid").values[0])


def _revision(src: Path, status: str) -> dict:
    out = src.parent / "rev" / src.name
    out.parent.mkdir()
    for f in src.parent.iterdir():
        if f.is_file():
            shutil.copy(f, out.parent / f.name)
    root = write_layer.load(out)
    _move_first_segment(root)
    write_layer.save(root, out)
    return {"status": status, "ok": True, "output_pcb": str(out)}


def _flip(root) -> None:
    write_layer.set_string(_first_segment(root).find("net"), 0, "OTHER")


WRITERS = [  # tool name, module, module function, call args after (pcb, token)
    ("confirm_track_edit", track_edit, "confirm_track_edit", ()),
    ("confirm_via_fill_moves", via_fill_move, "confirm_via_fill_moves", ()),
    ("confirm_track_cleanup", track_merge, "confirm_track_cleanup", ()),
    ("confirm_track_widening", track_widening, "confirm_track_widening", ()),
    ("confirm_dangling_copper_removal", dangling_copper, "confirm_dangling_copper_removal", ()),
    ("confirm_via_reduction", via_reduction, "confirm_via_reduction", ()),
]


@pytest.mark.parametrize(("tool", "module", "fn", "extra"), WRITERS, ids=[w[0] for w in WRITERS])
def test_a_revision_writer_reports_kicads_net(tmp_path, monkeypatch, tool, module, fn, extra):
    src = _base(tmp_path)
    monkeypatch.setattr(module, fn, lambda pcb, token, *a, **k: _revision(Path(pcb), "edited"))
    _stub_kicad(monkeypatch, _flip)
    result = _tools()[tool](str(src), "tok", *extra)
    assert result["status"] == "incomplete" and result["ok"] is False, result
    (diff,) = result["net_differences"]
    assert diff["kicad_net"] == "OTHER"
    assert result["pcb_path"] == result["output_pcb"]


@pytest.mark.parametrize(("tool", "module", "fn", "extra"), WRITERS[:1], ids=["clean"])
def test_a_revision_writer_whose_nets_hold_is_unchanged(tmp_path, monkeypatch, tool, module, fn, extra):
    src = _base(tmp_path)
    monkeypatch.setattr(module, fn, lambda pcb, token, *a, **k: _revision(Path(pcb), "edited"))
    _stub_kicad(monkeypatch, lambda root: None)
    result = _tools()[tool](str(src), "tok")
    assert result["status"] == "edited" and "net_differences" not in result


def test_a_refused_write_runs_no_check(tmp_path, monkeypatch):
    src = _base(tmp_path)
    monkeypatch.setattr(track_edit, "confirm_track_edit", lambda pcb, token: {"status": "refused", "ok": False})

    def boom(*a, **k):
        raise AssertionError("no check without a written revision")

    monkeypatch.setattr(net_propagation, "check_written", boom)
    assert _tools()["confirm_track_edit"](str(src), "tok")["status"] == "refused"


def test_confirm_route_reports_kicads_net(tmp_path, monkeypatch):
    src = _base(tmp_path)

    def apply(pcb_path, traces, vias, expected_copper=None):
        root = write_layer.load(pcb_path)
        _move_first_segment(root)
        write_layer.save(root, pcb_path)
        return {"ok": True}

    monkeypatch.setattr(routing_toolset, "_apply_specs", apply)
    _stub_kicad(monkeypatch, _flip)
    routing_toolset._PENDING_ROUTES["tok429"] = (
        {"pcb_path": str(src), "trace_specs": [], "via_specs": [],
         "bound": checkpoint.bind_project(src)[0]}, 1e12)
    result = _tools()["confirm_route"](str(src), "tok429")
    assert result["status"] == "incomplete", result
    assert [d["kicad_net"] for d in result["net_differences"]] == ["OTHER"]


def test_confirm_pour_step_reports_kicads_net(tmp_path, monkeypatch):
    src = _base(tmp_path)
    monkeypatch.setattr(pour_step, "confirm_pour_step", lambda pcb, token, **k: _revision(Path(pcb), "poured"))
    _stub_kicad(monkeypatch, _flip)

    async def call():
        async with Client(build_server(), mode="auto") as client:
            got = await client.call_tool("confirm_pour_step", {
                "pcb_path": str(src), "revision_token": "tok", "parity": "not_applicable",
                "parity_reason": "fixture", "baseline": {"x": 1}})
        return got.structured_content or json.loads(got.content[0].text)

    result = asyncio.run(call())
    assert result["status"] == "incomplete", result
    assert [d["kicad_net"] for d in result["net_differences"]] == ["OTHER"]


def test_a_removal_checks_every_remaining_item():
    from kicad_tools.sexp import parse_string

    def seg(uid):
        return f'(segment (start 0 0) (end 1 0) (width 0.2) (layer "F.Cu") (net "A") (uuid "{uid}"))'

    before = parse_string(f"(kicad_pcb {seg('a')} {seg('b')} {seg('c')})")
    after = parse_string(f"(kicad_pcb {seg('a')} {seg('b')})")
    assert net_propagation.changed_ids(before, after) == {"a", "b"}
    assert net_propagation.changed_ids(after, after) == set()


def test_an_added_or_changed_zone_checks_every_item():
    from kicad_tools.sexp import parse_string

    seg = '(segment (start 0 0) (end 1 0) (width 0.2) (layer "F.Cu") (net "A") (uuid "s"))'

    def zone(net):
        return f'(zone (net "{net}") (layer "F.Cu") (uuid "z") (polygon (pts (xy 0 0) (xy 1 0) (xy 1 1))))'

    bare = parse_string(f"(kicad_pcb {seg})")
    poured = parse_string(f"(kicad_pcb {seg} {zone('A')})")
    assert net_propagation.changed_ids(bare, poured) == {"s"}
    assert net_propagation.changed_ids(poured, parse_string(f"(kicad_pcb {seg} {zone('B')})")) == {"s"}
    assert net_propagation.changed_ids(poured, poured) == set()


def test_an_unreadable_revision_is_incomplete(tmp_path):
    src = _base(tmp_path)
    result = net_propagation.with_net_check({"status": "edited"}, src, tmp_path / "missing.kicad_pcb")
    assert result["status"] == "incomplete" and "could not be checked" in result["reason"]


def test_real_kicad_finds_v1_in_a_revision(tiny_tapeout, tmp_path):
    out = tmp_path / "rev"
    copy_fixture(tiny_tapeout.parent, out)
    rev = out / tiny_tapeout.name
    board = write_layer.load_pcb(rev)
    # V1 of issue 332 in board-local mm, as add_traces passes them: the demo's outline starts at (56.5, 53.5)
    board.add_trace((10.1525, 62.5), (9.7, 62.5), width=0.2, layer="F.Cu", net="VBUS")
    write_layer.save_pcb(board, rev)
    result = net_propagation.with_net_check({"status": "edited"}, tiny_tapeout, rev)
    assert result["status"] == "incomplete", result
    assert [(d["written_net"], d["kicad_net"], d["in_source"]) for d in result["net_differences"]] == [
        ("VBUS", "HK_CSB", False)]  # the new track is not in the source


# --- in_source: was the difference already in the source board? (issue 430) ---


def _zone_change(tmp_path: Path) -> tuple:
    """The source tree and a revision that removes the source's zone (a write that changes a zone)."""
    src = _base(tmp_path)
    before = write_layer.load(src)
    out = src.parent / "rev" / src.name
    out.parent.mkdir()
    for f in src.parent.iterdir():
        if f.is_file():
            shutil.copy(f, out.parent / f.name)
    root = write_layer.load(out)
    root.children.remove(next(n for n in root.children if getattr(n, "name", None) == "zone"))
    write_layer.save(root, out)
    return before, out


def _has_zone(root) -> bool:
    return any(getattr(n, "name", None) == "zone" for n in root.children)


def test_a_difference_the_source_already_had_is_in_source(tmp_path, monkeypatch):
    before, out = _zone_change(tmp_path)
    _stub_kicad(monkeypatch, _flip)  # KiCad flips the segment on the source and on the revision
    result = net_propagation.with_net_check({"status": "ok"}, before, out)
    assert result["status"] == "incomplete"
    (diff,) = result["net_differences"]
    assert diff["in_source"] is True and "in_source_note" not in result


def test_a_difference_the_write_made_is_not_in_source(tmp_path, monkeypatch):
    before, out = _zone_change(tmp_path)
    _stub_kicad(monkeypatch, lambda root: None if _has_zone(root) else _flip(root))  # the revision only
    result = net_propagation.with_net_check({"status": "ok"}, before, out)
    assert result["status"] == "incomplete"
    (diff,) = result["net_differences"]
    assert diff["in_source"] is False


def test_an_unchecked_source_leaves_in_source_out_and_says_so(tmp_path, monkeypatch):
    before, out = _zone_change(tmp_path)

    def change(root):
        if _has_zone(root):
            raise RuntimeError("source run failed")
        _flip(root)

    _stub_kicad(monkeypatch, change)
    result = net_propagation.with_net_check({"status": "ok"}, before, out)
    assert result["status"] == "incomplete"
    (diff,) = result["net_differences"]
    assert "in_source" not in diff
    assert "source board's nets could not be checked" in result["in_source_note"]


@pytest.fixture
def tiny_tapeout(kicad_demo):
    return next(kicad_demo("tiny_tapeout").glob("*.kicad_pcb"))
