"""propose_staged_freerouting: registration for the write-guard test (issue 525)."""

TOOL = "propose_staged_freerouting"
WRITES = False
NOT_WRITING_REASON = (
    "dry run: writes only scratch copies in a TemporaryDirectory; "
    "the source board is never written (the revision is built only by confirm_staged_freerouting)"
)
