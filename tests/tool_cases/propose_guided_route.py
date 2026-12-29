"""propose_guided_route: registration for the write-guard test (issue 147 contract, issue 489)."""

TOOL = "propose_guided_route"
WRITES = False
NOT_WRITING_REASON = (
    "dry run: writes only scratch copies in a TemporaryDirectory for its read-back, clearance and DRC proof; "
    "the board is never written (the revision is built only by confirm_guided_route)"
)
