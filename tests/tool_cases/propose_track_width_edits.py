"""propose_track_width_edits: registration for the write-guard test (issue 147 contract, issue 668)."""

TOOL = "propose_track_width_edits"
WRITES = False
NOT_WRITING_REASON = (
    "dry run: writes only scratch copies in a TemporaryDirectory for KiCad's refills and DRC runs; the board is never written "
    "(the revision is built only by confirm_track_edit)"
)
