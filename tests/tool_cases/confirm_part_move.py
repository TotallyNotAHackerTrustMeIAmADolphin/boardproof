"""confirm_part_move: registration for the write-guard test (issue 147 contract, issue 933)."""

TOOL = "confirm_part_move"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import part_move
        from tests import test_part_move_933 as t

        board = t._build(tmp_path / "p" / "b.kicad_pcb", *t.OLD)
        tools = t.routing_tools()
        found = tools["propose_part_move"](str(board), t.TURN, t.REDRAWN, output_dir=str(tmp_path / "out"))
        assert found["revision_token"], found
        return h.Scenario(board, lambda: part_move.confirm_part_move(board, found["revision_token"]))

    return make
