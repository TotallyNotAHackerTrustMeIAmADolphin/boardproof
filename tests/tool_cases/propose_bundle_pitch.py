"""propose_bundle_pitch: registration for the write-guard test (issue 147 contract, issue 379)."""

TOOL = "propose_bundle_pitch"
WRITES = False
NOT_WRITING_REASON = (
    "dry run: writes only scratch copies in a TemporaryDirectory for its clearance and DRC proof; the board is never "
    "written (the revision is built only by confirm_track_edit)"
)
