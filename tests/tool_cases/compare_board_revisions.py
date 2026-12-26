"""compare_board_revisions: registration for the write-guard test (issue 147 contract, issue 739)."""

TOOL = "compare_board_revisions"
WRITES = False
NOT_WRITING_REASON = "read-only: it loads both boards with write_layer.load and compares raw S-expressions in memory; it calls no program and saves nothing"
