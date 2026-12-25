"""confirm_board_texts: registration for the write-guard test (issue 147 contract, issue 694)."""

TOOL = "confirm_board_texts"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import board_texts
        from tests.test_board_texts import _board, _out, _silk

        board = _board(tmp_path, [_silk("a", 140, 80)])
        found = board_texts.propose_board_texts(board, [{"action": "add", "text": "X", "x": 150, "y": 90, "layer": "F.SilkS"}], _out(board))
        assert found["status"] == "proposed", found
        return h.Scenario(board, lambda: board_texts.confirm_board_texts(board, found["revision_token"]))

    return make
