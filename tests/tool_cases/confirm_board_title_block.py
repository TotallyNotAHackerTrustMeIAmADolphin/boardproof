"""confirm_board_title_block: registration for the write-guard test (issue 147 contract, issue 722)."""

TOOL = "confirm_board_title_block"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import board_title_block
        from tests.test_board_texts import _board, _out, _silk

        board = _board(tmp_path, [_silk("a", 140, 80)])
        found = board_title_block.propose_board_title_block(board, {"rev": "1"}, output_dir=_out(board))
        assert found["status"] == "proposed", found
        return h.Scenario(board, lambda: board_title_block.confirm_board_title_block(board, found["revision_token"]))

    return make
