"""find_track_width_changes: registration for the write-guard test (issue 147 contract, issue 305)."""

TOOL = "find_track_width_changes"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it loads the board with write_layer.load and reads raw segment, arc, via and pad tokens; it saves nothing "
    "(tests/test_track_width_changes.py::test_the_board_is_not_changed)"
)
WORDING_ALLOWED = {
    "coverage_complete": "an output field name of the width-change check; the text says to read it with the status and that incomplete is never none_found",
}
