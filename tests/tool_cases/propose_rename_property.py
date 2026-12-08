"""propose_rename_property: registration for the write-guard test (issue 147 contract, issue 407 tool)."""

TOOL = "propose_rename_property"
WRITES = False
NOT_WRITING_REASON = "dry run: reads the sheets and writes nothing (the rename is written only by the confirm)"
