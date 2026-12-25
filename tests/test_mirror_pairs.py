"""report_mirror_pairs (src/boardproof/mirror_pairs.py; GitHub issue 629).

One board for the file: the ``simple_led`` fixture (outline x 136 to 161, so its middle is x 148.5) plus footprints added through the
write layer. Each case has a footprint of its own, so the cases do not become each other's partners.
"""

from __future__ import annotations

import itertools
import math
import random
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer
from tests.test_alignment_offsets import board
from tests.test_part_pairs import conn

from boardproof import board_tidiness, mirror_pairs, raw_geometry, write_layer
from boardproof.toolsets import verification

MID = 148.5
TWO = ((-1, 0), (1, 0))
COLUMN = ((0, -2), (0, 0), (0, 2))
IC = ((-2, -1), (-2, 1), (2, 1), (2, -1))
SOT = ((-1, -1), (-1, 1), (1, 0))
BENT = ((0, 0), (3, 0), (3, 1))  # no mirror image of it is itself turned


def two(a: str, b: str, y: float, pads=TWO, turn=(0, 180), left=10.0, right=10.0, dy=0.0, side="F.Cu", value=("1k", "1k")) -> list[str]:
    lib = f"T:{a}"
    return [conn(a, MID - left, y, turn[0], value[0], lib, side, pads), conn(b, MID + right, y + dy, turn[1], value[1], lib, side, pads)]


PARTS = [
    *two("F1", "F2", 10, right=12), *two("F3", "F4", 14, dy=-0.5), *two("F5", "F6", 18, left=13.5),
    *two("R1", "R2", 22), *two("R3", "R4", 26, turn=(0, 0), value=("1k", "2k")), *two("R5", "R6", 30, turn=(0, 190)), *two("R7", "R8", 34, turn=(90, 90)),
    *two("B1", "B2", 38, turn=(30, 150), side="B.Cu"),
    *two("J1", "J2", 42, COLUMN, (0, 0)), *two("U1", "U2", 48, IC, (0, 0)), *two("Q1", "Q2", 54, SOT, (0, 0)), *two("K1", "K2", 58, BENT, (0, 0)),
    # the anchor is pad 1, so the anchors are not mirrored but the middles are
    conn("A1", MID - 10, 62, 0, "1", "T:A", pads=((0, 0), (4, 0))), conn("A2", MID + 10, 62, 180, "1", "T:A", pads=((0, 0), (4, 0))),
    # one part, two equally good places
    conn("C1", MID - 10, 70, 0, "1", "T:C"), conn("C2", MID + 10, 69, 0, "1", "T:C"), conn("C3", MID + 10, 71, 0, "1", "T:C"),
    # nearest first would pair M2 with M3 (0.9) and leave M1 and M4 alone
    conn("M1", MID - 10, 80, 0, "1", "T:M"), conn("M2", MID - 10, 82, 0, "1", "T:M"),
    conn("M3", MID + 10, 81.1, 0, "1", "T:M"), conn("M4", MID + 10, 84.5, 0, "1", "T:M"),
    conn("X1", MID, 100, 0, "1", "T:X"), conn("X2", MID + 0.5, 104, 90, "1", "T:X"), conn("X3", MID + 0.4, 108, 0, "1", "T:X"),
    conn("L1", MID - 10, 112, 0, "1", "T:L"), conn("L2", MID + 10, 112, 0, "1", "T:L", side="B.Cu"),
    conn("L3", MID + 10, 117, 0, "1", "T:L"),
    conn("H1", 120, 5, 0, "1", "T:H", pads=()),
]


@pytest.fixture(scope="module")
def pcb(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return board(tmp_path_factory.mktemp("mirror"), *PARTS)


def table(pcb: Path, *parts: str, **kw) -> dict:
    kw.setdefault("detail", True)
    return mirror_pairs.report_mirror_pairs(pcb, parts=list(parts) or None, **kw)


def one(pcb: Path, *parts: str, **kw) -> dict:
    kw.setdefault("max_offset_mm", 4)
    out = table(pcb, *parts, **kw)
    [row] = out["pairs_off"] + out["pairs_mirrored"]
    return row


@pytest.mark.parametrize(("parts", "along", "across"), [(("F1", "F2"), 0, 2), (("F3", "F4"), -0.5, 0), (("F5", "F6"), 0, -3.5), (("A1", "A2"), 0, 0)])
def test_the_offset_along_and_across_the_axis(pcb: Path, parts: tuple, along: float, across: float) -> None:
    row = one(pcb, *parts)
    assert (row["parts"], row["along_mm"], row["across_mm"], row["rotation"]) == (list(parts), along, across, "mirrored")


@pytest.mark.parametrize(("parts", "kind", "off", "by", "looks"), [
    (("R1", "R2"), "mirrored", 0, "pad_numbers", None), (("R3", "R4"), "turned_180", 180, "pad_numbers", True),
    (("R5", "R6"), "turned", 10, "pad_numbers", False), (("R7", "R8"), "mirrored", 0, "pad_numbers", None),
    (("B1", "B2"), "mirrored", 0, "pad_numbers", None), (("J1", "J2"), "mirrored", 0, "pad_numbers", None),
    (("U1", "U2"), "mirrored", 0, "pad_outlines", None), (("Q1", "Q2"), "turned_180", 180, "pad_outlines", False),
    (("K1", "K2"), "not_measured", None, None, None),
])
def test_the_rotation_against_the_mirrored_one(pcb: Path, parts: tuple, kind: str, off: float, by: str, looks: bool) -> None:
    out = table(pcb, *parts)
    [row] = out["pairs_off"] + out["pairs_mirrored"] + out["rotation_not_measured"]
    assert (row["rotation"], row.get("rotation_off_deg"), row.get("rotation_by"), row.get("pads_look_mirrored")) == (kind, off, by, looks)
    assert bool(out["pairs_mirrored"]) is (kind == "mirrored")
    assert out["coverage_complete"] is (kind != "not_measured")


def test_mirrored_means_that_the_pads_lie_on_the_mirror_image() -> None:
    """The page positions of the pads are the oracle, for both axes, any angle and both ways a two-pad part can be drawn."""
    for axis, pads, angle in itertools.product("xy", (TWO, ((0, -1), (0, 1))), (0, 37, 90, 200)):
        for turn in range(0, 360):
            if turn % 90 and turn not in ((180 - angle) % 360, -angle % 360):
                continue
            a, b = raw_geometry.read_footprints(parse_string(
                "(kicad_pcb (version 20241229) " + conn("A", 0, 0, angle, pads=pads) + conn("B", 0, 0, turn, pads=pads) + ")"))
            image = [(-x, y) if axis == "x" else (x, -y) for x, y in (p.at_mm for p in a.pads)]
            fits = all(math.dist(p, q.at_mm) < 1e-6 for p, q in zip(image, b.pads, strict=True))
            assert (mirror_pairs.rotation_of(a, b, axis)["rotation"] == "mirrored") is fits, (axis, pads, angle, turn)


def test_a_different_value_is_shown_and_an_equal_one_is_not(pcb: Path) -> None:
    assert one(pcb, "R3", "R4")["values"] == ["1k", "2k"] and "values" not in one(pcb, "R1", "R2")


def test_two_equal_candidates_are_named_and_none_is_picked(pcb: Path) -> None:
    out = table(pcb, "C*")
    [row] = out["not_unique"]
    assert row["parts"] == [["C1"], ["C2", "C3"]] and row["equally_good_pairs"] == 2
    assert [c["parts"] for c in row["candidates"]] == [["C1", "C2"], ["C1", "C3"]]
    assert (out["counts"]["pairs"], out["counts"]["parts_not_unique"], out["counts"]["parts_without_partner"]) == (0, 3, 0)
    assert "candidates" not in table(pcb, "C*", detail=False)["not_unique"][0]


def test_the_best_assignment_is_that_of_the_group(pcb: Path) -> None:
    assert sorted(r["parts"] for r in table(pcb, "M*")["pairs_off"]) == [["M1", "M3"], ["M2", "M4"]]


def test_the_assignment_against_every_possible_one() -> None:
    rng = random.Random(629)
    limit = 3.0
    for _ in range(300):
        rows, cols = rng.randint(1, 4), rng.randint(1, 4)
        offsets = {(i, k): float(rng.randint(0, 3)) for i in range(rows) for k in range(cols) if rng.random() < 0.8}
        best, sets = math.inf, []
        for size in range(min(rows, cols) + 1):
            for low in itertools.combinations(range(rows), size):
                for high in itertools.permutations(range(cols), size):
                    pairs = set(zip(low, high, strict=True))
                    if pairs <= offsets.keys():
                        total = sum(offsets[p] for p in pairs) - size * (limit + mirror_pairs.ALONE_EXTRA_MM)
                        sets = [pairs] if total < best - 1e-9 else [*sets, pairs] if total < best + 1e-9 else sets
                        best = min(best, total)
        found: dict = {}
        for low, high in mirror_pairs._groups(offsets):
            found |= mirror_pairs._options({k: d for k, d in offsets.items() if k[0] in low}, low, high, limit)
        assert found.keys() == set().union(*sets)
        assert {p for p, only in found.items() if only} >= set.intersection(*sets)


def test_a_part_on_the_axis_has_no_partner_and_gives_its_distance(pcb: Path) -> None:
    out = table(pcb, "X*")
    assert [(r["part"], r["off_axis_mm"]) for r in out["on_axis"]] == [("X3", 0.4), ("X1", 0.0)]
    assert [(r["part"], r["half"]) for r in out["without_partner"]] == [("X2", "right")]  # its pads end 0.05 mm beside the axis, turned by 90
    assert out["counts"]["on_axis_but_off_its_line"] == 1


def test_a_part_alone_names_what_lies_at_its_mirrored_place(pcb: Path) -> None:
    lone = {r["part"]: r for r in table(pcb, "L*")["without_partner"]}
    assert lone.keys() == {"L1", "L2", "L3"}
    assert lone["L1"]["at_the_mirrored_place"] == ["L2: on the back"] and lone["L1"]["nearest"] == {"part": "L3", "offset_mm": 5.0}
    assert table(pcb, "R1")["without_partner"][0]["at_the_mirrored_place"] == ["R2: not among the parts meant"]


def test_nothing_is_left_out_without_a_word(pcb: Path) -> None:
    out = table(pcb, "H1", "NONE*", "F1", "F2")
    assert out["counts"]["parts_not_compared"] == 1 and out["coverage_complete"] is False
    assert out["incomplete_reasons"] == ["parts 'NONE*' matches no part", "1 part(s) without pads, so no position, not compared: H1"]
    assert table(pcb, "H1")["status"] == table(pcb, "NONE*")["status"] == "incomplete"
    for at in (None, 140.0):
        c = table(pcb, at_mm=at)["counts"]
        assert c["parts_meant"] == len(raw_geometry.read_footprints(write_layer.load(pcb)))
        assert c["parts_meant"] == 2 * c["pairs"] + sum(c[f"parts_{n}"] for n in ("not_unique", "without_partner", "on_axis", "not_compared"))
        assert c["pairs"] == c["pairs_mirrored"] + c["pairs_off"] + c["pairs_rotation_not_measured"]


def test_a_group_too_large_to_assign_is_said(pcb: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mirror_pairs, "MAX_GROUP", 1)
    out = table(pcb, "M*")
    assert out["counts"]["parts_not_compared"] == 4 and out["status"] == "incomplete" and "too close together" in out["incomplete_reasons"][0]


def test_short_by_default_and_the_cut_is_said(pcb: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = table(pcb, detail=False, max_offset_mm=4)
    assert "pairs_mirrored" not in out and out["not_listed"]["pairs_mirrored"] == out["counts"]["pairs_mirrored"] > 0
    assert out["pairs_off"][0]["parts"] == ["F5", "F6"]  # the largest offset first
    monkeypatch.setattr(mirror_pairs, "SHOWN", 2)
    cut = table(pcb, detail=False)
    assert len(cut["pairs_off"]) == 2 and cut["not_listed"]["pairs_off"] == cut["counts"]["pairs_off"] - 2


def test_the_axis_is_the_middle_of_the_outline_or_the_given_line(pcb: Path) -> None:
    assert table(pcb, "R1", "R2")["axis"] == {"line": "x = 148.5000", "from": "the middle of the board outline's box", "halves": ["left", "right"]}
    assert table(pcb, axis="y")["axis"]["line"] == "y = 87.5000"
    row = one(pcb, "R1", "R2", at_mm=149)
    assert (row["across_mm"], row["along_mm"]) == (-1, 0)
    level = one(pcb, "M1", "M2", axis="y", at_mm=81.5)
    assert (level["parts"], level["along_mm"], level["across_mm"], level["rotation"]) == (["M1", "M2"], 0, -1, "mirrored")
    assert table(pcb, "M1", axis="y", at_mm=81.5)["without_partner"][0]["half"] == "top"


def test_the_status_says_what_was_found(pcb: Path) -> None:
    assert table(pcb, "R1", "R2")["status"] == "none_found" and table(pcb, "R3", "R4")["status"] == "findings"


def test_the_position_is_that_of_part_rows(pcb: Path) -> None:
    fps = {f.reference: f for f in raw_geometry.read_footprints(write_layer.load(pcb))}
    assert one(pcb, "A1", "A2")["positions_mm"] == [list(board_tidiness._middle(fps[r])) for r in ("A1", "A2")] == [[140.5, 62.0], [156.5, 62.0]]


@pytest.mark.parametrize("kw", [{"axis": "z"}, {"at_mm": math.nan}, {"at_mm": True}, {"parts": []}, {"parts": "R*"}, {"max_offset_mm": 0}, {"max_offset_mm": 51}])
def test_bad_parameters_are_refused(pcb: Path, kw: dict) -> None:
    assert mirror_pairs.report_mirror_pairs(pcb, **kw)["status"] == "error"


@pytest.mark.asyncio
async def test_the_tool_hands_on_every_argument(pcb: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list = []
    monkeypatch.setattr(mirror_pairs, "report_mirror_pairs", lambda *a: seen.append(a) or {"status": "none_found"})
    mcp = MCPServer("t")
    verification.build(mcp)
    given = {"pcb_path": str(pcb), "axis": "y", "at_mm": 1.0, "parts": ["R*"], "max_offset_mm": 2.0, "detail": True}
    await mcp.call_tool("report_mirror_pairs", given)
    assert seen == [tuple(given.values())]


# --- parts in memory: the axis is x 0 (or y 0) ---


def mem(*nodes: str, axis: str = "x", parts: list[str] | None = None, limit: float = 3.0, detail: bool = True) -> dict:
    root = parse_string("(kicad_pcb (version 20241229) " + " ".join(nodes) + ")")
    values = [board_tidiness._value_of(n) for n in root.children if not n.is_atom and n.name == "footprint"]
    return mirror_pairs._table(raw_geometry.read_footprints(root), values, axis, 0.0, True, parts, limit, detail)


def mem_pair(a: str, b: str, **kw) -> dict:
    out = mem(a, b, **kw)
    [row] = out["pairs_off"] + out["pairs_mirrored"] + out["rotation_not_measured"]
    return row


LONE_PAD = ((0, 0),)
OVAL_2 = ('(pad "2" smd rect', '(pad "2" smd oval')
TRAPEZOID = ('smd rect (at 0 0 0) (size 0.8 0.9)', 'smd trapezoid (at 0 0 0) (size 0.8 0.9) (rect_delta 0 0.3)')
CUSTOM = ('smd rect (at 0 0 0) (size 0.8 0.9)', 'smd custom (at 0 0 0) (size 0.8 0.9) (options (clearance outline) (anchor rect)) '
          '(primitives (gr_poly (pts (xy 0 0) (xy 2 0) (xy 2 1)) (width 0) (fill yes)))')
CHAMFER = ('smd rect (at 0 0 0) (size 0.8 0.9)', 'smd roundrect (at 0 0 0) (size 0.8 0.9) (roundrect_rratio 0) (chamfer_ratio 0.3) (chamfer top_left)')


@pytest.mark.parametrize("shape", [TRAPEZOID, CUSTOM, CHAMFER])
def test_a_pad_its_rectangle_does_not_settle_is_not_measured(shape: tuple) -> None:
    parts = [conn(r, x, 0, pads=LONE_PAD).replace(*shape) for r, x in (("A", -10), ("B", 10))]
    assert all(shape[1] in p for p in parts)
    out = mem(*parts, limit=9)
    [row] = out["rotation_not_measured"] + out["pairs_off"]
    assert row["rotation"] == "not_measured" and "outline" in row["rotation_why"]


def test_pads_of_two_shapes_do_not_look_mirrored_when_turned_round() -> None:
    row = mem_pair(*(conn(r, x, 0).replace(*OVAL_2) for r, x in (("A", -10), ("B", 10))))
    assert (row["rotation"], row["pads_look_mirrored"]) == ("turned_180", False)


def test_pads_of_two_sizes_do_not_look_mirrored_when_turned_round() -> None:
    small = ('(pad "2" smd rect (at 1 0 0) (size 0.8 0.9)', '(pad "2" smd rect (at 1 0 0) (size 0.8 0.5)')
    row = mem_pair(*(conn(r, x, 0).replace(*small) for r, x in (("A", -10), ("B", 10))))
    assert (row["rotation"], row["pads_look_mirrored"]) == ("turned_180", False)


def test_two_resistors_with_pin_1_on_the_left_depend_on_the_axis() -> None:
    assert mem_pair(conn("A", -10, 0), conn("B", 10, 0))["rotation"] == "turned_180"
    assert mem_pair(conn("A", 0, -10), conn("B", 0, 10), axis="y")["rotation"] == "mirrored"


def test_a_rotation_not_measured_is_incomplete_and_not_off() -> None:
    out = mem(conn("K1", -10, 0, pads=BENT), conn("K2", 7, 0, pads=BENT))
    c = out["counts"]
    assert (out["status"], c["pairs_off"], c["pairs_rotation_not_measured"], c["pairs_mirrored"]) == ("incomplete", 0, 1, 0)
    assert out["rotation_not_measured"][0]["parts"] == ["K1", "K2"] and "1 pair(s)" in out["incomplete_reasons"][0]


@pytest.mark.parametrize("shape", ["circle", "oval", "roundrect"])
def test_one_round_pad_is_right_at_any_angle(shape: str) -> None:
    ratio = " (roundrect_rratio 0.5)" if shape == "roundrect" else ""
    out = mem(*(conn(r, x, 0, a, pads=LONE_PAD).replace("smd rect", f"smd {shape}").replace("(size 0.8 0.9)", f"(size 0.9 0.9){ratio}")
                for r, x, a in (("A", -10, 0), ("B", 10, 33))))
    assert out["status"] == "none_found" and out["pairs_mirrored"][0]["rotation"] == "any"


def test_the_pads_must_fit_and_a_small_turn_counts() -> None:
    assert mem_pair(conn("A", -10, 0), conn("B", 10, 0, 180, pads=((-1.1, 0), (1.1, 0))))["rotation"] == "not_measured"
    row = mem_pair(conn("A", -10, 0), conn("B", 10, 0, 184))
    assert (row["rotation"], row["rotation_off_deg"]) == ("turned", 4)
    assert mem_pair(conn("A", -10, 0), conn("B", 10, 0, 176))["rotation_off_deg"] == -4


def test_round_pads_reach_as_far_as_their_copper() -> None:
    """A round pad of 2 mm whose centre is 1.2 mm beside the axis ends 0.2 mm before it, also in a part turned by 45."""
    part = conn("A", -1.2, 0, 45, pads=LONE_PAD).replace("smd rect", "smd circle").replace("(size 0.8 0.9)", "(size 2 2)")
    assert mem(part)["counts"]["parts_on_axis"] == 0
    assert mem(part.replace("(at -1.2 0 45)", "(at -0.9 0 45)"))["on_axis"][0]["off_axis_mm"] == -0.9


def test_each_kind_of_finding_alone_makes_findings() -> None:
    assert mem(conn("A", -10, 0), conn("B", 10, 1), conn("C", 10, -1))["status"] == "findings"
    assert mem(conn("A", -10, 0))["status"] == "findings"
    assert mem(conn("A", 0.2, 0))["status"] == "findings"
    assert mem(conn("A", 0, 0))["status"] == "none_found"
    moved = mem(conn("A", -10, 0), conn("B", 10, 0.002, 180))
    assert (moved["status"], moved["counts"]["of_them_moved"], moved["counts"]["of_them_turned_180"]) == ("findings", 1, 0)
    assert mem(conn("A", -10, 0), conn("B", 10, 0))["counts"]["of_them_turned_180"] == 1
    empty = mem()
    assert empty["status"] == "nothing_checked" and empty["coverage_complete"] is False


def test_a_part_without_a_library_id_is_named_not_paired() -> None:
    out = mem(conn("A", -10, 0, lib=""), conn("B", 10, 0, 180, lib=""))
    assert out["counts"]["parts_not_compared"] == 2 and out["counts"]["pairs"] == 0
    assert out["incomplete_reasons"] == ["2 part(s) without a library id, not compared: A, B"]


def test_a_reference_with_brackets_is_found_by_its_name() -> None:
    assert mem(conn("R[1]", -10, 0), conn("R1", 10, 0, 180), parts=["R[1]"])["counts"]["parts_meant"] == 2


def test_a_lone_part_names_the_nearest_and_whose_partner_it_is() -> None:
    out = mem(conn("A", -10, 0), conn("B", 10, 0, 180), conn("C", -10, 2), conn("D", 10, 20, side="B.Cu"))
    lone = {r["part"]: r for r in out["without_partner"]}
    assert lone["C"]["nearest"] == {"part": "B", "offset_mm": 2, "partner_of": "A"} and "at_the_mirrored_place" not in lone["C"]
    [row] = mem(conn("A", -3, 0), conn("X", 0, 0))["without_partner"]
    assert row["nearest"] == {"part": "X", "offset_mm": 3, "on_axis": True}


def test_as_good_means_within_a_thousandth_and_the_limit_is_still_a_pair() -> None:
    assert mirror_pairs._options({(0, 0): 1.0, (0, 1): 1.0005}, [0], [0, 1], 3.0).keys() == {(0, 0), (0, 1)}
    assert mirror_pairs._options({(0, 0): 1.0, (0, 1): 1.002}, [0], [0, 1], 3.0) == {(0, 0): True}
    at_limit = {(0, 0): 3.0, (1, 0): 1.0, (1, 1): 1.0, (1, 2): 0.5}
    assert mirror_pairs._options(at_limit, [0, 1], [0, 1, 2], 3.0) == {(0, 0): True, (1, 2): True}


def test_an_outline_read_in_part_gives_no_axis(pcb: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(raw_geometry, "read_board_outline", lambda _root: raw_geometry.BoardOutline((), (0, 0, 10, 10), ("an arc",)))
    out = table(pcb)
    assert out["status"] == "error" and "an arc" in out["reason"] and "give at_mm" in out["reason"]
    assert table(pcb, at_mm=1)["status"] != "error"


def raw(ref: str, x: float, angle: float, *pads: str) -> str:
    """A part of pads given as "shape x size extra-tokens", each at the part's angle."""
    body = " ".join(f'(pad "{n}" smd {p.split(" ", 1)[0]} (at {p.split(" ", 2)[1].replace(",", " ")} {angle}) {p.split(" ", 2)[2]} (layers "F.Cu"))'
                    for n, p in enumerate(pads, 1))
    return f'(footprint "T:P" (layer "F.Cu") (at {x} 0 {angle}) (property "Reference" "{ref}") {body})'


def raw_pair(pads: list[str], angle: float, second: list[str] | None = None) -> dict:
    return mem_pair(raw("A", -10, 0, *pads), raw("B", 10, angle, *(second or pads)), limit=9)


def test_round_pads_of_two_sizes_and_rounded_ones_of_two_ratios_are_told_apart() -> None:
    four = [f"circle {x},0 (size {d} {d})" for x, d in ((-3, 1), (-1, 1), (1, 0.6), (3, 1))]
    ratios = [f"roundrect {x},0 (size 1 1.2) (roundrect_rratio {r})" for x, r in ((-1, 0.1), (1, 0.4))]
    for pads in (four, ratios):
        row = raw_pair(pads, 0)
        assert (row["rotation"], row["pads_look_mirrored"]) == ("turned_180", False)


def test_a_pad_that_differs_per_layer_or_only_the_second_parts_is_not_measured() -> None:
    stack = '(padstack (mode front_inner_back) (layer "B.Cu" (shape rect) (size 3 1)))'
    assert raw_pair([f"rect 0,0 (size 1 1) {stack}"], 90)["rotation"] == "not_measured"
    plain = "roundrect 0,0 (size 1 1) (roundrect_rratio 0.2)"
    assert raw_pair([plain], 0)["rotation"] == "mirrored"
    assert raw_pair([plain], 0, [plain + " (chamfer_ratio 0.3) (chamfer top_left)"])["rotation"] == "not_measured"


@pytest.mark.parametrize("pad", ["oval 0,0 (size 2 1)", "roundrect 0,0 (size 1 1) (roundrect_rratio 0.25)"])
def test_a_pad_that_is_not_round_has_an_angle(pad: str) -> None:
    row = raw_pair([pad], 45)
    assert (row["rotation"], abs(row["rotation_off_deg"])) == ("turned", 45)


def test_a_round_pad_reaches_to_both_sides_and_from_its_copper() -> None:
    assert mem(raw("A", 0.9, 0, "circle 0,0 (size 2 2)"))["counts"]["parts_on_axis"] == 1
    assert raw_pair(["circle 0,0 (size 1 1) (drill (offset 1 0))"], 0)["rotation"] == "any"


def test_a_slanted_mirror_line_keeps_its_exact_angle() -> None:
    """The copper centres (0, 1) and (3, 0) mirror at an angle that is no whole degree."""
    pads = ["circle 0,1 (size 1 1)", "circle 3,0 (size 1 1)"]
    row = raw_pair(pads, 0)
    assert row["rotation"] == "turned" and row["rotation_off_deg"] == pytest.approx(-143.130, abs=0.001)
    assert raw_pair(pads, 143.1301)["rotation"] == "mirrored"


def test_pads_drawn_a_hair_unevenly_are_still_mirrored() -> None:
    assert raw_pair(["rect -1,0 (size 0.8 0.9)", "rect 1,0.0005 (size 0.8 0.9)"], 180)["rotation"] == "mirrored"
