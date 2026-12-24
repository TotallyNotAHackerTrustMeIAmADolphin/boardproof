"""list_board_courtyard_errors / footprint_courtyard.list_board: a pad outside its courtyard on the board (issue 483)."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import footprint_courtyard as fc
from boardproof import write_layer

from tests.test_courtyard_rewrite import _ref, make_project


def _fp(path: Path, ref: str):
    root = write_layer.load(path)
    return root, next(n for n in root.children if not n.is_atom and n.name == "footprint" and _ref(n) == ref)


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


@pytest.mark.parametrize("kind", ["missing_file"])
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
