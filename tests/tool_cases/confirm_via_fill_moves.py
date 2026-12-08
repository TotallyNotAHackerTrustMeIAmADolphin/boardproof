"""confirm_via_fill_moves: registration for the write-guard test (issue 147 contract, issue 411)."""

TOOL = "confirm_via_fill_moves"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import via_fill_move
        from tests.test_dangling_via_move import _outside

        board = _outside(tmp_path, locked=False)
        found = via_fill_move.propose_via_fill_moves(board, output_dir=tmp_path / "out")
        assert found["status"] == "proposed", found
        return h.Scenario(board, lambda: via_fill_move.confirm_via_fill_moves(board, found["revision_token"]))

    return make
