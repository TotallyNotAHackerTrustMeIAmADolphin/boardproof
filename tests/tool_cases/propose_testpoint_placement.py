"""propose_testpoint_placement: registration for the write-guard test (issue 147 contract, issue 522)."""

TOOL = "propose_testpoint_placement"
WRITES = False
NOT_WRITING_REASON = "dry run: reads the board and writes nothing (the revision is built only by the confirm)"
