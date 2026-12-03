"""find_alignment_offsets: registration for the write-guard test (issue 147 contract, issue 307)."""

TOOL = "find_alignment_offsets"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it loads the board with write_layer.load and reads raw via, segment and test-point pad tokens; it saves "
    "nothing (tests/test_alignment_offsets.py::test_the_board_is_not_changed)"
)
WORDING_ALLOWED = {
    "coverage_complete": "an output field name of the alignment check; the text says to read it with the status and that incomplete is never none_found",
}
