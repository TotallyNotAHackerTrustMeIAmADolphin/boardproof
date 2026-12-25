"""The placement tools read the board once for their checks (GitHub issue 680).

The raw tree a tool hands to its checks is the first one it loads. These tests catch it there and prove
that no check and no write changes it, that nothing before the write parses the file again, and that what
the answer says about the written board (collisions, frame) comes from the file on the disk and not from that tree.
Board: the golden board with one round slot, built through the write layer on a ``tmp_path`` copy.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from kicad_tools.sexp import SExp, parser, parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import placement_anchor, raw_geometry, write_layer
from boardproof.toolsets import placement
from tests.test_edge_cutouts_direct import SLOT_CIRCLE, _add
from tests.test_placement_rounded_outline import _golden

SLOT = (26.5, 20.0)  # the slot's centre, board-local
FREE = (8.0, 34.0)


@pytest.fixture
def tools() -> dict:
    mcp = MCPServer("test")
    placement.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture
def pcb(tmp_path) -> Path:
    return _add(_golden(tmp_path), SLOT_CIRCLE)


def _refs(pcb: Path) -> list[str]:
    return [raw_geometry.reference_of(n) for n in _footprints(write_layer.load(pcb))]


def _footprints(root: Any) -> list[Any]:
    return [n for n in root.children if not n.is_atom and n.name == "footprint"]


def _content(node: SExp) -> tuple:
    """Everything a node holds, copied: a later change of the tree does not reach it."""
    own = tuple(getattr(node, slot) for slot in SExp.__slots__ if slot != "children")
    return own, tuple(_content(c) for c in node.children)


def _watch(monkeypatch) -> list[tuple[SExp, tuple]]:
    """Every tree ``write_layer.load`` gives out, with its content at that moment."""
    seen: list[tuple[SExp, tuple]] = []
    real = write_layer.load

    def load(path):
        root = real(path)
        seen.append((root, _content(root)))
        return root

    monkeypatch.setattr(write_layer, "load", load)
    return seen


def _count(monkeypatch) -> Counter:
    """How often each text of a whole board is parsed, by whoever parses it."""
    texts: Counter = Counter()
    real = parser.Parser.parse

    def parse(self):
        if len(self.text) > 1500 and self.text.startswith("(kicad_pcb"):
            texts[self.text] += 1
        return real(self)

    monkeypatch.setattr(parser.Parser, "parse", parse)
    return texts


def _calls(refs: list[str]) -> dict[str, tuple[str, tuple, tuple[str, ...], int]]:
    """name -> (tool, arguments after the path, expected status, parses of the unchanged bytes)."""
    a, b, c = refs[:3]
    at = dict(zip(("x", "y"), FREE, strict=True))
    in_slot = dict(zip(("x", "y"), SLOT, strict=True))
    return {
        "refused spec": ("place_footprints", ([{"reference": a, **at, "colour": "red"}],), ("error",), 2),
        "refused slot": ("place_footprints", ([{"reference": a, **in_slot}],), ("error",), 2),
        "refused slot after a flip": ("place_footprints", ([{"reference": a, **in_slot, "side": "back"}],), ("error",), 2),
        "move": ("place_footprints", ([{"reference": a, **at}],), ("ok",), 2),
        "flip": ("place_footprints", ([{"reference": a, **at, "side": "back"}],), ("ok",), 2),
        "add": ("place_footprints", ([{"reference": "R99", **at, "library_id": "Resistor_SMD:R_0603_1608Metric"}],), ("ok",), 2),
        "align": ("align_footprints", ([a, b], "y", "center"), ("ok",), 2),
        "distribute": ("distribute_footprints", ([a, b, c], "x"), ("ok",), 2),
        "snap": ("snap_footprints_to_grid", ([a, b], 2.54, "absolute"), ("ok",), 2),
        "pack": ("pack_footprints_densely", ([a, b],), ("ok", "partial"), 2),
        # the write itself reads a source and the tree it edits
        "edge": ("place_footprints_at_edge", ([{"reference": a, "edge": "left", "offset_mm": 1.0}],), ("ok",), 3),
        "propose": ("propose_autoplacement", ([a],), ("pending_confirmation",), 2),
    }


CASES = list(_calls(["A", "B", "C"]))


@pytest.mark.parametrize("case", CASES)
def test_the_tree_of_the_checks_is_only_read_and_read_once(case, pcb, tools, monkeypatch):
    tool, args, status, parses = _calls(_refs(pcb))[case]
    text = pcb.read_text(encoding="utf-8")
    seen, texts = _watch(monkeypatch), _count(monkeypatch)
    result = tools[tool](str(pcb), *args)
    monkeypatch.undo()
    assert result["status"] in status, result
    root, handed_over = seen[0]
    assert handed_over == _content(parse_string(text)), "the checks get the file as it was before the call"
    assert _content(root) == handed_over, "a check or the write changed the tree the checks share"
    assert texts[text] == parses, (case, texts.values())
    assert (pcb.read_text(encoding="utf-8") != text) is (result["status"] in ("ok", "partial"))
    if case.startswith("refused slot"):
        assert result["code"] == "in_cutout", result
    if tool != "pack_footprints_densely":
        assert result["origin_mm"] == placement._outline_frame(pcb)[0]["origin_mm"], result


def test_a_confirmed_autoplacement_only_reads_the_tree_of_its_checks(pcb, tools, monkeypatch):
    proposal = tools["propose_autoplacement"](str(pcb), _refs(pcb)[:1])
    text = pcb.read_text(encoding="utf-8")
    seen, texts = _watch(monkeypatch), _count(monkeypatch)
    result = tools["confirm_autoplacement"](proposal["revision_token"])
    monkeypatch.undo()
    assert result["status"] == "confirmed", result
    root, handed_over = seen[0]
    assert _content(root) == handed_over == _content(parse_string(text))
    assert texts[text] == 4  # the model, the checks, and the two trees of the write
    assert result["origin_mm"] == placement._outline_frame(pcb)[0]["origin_mm"]


def _then_another_writer(pcb: Path, onto: str, victim: str) -> None:
    """Between the tool's write and its answer the file changes: ``victim`` lies on ``onto`` and the outline is wider."""
    root = write_layer.load_file(pcb)
    node = {raw_geometry.reference_of(n): n for n in _footprints(root)}
    for i in (0, 1):
        write_layer.set_number(node[victim].find("at"), i, float(node[onto].find("at").values[i]))
    x, y = placement._outline_frame(pcb)[0]["origin_mm"]
    root.append(parse_string(f'(gr_line (start {x - 5} {y}) (end {x} {y}) (stroke (width 0.1) (type default)) (layer "Edge.Cuts") '
                             '(uuid "55555555-5555-5555-5555-555555555555"))'))
    write_layer.save(root, pcb)


@pytest.mark.parametrize("case", ["move", "align", "distribute", "snap", "pack", "edge"])
def test_what_the_answer_says_after_the_write_is_read_from_the_disk(case, pcb, tools, monkeypatch):
    refs = _refs(pcb)
    tool, args, _status, _parses = _calls(refs)[case]
    owner, name = (placement_anchor, "write_positions") if case == "edge" else (write_layer, "save_pcb")
    real = getattr(owner, name)
    before = placement._outline_frame(pcb)[0]["origin_mm"]

    def write(*a, **k):
        done = real(*a, **k)
        _then_another_writer(pcb, refs[0], refs[3])
        return done

    monkeypatch.setattr(owner, name, write)
    result = tools[tool](str(pcb), *args, detail=True)
    assert result["collision_check"] == "measured", result
    assert any({refs[0], refs[3]} == set(c["between"]) and not c["existed_before"] for c in result["collisions"]), result
    if case != "pack":  # its answer carries no frame
        assert result["origin_mm"] == [before[0] - 5, before[1]], result


def test_the_frame_of_a_confirmed_autoplacement_is_read_after_the_write(pcb, tools, monkeypatch):
    refs = _refs(pcb)
    before = placement._outline_frame(pcb)[0]["origin_mm"]
    proposal = tools["propose_autoplacement"](str(pcb), refs[:1])
    real = placement_anchor.write_positions

    def write(*a, **k):
        done = real(*a, **k)
        _then_another_writer(pcb, refs[0], refs[3])
        return done

    monkeypatch.setattr(placement_anchor, "write_positions", write)
    result = tools["confirm_autoplacement"](proposal["revision_token"])
    assert result["status"] == "confirmed" and result["origin_mm"] == [before[0] - 5, before[1]], result


@pytest.mark.parametrize("why", ["unknown reference", "all locked"])
def test_a_call_that_writes_nothing_reads_no_third_tree(why, pcb, tools, monkeypatch):
    refs = _refs(pcb)[:3]
    if why == "all locked":
        assert tools["lock_footprints"](str(pcb), refs)["status"] == "ok"
    else:
        refs = ["ZZ1", *refs[1:]]
    text, frame = pcb.read_text(encoding="utf-8"), placement._outline_frame(pcb)[0]
    texts = _count(monkeypatch)
    for tool, args in (("align_footprints", ("y", "center")), ("distribute_footprints", ("x",)),
                       ("snap_footprints_to_grid", (2.54,)), ("propose_autoplacement", ())):
        texts.clear()
        result = tools[tool](str(pcb), refs, *args)
        assert not result.get("moved") and texts[text] == 2, (tool, texts.values(), result)
        assert {k: result[k] for k in frame} == frame, (tool, result)
    assert pcb.read_text(encoding="utf-8") == text


def test_a_written_board_that_cannot_be_read_back_is_not_measured(pcb, tools, monkeypatch):
    """The tree from before the write never stands in for the one after it."""
    monkeypatch.setattr(placement, "_raw_or_none", lambda _path: None)
    result = tools["place_footprints"](str(pcb), [{"reference": _refs(pcb)[0], "x": FREE[0], "y": FREE[1]}])
    assert result["status"] == "ok" and result["collision_check"] == "not_measured" and "collisions" not in result, result
    assert result["origin_mm"] == placement._outline_frame(pcb)[0]["origin_mm"]
