"""report_mask_opening_distances: registration for the write-guard test (issue 147 contract, issue 740 tool)."""

TOOL = "report_mask_opening_distances"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it loads the board with write_layer.load, lets kicad-cli plot and refill scratch copies in "
    "TemporaryDirectories and saves nothing in the project (tests/test_mask_opening_distance.py::test_margins_and_the_board_is_only_read)"
)
