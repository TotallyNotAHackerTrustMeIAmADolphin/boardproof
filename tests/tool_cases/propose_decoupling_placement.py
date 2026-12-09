"""propose_decoupling_placement: registration for the write-guard test (issue 147 contract, issue 27)."""

TOOL = "propose_decoupling_placement"
WRITES = False
NOT_WRITING_REASON = "dry run: the placer and the grading run on copies inside a TemporaryDirectory; the board is only read"
