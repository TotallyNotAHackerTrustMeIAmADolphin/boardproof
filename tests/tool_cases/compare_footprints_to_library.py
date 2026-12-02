"""compare_footprints_to_library: registration for the write-guard test (issue 147 contract, issue 274 tool)."""

TOOL = "compare_footprints_to_library"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it loads the board and each library footprint with write_layer.load and compares raw tokens; it saves nothing "
    "(tests/test_footprint_library_diff.py::test_the_board_and_the_library_are_not_changed)"
)
