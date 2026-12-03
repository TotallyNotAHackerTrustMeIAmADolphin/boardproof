"""propose_library_footprint_update: registration for the write-guard test (issue 147 contract, issue 292)."""

TOOL = "propose_library_footprint_update"
WRITES = False
NOT_WRITING_REASON = "dry run: edits an in-memory parse of the board and writes nothing (the revision is built only by the confirm)"
