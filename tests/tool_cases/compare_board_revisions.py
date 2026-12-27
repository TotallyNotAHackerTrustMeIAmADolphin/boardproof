"""compare_board_revisions: registration for the write-guard test (issue 147 contract, issue 739)."""

TOOL = "compare_board_revisions"
WRITES = False
NOT_WRITING_REASON = "read-only: it loads both boards with write_layer.load and compares raw S-expressions in memory; it calls no program and saves nothing"
WORDING_ALLOWED = {
    "coverage_complete": "an output field name of the revision comparison; the text says to read it with the status and that incomplete is never none_found",
}
