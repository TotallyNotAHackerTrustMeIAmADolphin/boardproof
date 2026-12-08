"""propose_via_fill_moves: registration for the write-guard test (issue 147 contract, issue 411)."""

TOOL = "propose_via_fill_moves"
WRITES = False
NOT_WRITING_REASON = "dry run: reads the board's raw tokens and stored fill and writes nothing (the revision is built only by the confirm)"
