"""find_track_end_misses: registration for the write-guard test (issue 147 contract, issue 306)."""

TOOL = "find_track_end_misses"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it loads the board with write_layer.load and reads raw segment, arc, via and pad tokens; it saves "
    "nothing (tests/test_track_end_misses.py::test_the_board_is_not_changed)"
)
WORDING_ALLOWED = {
    "coverage_complete": "an output field name of the end-miss check; the text says to read it with the status and that incomplete is never none_found",
}
