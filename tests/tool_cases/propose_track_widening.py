"""propose_track_widening: registration for the write-guard test (issue 147 contract, issue 295)."""

TOOL = "propose_track_widening"
WRITES = False
NOT_WRITING_REASON = "dry run: checks candidate widths on a scratch copy outside the project and writes nothing (the revision is built only by confirm_track_widening)"
