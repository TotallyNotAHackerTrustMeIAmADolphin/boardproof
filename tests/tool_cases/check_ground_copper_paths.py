"""check_ground_copper_paths: registration for the write-guard test (issue 147 contract, issue 283 tool)."""

TOOL = "check_ground_copper_paths"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it loads the board with write_layer.load and reads raw pad, track, via and zone tokens; it saves nothing and "
    "opens no scratch copy (tests/test_copper_path_check.py::test_the_board_is_not_changed)"
)
