"""propose_via_edits: registration for the write-guard test (issue 147 contract, issue 639)."""

TOOL = "propose_via_edits"
WRITES = False
NOT_WRITING_REASON = (
    "dry run: writes only scratch copies in a TemporaryDirectory for its two DRC runs; the board is never written "
    "(the revision is built only by confirm_track_edit)"
)
