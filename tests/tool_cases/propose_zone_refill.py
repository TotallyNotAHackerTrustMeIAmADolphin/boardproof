"""propose_zone_refill: registration for the write-guard test (issue 147 contract, issue 384)."""

TOOL = "propose_zone_refill"
WRITES = False
NOT_WRITING_REASON = "dry run: reads the board and writes nothing (the revision is built only by the confirm)"
