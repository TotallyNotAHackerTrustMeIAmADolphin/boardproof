"""list_board_courtyard_errors: registration for the write-guard test (issue 147 contract, issue 483)."""

TOOL = "list_board_courtyard_errors"
WRITES = False
NOT_WRITING_REASON = "read-only: it loads the board with write_layer.load and saves nothing (tests/test_board_courtyard_check.py::test_board_check_lists_every_copy_and_measures_a_turned_one_in_its_own_frame)"
