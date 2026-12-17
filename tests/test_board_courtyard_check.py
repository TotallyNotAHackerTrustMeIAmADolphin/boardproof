"""list_board_courtyard_errors / footprint_courtyard.list_board: a pad outside its courtyard on the board (issue 483)."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import footprint_courtyard as fc
from boardproof import write_layer

from tests.test_courtyard_hull import _tools
from tests.test_courtyard_rewrite import _ref, make_project


def _fp(path: Path, ref: str):
    root = write_layer.load(path)
    return root, next(n for n in root.children if not n.is_atom and n.name == "footprint" and _ref(n) == ref)


def test_board_check_lists_every_copy_and_measures_a_turned_one_in_its_own_frame(tmp_path: Path) -> None:
    board = make_project(tmp_path, ok_too=True)
    before = board.read_bytes()
    _, c2 = _fp(board, "C2")
    assert float(c2.find("at").values[2]) == 90.0  # the copy is turned: its pad angles are board-absolute
    result = fc.list_board(board)
    assert result["status"] == "ok" and result["checked"] == 3
    rows = {r["reference"]: r for r in result["violations"]}
    assert set(rows) == {"C1", "C2"}  # C3 has a good courtyard
    # the turned copy has the same local pads box as the unturned one, not the swapped one
    assert rows["C2"]["pads_box"] == rows["C1"]["pads_box"] == [-2.335, -0.865, 2.335, 0.865]
    assert rows["C2"]["adopted"] is True and rows["C2"]["side"] == "front"
    assert rows["C1"]["uncovered_pads"] == ["1", "2"] and rows["C1"]["proposed_box"][0] <= -2.585
    assert board.read_bytes() == before  # read-only
    assert _tools()["list_board_courtyard_errors"](str(board))["violations"][0]["reference"] == "C1"


def test_a_footprint_outside_the_adopted_library_is_listed_as_not_adopted(tmp_path: Path) -> None:
    board = make_project(tmp_path)
    root, c1 = _fp(board, "C1")
    c1.children[0] = write_layer.string("Capacitor_SMD:C_1206")
    write_layer.save(root, board)
    rows = {r["reference"]: r for r in fc.list_board(board)["violations"]}
    assert rows["C1"]["adopted"] is False and rows["C2"]["adopted"] is True


def test_no_courtyard_is_a_violation_and_a_pad_without_size_is_unmeasured_not_clean(tmp_path: Path) -> None:
    board = make_project(tmp_path)
    root, c1 = _fp(board, "C1")
    for node in fc._crtyd_items(c1):
        c1.children.remove(node)
    _, c2 = None, next(n for n in root.children if not n.is_atom and n.name == "footprint" and _ref(n) == "C2")
    c2.find("pad").children.remove(c2.find("pad").find("size"))
    write_layer.save(root, board)
    result = fc.list_board(board)
    assert result["status"] == "incomplete"
    assert [u["reference"] for u in result["unmeasured"]] == ["C2"]
    assert result["violations"][0]["reference"] == "C1" and result["violations"][0]["courtyard_box"] is None


def test_a_footprint_turned_45_is_measured_in_its_own_frame(tmp_path: Path) -> None:
    """B1: at 90 degrees turn-subtracted and turn-added agree; at 45 they do not, so a flipped sign shows."""
    board = make_project(tmp_path)
    root, c2 = _fp(board, "C2")
    c2.find("at").children[2] = write_layer.number(45.0)
    for pad in c2.find_all("pad"):  # stored board-absolute: 45 is unturned locally
        pad.find("at").children[2] = write_layer.number(45.0)
    write_layer.save(root, board)
    rows = {r["reference"]: r for r in fc.list_board(board)["violations"]}
    assert rows["C2"]["pads_box"] == rows["C1"]["pads_box"]


def test_a_turned_back_side_footprint_is_measured_with_the_turn_taken_off(tmp_path: Path) -> None:
    """F1: KiCad agrees with turn-subtracted on back-side footprints too: no refusal."""
    board = make_project(tmp_path)
    root, c2 = _fp(board, "C2")
    c2.find("layer").children[0] = write_layer.string("B.Cu")
    c2.find("at").children[2] = write_layer.number(45.0)
    for pad in c2.find_all("pad"):
        pad.find("at").children[2] = write_layer.number(45.0)
    write_layer.save(root, board)
    result = fc.list_board(board)
    assert result["status"] == "ok" and result["unmeasured"] == []
    rows = {r["reference"]: r for r in result["violations"]}
    assert rows["C2"]["side"] == "back" and rows["C2"]["pads_box"] == rows["C1"]["pads_box"]


def _scenario(tmp_path: Path, kind: str) -> Path:
    from tests.test_courtyard_hull import c1206

    board = make_project(tmp_path, flipped=kind == "back")
    root, c1 = _fp(board, "C1")
    if kind == "group":
        _, c2 = _fp(board, "C2")
        sx = write_layer.SExp
        root.append(sx.list("group", write_layer.string(""), sx.list("uuid", write_layer.string("11111111-1111-1111-1111-111111111111")),
                            sx.list("members", write_layer.string(str(c2.find("uuid").values[0])))))
        write_layer.save(root, board)
    elif kind == "other_prefix":
        c1.children[0] = write_layer.string("Capacitor_SMD:C_1206")
        write_layer.save(root, board)
    elif kind == "missing_file":
        (board.parent / "lib" / "project_parts.pretty" / "C_1206.kicad_mod").unlink()
    elif kind == "library_encloses":
        c1206(board.parent / "lib" / "project_parts.pretty" / "C_1206.kicad_mod", courtyard=(-2.6, -1.1, 2.6, 1.1))
    return board


@pytest.mark.parametrize("kind", ["baseline", "back", "group", "other_prefix", "missing_file", "library_encloses"])
def test_rewritable_is_what_propose_courtyard_rewrite_does(tmp_path: Path, kind: str) -> None:
    """B2 (rounds 2 and 3): the column is derived from the rewrite tool's own plan, case by case."""
    from boardproof import courtyard_rewrite as cr

    board = _scenario(tmp_path, kind)
    proposed = cr.propose_courtyard_rewrite(board, ["C_1206"], output_dir=tmp_path / "out")["status"] == "proposed"
    assert proposed == (kind == "baseline")
    rows = [r for r in fc.list_board(board)["violations"] if r["footprint"] == "project_parts:C_1206"]
    assert rows
    for row in rows:
        assert row["rewritable"] is proposed, row
        assert (row["rewrite_blocker"] is None) == proposed
    if kind == "group":
        assert all("group" in r["rewrite_blocker"] for r in rows)
    if kind == "other_prefix":
        other = [r for r in fc.list_board(board)["violations"] if r["footprint"] == "Capacitor_SMD:C_1206"]
        assert other and not other[0]["rewritable"] and "adopt" in other[0]["rewrite_blocker"]


def test_a_missing_library_folder_is_the_rewrites_own_refusal(tmp_path: Path) -> None:
    board = make_project(tmp_path)
    rows = fc.list_board(board, library_dir="nowhere")["violations"]
    assert rows and all(not r["rewritable"] and "not in" in r["rewrite_blocker"] for r in rows)


def test_a_plan_that_raises_makes_every_adopted_row_not_rewritable(tmp_path: Path, monkeypatch) -> None:
    from boardproof import courtyard_rewrite as cr

    def boom(*a, **k):
        raise RuntimeError("plan exploded")

    monkeypatch.setattr(cr, "_plan", boom)
    rows = fc.list_board(make_project(tmp_path))["violations"]
    assert rows and all(r["rewritable"] is False and "plan exploded" in r["rewrite_blocker"] for r in rows)


def test_a_plan_that_leaves_a_name_out_is_not_rewritable(tmp_path: Path, monkeypatch) -> None:
    from boardproof import courtyard_rewrite as cr

    monkeypatch.setattr(cr, "_plan", lambda *a, **k: {"rewrite": [], "refused": []})
    rows = fc.list_board(make_project(tmp_path))["violations"]
    assert rows and all(r["rewritable"] is False and r["rewrite_blocker"] for r in rows)


def test_proposed_box_is_what_this_copy_needs_and_the_text_does_not_claim_the_rewrite_sets_it(tmp_path: Path) -> None:
    """Stale copy: the library pads are narrower than the placed copy's, so the rewrite's box differs from this row's."""
    from boardproof import courtyard_rewrite as cr

    board = make_project(tmp_path)
    lib = board.parent / "lib" / "project_parts.pretty" / "C_1206.kicad_mod"
    root = write_layer.load(lib)
    for pad in root.find_all("pad"):
        pad.find("at").children[0] = write_layer.number(float(pad.find("at").values[0]) * 0.8)
    write_layer.save(root, lib)
    row = next(r for r in fc.list_board(board)["violations"] if r["reference"] == "C1")
    plan = cr.propose_courtyard_rewrite(board, ["C_1206"], output_dir=tmp_path / "out")
    assert row["rewritable"] and row["proposed_box"] == [-2.59, -1.12, 2.59, 1.12]  # this copy's pads plus 0.25 mm
    assert plan["rewrite"][0]["courtyard_after"] != row["proposed_box"]
    texts = [_tool_description("list_board_courtyard_errors"), _tool_doc("list_board_courtyard_errors"), fc.list_board.__doc__]
    for text in texts:
        flat = " ".join(text.split())
        assert "box a rewrite would set" not in flat and "rewrite measures the library footprint; its own proposal" not in flat
    assert "this placed copy" in " ".join(texts[0].split()) and "library footprint" in " ".join(texts[0].split())


def _tool_description(name: str) -> str:
    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets import library as library_toolset

    mcp = MCPServer("t")
    library_toolset.build(mcp)
    return next(t.description for t in mcp._tool_manager.list_tools() if t.name == name)  # type: ignore[attr-defined]


def _tool_doc(name: str) -> str:
    return _tools()[name].__doc__ or ""


def test_reference_from_fp_text_and_duplicates_are_reported(tmp_path: Path) -> None:
    """F3: the older format keeps the reference in fp_text (KiCad 10 refuses it in a saved board, so read it off a node)."""
    sx = write_layer.SExp
    old = sx.list("footprint", write_layer.string("L:X"), sx.list("fp_text", write_layer.symbol("reference"), write_layer.string("C7")))
    assert fc._board_reference(old) == "C7"
    board = make_project(tmp_path)
    root, c2 = _fp(board, "C2")
    next(p for p in c2.find_all("property") if p.get_string(0) == "Reference").children[1] = write_layer.string("C1")
    write_layer.save(root, board)
    result = fc.list_board(board)
    assert result["duplicate_references"] == ["C1"]
