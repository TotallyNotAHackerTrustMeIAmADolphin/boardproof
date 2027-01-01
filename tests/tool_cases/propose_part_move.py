"""propose_part_move: registration for the write-guard test (issue 147 contract, issue 933)."""

TOOL = "propose_part_move"
WRITES = False
NOT_WRITING_REASON = (
    "dry run: runs the moves and the new copper on a scratch copy in a TemporaryDirectory; the board is never written "
    "(the revision is built only by confirm_part_move)"
)
