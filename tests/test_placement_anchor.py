"""Edge anchoring, locked footprints and the inside-the-outline autoplacement (GitHub issue 133).

Every position claim here is measured on the raw tokens of the saved file: the footprint's
``(at x y angle)`` and the ``(fp_rect (start ..) (end ..) (layer "F.CrtYd"))`` it holds, rotated by
hand for the angles used, never through a ``kicad_tools`` convenience property. Fixtures are built
through ``kicad_tools``' object model and saved through the write layer.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import write_layer
from boardproof.sourcing.footprint_gen import generate_footprint
from boardproof.toolsets import placement as placement_toolset

BOARD_W, BOARD_H = 100.0, 60.0


def _tools() -> dict:
    mcp = MCPServer("test")
    placement_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture
def tools() -> dict:
    return _tools()


@pytest.fixture
def chips(tmp_path) -> dict[str, Path]:
    out = {}
    for size in ("0805", "1206"):
        path = tmp_path / f"{size}.kicad_mod"
        assert generate_footprint("chip", str(path), size=size)["status"] == "ok"
        out[size] = path
    return out


def _board(tmp_path: Path, chips: dict, parts: list[tuple]) -> Path:
    """A 100 x 60 board whose outline corner sits at page (98.5, 75), with ``parts``
    ``(reference, size, local x, local y[, rotation])`` placed through kicad_tools."""
    from kicad_tools.schema import PCB

    board = PCB.create(width=BOARD_W, height=BOARD_H)
    for ref, size, x, y, *rot in parts:
        board.add_footprint_from_file(chips[size], ref, x, y, rotation=rot[0] if rot else 0.0)
    path = tmp_path / "b.kicad_pcb"
    write_layer.save_pcb(board, path)
    return path


# --------------------------------------------------------------------------- raw readers


def _root(path):
    return write_layer.load(path)


def _fp(root, ref):
    for node in root.children:
        if not node.is_atom and node.name == "footprint":
            for child in node.children:
                if not child.is_atom and child.name == "property" and child.children[0].value == "Reference" \
                        and child.children[1].value == ref:
                    return node
    raise AssertionError(f"no footprint {ref}")


def _raw_at(path, ref):
    at = _fp(_root(path), ref).find("at")
    values = [float(v) for v in at.values]
    return values[0], values[1], (values[2] if len(values) > 2 else 0.0)


# --------------------------------------------------------------------------- lock_footprints


def test_lock_with_an_unknown_reference_writes_nothing(tmp_path, chips, tools):
    pcb = _board(tmp_path, chips, [("R1", "0805", 10, 10)])
    before = pcb.read_bytes()
    result = tools["lock_footprints"](str(pcb), ["R1", "NOPE"])
    assert result["status"] == "error" and result["code"] == "unknown_reference", result
    assert pcb.read_bytes() == before


# --------------------------------------------------------------------------- place_footprints_at_edge


@pytest.mark.parametrize("spec, code", [
    ({"reference": "J1", "edge": "left", "along_mm": 500.0}, "outside_outline"),
])
def test_a_bad_spec_refuses_the_whole_call_and_writes_nothing(tmp_path, chips, tools, spec, code):
    pcb = _board(tmp_path, chips, [("J1", "1206", 40, 30), ("J2", "1206", 60, 30)])
    before = pcb.read_bytes()
    result = tools["place_footprints_at_edge"](str(pcb), [{"reference": "J2", "edge": "right"}, spec])
    assert result["status"] == "error" and result["problems"][0]["code"] == code, result
    assert pcb.read_bytes() == before


def test_a_locked_part_is_never_moved(tmp_path, chips, tools):
    pcb = _board(tmp_path, chips, [("J1", "1206", 40, 30)])
    tools["lock_footprints"](str(pcb), ["J1"])
    before = _raw_at(pcb, "J1")
    result = tools["place_footprints_at_edge"](str(pcb), [{"reference": "J1", "edge": "left"}])
    assert result["status"] == "error" and result["problems"][0]["code"] == "locked_footprint", result
    assert _raw_at(pcb, "J1") == before


def test_a_collision_with_another_courtyard_refuses_the_call(tmp_path, chips, tools):
    pcb = _board(tmp_path, chips, [("J1", "1206", 40, 30), ("R1", "1206", 2.5, 30)])
    before = pcb.read_bytes()
    result = tools["place_footprints_at_edge"](str(pcb), [{"reference": "J1", "edge": "left", "offset_mm": 0.0}])
    assert result["status"] == "error" and result["problems"][0]["code"] == "collision", result
    assert pcb.read_bytes() == before
    # two placed parts that would meet each other
    result = tools["place_footprints_at_edge"](str(pcb), [
        {"reference": "J1", "edge": "right", "along_mm": 30.0}, {"reference": "R1", "edge": "right", "along_mm": 30.5}])
    assert result["status"] == "error" and result["problems"][0]["code"] == "collision", result


# --------------------------------------------------------------------------- the self-check fires


def _corrupt_write(monkeypatch, edit):
    original = write_layer._write_temp

    def corrupting(text, path):
        return original(edit(text), path)

    monkeypatch.setattr(write_layer, "_write_temp", corrupting)


def _shift_first_footprint_at(text: str) -> str:
    def bump(m):
        return f"\n\t\t(at {float(m.group(1)) + 0.5:g} {m.group(2)}"

    # a footprint's own (at ...) sits two tabs deep; its pads' and texts' are deeper
    return re.sub(r"\n\t\t\(at ([-\d.]+) ([-\d.]+)", bump, text, count=1)


def test_edge_placement_self_check_fires_on_a_corrupted_write(tmp_path, chips, tools, monkeypatch):
    pcb = _board(tmp_path, chips, [("J1", "1206", 40, 30)])
    before = pcb.read_bytes()
    _corrupt_write(monkeypatch, _shift_first_footprint_at)
    result = tools["place_footprints_at_edge"](str(pcb), [{"reference": "J1", "edge": "left", "offset_mm": 3.0}])
    assert result.get("ok") is False and result["code"] == "write_not_verified", result
    assert pcb.read_bytes() == before


def test_lock_self_check_fires_when_the_token_is_not_written(tmp_path, chips, tools, monkeypatch):
    pcb = _board(tmp_path, chips, [("J1", "1206", 40, 30)])
    before = pcb.read_bytes()
    _corrupt_write(monkeypatch, lambda text: text.replace("(locked yes)", ""))
    result = tools["lock_footprints"](str(pcb), ["J1"])
    assert result.get("ok") is False and result["code"] == "write_not_verified", result
    assert pcb.read_bytes() == before


# --------------------------------------------------------------------------- autoplacement inside the outline


def _parts_grid(n, size="1206"):
    return [(f"R{i}", size, 5 + 3 * (i % 5), 5 + 3 * (i // 5)) for i in range(n)]


def _propose(tools, pcb, refs=None, **kw):
    result = tools["propose_autoplacement"](str(pcb), refs, **kw)
    assert result["status"] == "pending_confirmation", result
    return result


def test_autoplacement_that_does_not_fit_proposes_nothing(tmp_path, chips, tools):
    pcb = _board(tmp_path, chips, _parts_grid(60))
    result = tools["propose_autoplacement"](str(pcb))
    # 60 parts of 4.4 x 2.1 with 2 mm spacing need far more than 100 x 60 mm? they fit: shrink the clearance question
    if result["status"] == "pending_confirmation":
        result = tools["propose_autoplacement"](str(pcb), None, edge_clearance_mm=0.5, spacing_mm=20.0)
    assert result["status"] == "error" and result["code"] == "does_not_fit" and result["unplaced"], result
    assert "revision_token" not in result


def test_autoplacement_confirm_self_check_fires_on_a_corrupted_write(tmp_path, chips, tools, monkeypatch):
    pcb = _board(tmp_path, chips, [("R1", "1206", 50, 30)])
    proposal = _propose(tools, pcb)
    before = pcb.read_bytes()
    _corrupt_write(monkeypatch, _shift_first_footprint_at)
    result = tools["confirm_autoplacement"](proposal["revision_token"])
    assert result.get("ok") is False and result["code"] == "write_not_verified", result
    assert pcb.read_bytes() == before
    monkeypatch.undo()
    assert tools["confirm_autoplacement"](proposal["revision_token"])["status"] == "confirmed"  # the token stayed valid


# --------------------------------------------------------------------------- the other tools honour a lock


def test_the_other_placement_tools_leave_a_locked_part_alone(tmp_path, chips, tools):
    pcb = _board(tmp_path, chips, [("R1", "1206", 10, 10), ("R2", "1206", 30, 14), ("R3", "1206", 52.3, 22.2)])
    tools["lock_footprints"](str(pcb), ["R2"])
    before = _raw_at(pcb, "R2")
    aligned = tools["align_footprints"](str(pcb), ["R1", "R2", "R3"], "y", "center")
    assert aligned["status"] == "ok" and aligned["locked_skipped"] == ["R2"], aligned
    assert _raw_at(pcb, "R2") == before
    assert _raw_at(pcb, "R1")[1] == pytest.approx(85.0, abs=1e-6)  # the anchor (first ref) stays
    assert _raw_at(pcb, "R3")[1] == pytest.approx(85.0, abs=1e-6)  # the movable one joins it
    dist = tools["distribute_footprints"](str(pcb), ["R1", "R2", "R3"], "x")
    assert dist["status"] == "ok" and dist["locked_skipped"] == ["R2"], dist
    assert _raw_at(pcb, "R2") == before
    snapped = tools["snap_footprints_to_grid"](str(pcb), ["R1", "R2", "R3"], 2.54)
    assert snapped["status"] == "ok" and snapped["locked_skipped"] == ["R2"], snapped
    assert _raw_at(pcb, "R2") == before
    placed = tools["place_footprints"](str(pcb), [{"reference": "R2", "x": 1.0, "y": 1.0}, {"reference": "R3", "x": 60.0, "y": 40.0}], detail=True)
    assert placed["status"] == "partial" and placed["moved"] == ["R3"], placed
    assert placed["errors"][0]["code"] == "locked_footprint"
    assert _raw_at(pcb, "R2") == before
    packed = tools["pack_footprints_densely"](str(pcb), ["R1", "R2", "R3"])
    assert packed["status"] == "error" and packed["code"] == "locked_footprint", packed
    assert _raw_at(pcb, "R2") == before
