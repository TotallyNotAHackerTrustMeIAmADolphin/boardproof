"""Issue 573: the tools that compute where a footprint goes leave test points where they are and name them, the
rotation score and the external placer do not weigh their nets, and the collision checks still count them."""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.schema import PCB
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import part_rotation_score, placement_anchor, raw_geometry, write_layer
from boardproof.routers import kicad_placer_tools
from boardproof.toolsets import placement, verification
from tests.test_passive_distance import fp, pad


def two(ref: str, x: float, y: float, a: str, b: str) -> str:
    return fp(ref, x, y, pad("1", 0, 0, a), pad("2", 1, 0, b))


def tp(ref: str, x: float, y: float, net: str = "A", library: str = "T:pad") -> str:
    return fp(ref, x, y, pad("1", 0, 0, net)).replace(f'"T:{ref or "none"}"', f'"{library}"')


# R1 and R2 are parts; TP1 is one by its reference, X1 only by its library id; TPX1 is none.
def parts() -> list[str]:
    return [two("R1", 110, 110, "A", "B"), two("R2", 131, 117, "B", "C"), tp("TP1", 153, 141),
            tp("X1", 167, 123, "C", "TestPoint:TestPoint_Pad"), two("TPX1", 121, 133, "C", "D")]


POINTS = ["TP1", "X1"]


def board(tmp_path: Path, *nodes: str) -> str:
    path = tmp_path / "b.kicad_pcb"
    write_layer.save_pcb(PCB.create(width=100.0, height=100.0), path)
    root = write_layer.load(path)
    for text in nodes or parts():
        root.append(parse_string(text))
    write_layer.save(root, path)
    return str(path)


def poses(path: str) -> dict:
    return {p.reference: (p.at, p.angle) for p in placement_anchor.read_parts(write_layer.load(Path(path)))}


def tools(module=placement) -> dict:
    mcp = MCPServer("t")
    module.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def left_out(result: dict) -> list[str]:
    field = result["test_points_left_out"]
    assert "propose_testpoint_placement" in field["reason"] and "place_footprints" in field["reason"], field
    return field["references"]


ARRANGE = [("align_footprints", {"axis": "y", "edge": "min"}), ("distribute_footprints", {"axis": "x"}),
           ("snap_footprints_to_grid", {"grid_mm": 7.0}), ("pack_footprints_densely", {"acknowledge_unreadable_rules": True})]


@pytest.mark.parametrize(("name", "kw"), ARRANGE)
def test_an_arranging_tool_moves_the_parts_and_leaves_the_named_test_points(tmp_path, name, kw):
    path = board(tmp_path)
    before = poses(path)
    result = tools()[name](path, ["TP1", "R1", "R2", "X1", "TPX1"], **kw)
    assert left_out(result) == POINTS, result
    after = poses(path)
    assert [after[r] for r in POINTS] == [before[r] for r in POINTS], result
    moved = {m["reference"] for m in result["moved"]}
    assert moved == {"R1", "R2", "TPX1"}, result


@pytest.mark.parametrize(("name", "kw", "refs"), [
    ("align_footprints", {"axis": "y", "edge": "min"}, ["TP1", "R1"]),
    ("distribute_footprints", {"axis": "x"}, ["R1", "TP1", "R2"]),
    ("snap_footprints_to_grid", {"grid_mm": 7.0}, ["TP1", "X1"]),
    ("pack_footprints_densely", {}, ["TP1", "R1"]),
    ("propose_autoplacement", {}, ["TP1", "X1"]),
])
def test_a_call_that_has_too_few_parts_besides_test_points_says_why(tmp_path, name, kw, refs):
    path = board(tmp_path)
    before = Path(path).read_bytes()
    result = tools()[name](path, refs=refs, **kw)
    assert result["status"] == "error" and result["code"] == "test_points_left_out", result
    assert left_out(result) == [r for r in refs if r in POINTS] and "TP1" in result["reason"], result
    assert Path(path).read_bytes() == before


def test_snapping_a_part_onto_a_test_point_lists_the_collision(tmp_path):
    path = board(tmp_path, two("R1", 111, 111, "A", "B"), tp("TP1", 110, 110))
    result = tools()["snap_footprints_to_grid"](path, ["R1"], grid_mm=10.0, anchor="absolute")
    assert poses(path)["R1"][0] == (110, 110)
    assert [c["between"] for c in result["collisions"]] == [["R1", "TP1"]], result


def test_a_reference_shared_by_a_test_point_and_a_part_is_not_left_out(tmp_path):
    path = board(tmp_path, two("R1", 110, 110, "A", "B"), tp("X1", 130, 130, library="TestPoint:TestPoint_Pad"), two("X1", 150, 140, "B", "C"))
    result = tools()["align_footprints"](path, ["R1", "X1"], axis="y", edge="min")
    assert result["code"] == "ambiguous_reference" and "test_points_left_out" not in result, result


@pytest.mark.parametrize("refs", [None, ["R1", "TP1", "R2", "X1", "TPX1"]])
def test_autoplacement_does_not_propose_a_test_point(tmp_path, refs):
    path = board(tmp_path)
    fns = tools()
    result = fns["propose_autoplacement"](path, refs=refs)
    assert result["status"] == "pending_confirmation", result
    assert left_out(result) == POINTS and set(result["proposed_positions"]) == {"R1", "R2", "TPX1"}
    before = poses(path)
    assert fns["confirm_autoplacement"](result["revision_token"])["status"] == "confirmed"
    assert [poses(path)[r] for r in POINTS] == [before[r] for r in POINTS]


def test_the_placer_gets_the_test_points_locked_and_netless_and_cannot_move_them(tmp_path, monkeypatch):
    path = board(tmp_path)
    original = Path(path).read_bytes()
    seen: dict = {}

    def run(trial, run_dir, refs, **kw):
        root = write_layer.load(trial)
        for node in root.children:
            if not node.is_atom and node.name == "footprint":
                pads = [c for c in node.children if not c.is_atom and c.name == "pad"]
                seen[raw_geometry.reference_of(node)] = (placement_anchor.is_locked(node), sum(p.find("net") is not None for p in pads))
        run_dir.mkdir(parents=True)
        out = run_dir / "placed.kicad_pcb"
        for part in placement_anchor.read_parts(root):
            if part.reference in ("TP1", "R1"):  # a placer that moves a held test point too
                placement_anchor._set_at(part.node, part.at[0] + 3, part.at[1])
        write_layer.save(root, out)
        return {"output_pcb": str(out), "report": {}}

    monkeypatch.setattr(kicad_placer_tools, "placer_problem", lambda: None)
    monkeypatch.setattr(kicad_placer_tools, "run_place_simple", run)
    result = tools()["propose_placement_optimization"](path)
    assert seen == {"R1": (False, 2), "R2": (False, 2), "TPX1": (False, 2), "TP1": (True, 0), "X1": (True, 0)}
    assert result["status"] == "pending_confirmation", result
    assert set(result["proposed_positions"]) == {"R1"} and left_out(result) == POINTS
    assert Path(path).read_bytes() == original


def test_the_placer_is_not_run_on_test_points_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(kicad_placer_tools, "placer_problem", lambda: None)
    monkeypatch.setattr(kicad_placer_tools, "run_place_simple", lambda *a, **k: pytest.fail("the placer ran"))
    result = tools()["propose_placement_optimization"](board(tmp_path, tp("TP1", 110, 110)))
    assert result["code"] == "test_points_left_out" and left_out(result) == ["TP1"], result


def test_the_rotation_score_does_not_weigh_a_test_point(tmp_path):
    nodes = [fp("U1", 110, 110, pad("1", 0, 0, "A")), fp("J1", 120, 110, pad("1", 0, 0, "A")), tp("TP1", 190, 140)]
    report = part_rotation_score.score_part_rotations(board(tmp_path, *nodes), parts=["U1"])
    assert report["status"] == "scored" and left_out_of_score(report) == ["TP1"], report
    current = report["parts"][0]["current"]
    assert (current["connections"], current["length_mm"]) == (1, 10.0), report


def left_out_of_score(report: dict) -> list[str]:
    field = report["test_points_left_out"]
    assert "weighed" in field["reason"] and "propose_testpoint_placement" in field["reason"], field
    return field["references"]


def test_a_test_point_named_for_the_rotation_score_gets_the_reason(tmp_path):
    report = part_rotation_score.score_part_rotations(board(tmp_path), parts=["TP1"])
    assert report["status"] == "incomplete" and report["parts"] == [], report
    assert left_out_of_score(report) == POINTS and report["unknown_names"]["parts"] == []


def test_the_collision_check_still_counts_a_test_point(tmp_path):
    path = board(tmp_path, two("R1", 110, 110, "A", "B"), tp("TP1", 110, 110))
    result = tools(verification)["pcb_check_collisions"](path)
    assert result["collision_count"] > 0 and "TP1" in str(result["collisions"]), result


LIB = "TestPoint:TestPoint_Pad"


def test_snap_refuses_a_shared_reference_whose_first_footprint_is_a_test_point(tmp_path):
    path = board(tmp_path, tp("X1", 133, 133, library=LIB), two("X1", 150, 140, "B", "C"))
    before = Path(path).read_bytes()
    result = tools()["snap_footprints_to_grid"](path, ["X1"], grid_mm=7.0)
    assert result["status"] == "error" and result["code"] == "ambiguous_reference" and "test point" in result["reason"], result
    assert Path(path).read_bytes() == before


def test_snap_moves_the_first_footprint_when_that_is_the_part(tmp_path):
    path = board(tmp_path, two("X1", 150, 140, "B", "C"), tp("X1", 133, 133, library=LIB))
    result = tools()["snap_footprints_to_grid"](path, ["X1"], grid_mm=7.0)
    assert result["status"] == "ok" and [m["reference"] for m in result["moved"]] == ["X1"], result


def test_the_placer_holds_and_names_a_test_point_without_a_reference(tmp_path, monkeypatch):
    path = board(tmp_path, two("R1", 110, 110, "A", "B"), tp("", 140, 130, library=LIB))

    def run(trial, run_dir, refs, **kw):
        root = write_layer.load(trial)
        run_dir.mkdir(parents=True)
        for part in placement_anchor.read_parts(root):
            assert part.reference or placement_anchor.is_locked(part.node)
            placement_anchor._set_at(part.node, part.at[0] + 3, part.at[1])
        out = run_dir / "placed.kicad_pcb"
        write_layer.save(root, out)
        return {"output_pcb": str(out), "report": {}}

    monkeypatch.setattr(kicad_placer_tools, "placer_problem", lambda: None)
    monkeypatch.setattr(kicad_placer_tools, "run_place_simple", run)
    result = tools()["propose_placement_optimization"](path)
    assert result["status"] == "pending_confirmation" and set(result["proposed_positions"]) == {"R1"}, result
    assert len(left_out(result)) == 1 and left_out(result)[0], result


def test_autoplacement_names_a_test_point_without_a_reference(tmp_path):
    path = board(tmp_path, two("R1", 110, 110, "A", "B"), tp("", 140, 130, library=LIB))
    result = tools()["propose_autoplacement"](path)
    assert set(result["proposed_positions"]) == {"R1"} and len(left_out(result)) == 1, result


def test_a_plane_net_that_only_test_points_carry_is_known(tmp_path):
    nodes = [fp("U1", 110, 110, pad("1", 0, 0, "A")), fp("J1", 120, 110, pad("1", 0, 0, "A")), tp("TP1", 190, 140, "VT")]
    report = part_rotation_score.score_part_rotations(board(tmp_path, *nodes), parts=["U1", "TP1"], plane_nets=["VT"])
    assert report["status"] == "scored" and report["unknown_names"]["plane_nets"] == [], report
    assert report["not_scored"] == {} and left_out_of_score(report) == ["TP1"], report


def test_the_rotation_score_names_a_shared_test_point_reference_by_uuid(tmp_path):
    nodes = [fp("U1", 110, 110, pad("1", 0, 0, "A")), fp("X1", 120, 110, pad("1", 0, 0, "A")),
             tp("X1", 190, 140, library=LIB)]
    named = left_out_of_score(part_rotation_score.score_part_rotations(board(tmp_path, *nodes), parts=["U1"]))
    assert len(named) == 1 and named != ["X1"], named


@pytest.mark.parametrize(("name", "kw", "code"), [
    ("pack_footprints_densely", {}, "locked_footprint"),
    ("propose_autoplacement", {}, "all_locked"),
    ("propose_autoplacement", {"edge_clearance_mm": 0.0, "spacing_mm": 500.0}, "does_not_fit"),
])
def test_a_refusal_for_another_reason_still_names_the_test_points(tmp_path, name, kw, code):
    path = board(tmp_path)
    if code != "does_not_fit":
        tools()["lock_footprints"](path, ["R1", "R2"])
    result = tools()[name](path, refs=["R1", "R2", "TP1"], **kw)
    assert result["code"] == code and left_out(result) == ["TP1"], result


def test_autoplacement_names_an_unnumbered_test_point_beside_an_unnumbered_part(tmp_path):
    path = board(tmp_path, two("R1", 110, 110, "A", "B"), two("", 125, 120, "A", "B"), tp("", 140, 130, library=LIB))
    result = tools()["propose_autoplacement"](path)
    assert set(result["proposed_positions"]) == {"R1"} and len(left_out(result)) == 1, result


def test_a_plane_net_name_of_unconnected_pads_stays_unknown(tmp_path):
    name = "unconnected-(U1-Pad2)"
    nodes = [fp("U1", 110, 110, pad("1", 0, 0, "A"), pad("2", 0, 2, name)), fp("J1", 120, 110, pad("1", 0, 0, "A"))]
    report = part_rotation_score.score_part_rotations(board(tmp_path, *nodes), parts=["U1"], plane_nets=[name])
    assert report["unknown_names"]["plane_nets"] == [name], report
