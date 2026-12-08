"""propose_via_reduction: registration for the write-guard test (issue 147 contract, issue 414)."""

TOOL = "propose_via_reduction"
WRITES = False
NOT_WRITING_REASON = "dry run: routes and grades scratch copies in a temporary directory; the caller's board is only read (the revision is built only by the confirm)"
