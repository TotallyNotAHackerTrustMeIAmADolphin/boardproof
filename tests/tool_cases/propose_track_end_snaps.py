"""propose_track_end_snaps: registration for the write-guard test (issue 147 contract, issue 486)."""

TOOL = "propose_track_end_snaps"
WRITES = False
NOT_WRITING_REASON = (
    "dry run: writes only scratch copies in a TemporaryDirectory for its clearance and DRC proof; the board is never "
    "written (the revision is built only by confirm_track_end_snaps)"
)
