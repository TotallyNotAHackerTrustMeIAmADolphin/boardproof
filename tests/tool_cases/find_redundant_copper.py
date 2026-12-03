"""find_redundant_copper: registration for the write-guard test (issue 147 contract, issue 301)."""

TOOL = "find_redundant_copper"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it loads the board with write_layer.load and reads raw segment, arc, via and pad tokens; it saves "
    "nothing (tests/test_redundant_copper.py::test_the_board_is_not_changed)"
)
WORDING_ALLOWED = {
    "coverage_complete": "an output field name of the redundant copper report; the text says to read it with the status and that incomplete is never none_found",
}
