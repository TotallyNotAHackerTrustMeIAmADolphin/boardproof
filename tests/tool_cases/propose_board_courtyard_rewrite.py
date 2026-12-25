"""propose_board_courtyard_rewrite: registration for the write-guard test (issue 147 contract, issue 528)."""

TOOL = "propose_board_courtyard_rewrite"
WRITES = False
NOT_WRITING_REASON = "dry run: reads the board and writes nothing to the project (the revision is built only by the confirm)"
