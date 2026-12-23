"""propose_jog_straightening: registration for the write-guard test (issue 147 contract, issue 487)."""

TOOL = "propose_jog_straightening"
WRITES = False
NOT_WRITING_REASON = (
    "dry run: writes only scratch copies in a TemporaryDirectory for its clearance and DRC proof; the board is never "
    "written (the revision is built only by confirm_jog_straightening)"
)
