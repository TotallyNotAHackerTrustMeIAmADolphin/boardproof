"""report_sense_pairs: registration for the write-guard test (issue 147 contract, issue 309)."""

TOOL = "report_sense_pairs"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it loads the board with write_layer.load and reads raw segment, arc and via tokens; it saves nothing "
    "(tests/test_sense_pairs.py::test_the_board_is_not_changed)"
)
WORDING_ALLOWED = {
    "coverage_complete": "an output field name of the sense pair report; the text says to read it with the status and that incomplete is never none_found",
}
