"""propose_track_window_clear: registration for the write-guard test (issue 147 contract, issue 298)."""

TOOL = "propose_track_window_clear"
WRITES = False
NOT_WRITING_REASON = "dry run: reads the board and writes nothing (the revision is built only by confirm_track_edit)"
