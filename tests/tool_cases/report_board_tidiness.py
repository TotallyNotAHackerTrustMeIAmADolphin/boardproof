"""report_board_tidiness: registration for the write-guard test (issue 147 contract, issue 519)."""

TOOL = "report_board_tidiness"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it loads the board with write_layer.load, calls the read-only finders and runs a kicad-cli DRC that never "
    "saves the board; it saves nothing (tests/test_board_tidiness.py::test_the_board_is_not_changed)"
)
WORDING_ALLOWED = {
    "coverage_complete": "an output field name of the tidiness summary; the text says incomplete is never none_found",
}
