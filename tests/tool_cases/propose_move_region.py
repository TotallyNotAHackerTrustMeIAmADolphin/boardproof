"""propose_move_region: registration for the write-guard test (issue 147 contract, issue 509 tool)."""

TOOL = "propose_move_region"
WRITES = False
NOT_WRITING_REASON = "dry run: reads the sheets and writes nothing (the move is written only by the confirm)"
