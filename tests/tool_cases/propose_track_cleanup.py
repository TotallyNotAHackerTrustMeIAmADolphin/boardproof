"""propose_track_cleanup: registration for the write-guard test (issue 147 contract, issue 304)."""

TOOL = "propose_track_cleanup"
WRITES = False
NOT_WRITING_REASON = "dry run: reads the board and writes nothing (the revision is built only by the confirm)"
