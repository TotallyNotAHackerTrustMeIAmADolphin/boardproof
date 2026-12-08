"""find_copper_shorts: registration for the write-guard test (issue 147 contract, issue 409)."""

TOOL = "find_copper_shorts"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it loads the board with write_layer.load and reads raw segment, arc, via and pad tokens; it saves "
    "nothing (tests/test_copper_shorts.py::test_the_board_is_not_changed)"
)
