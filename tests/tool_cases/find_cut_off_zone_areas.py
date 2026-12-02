"""find_cut_off_zone_areas: registration for the write-guard test (issue 147 contract, issue 294 part 1)."""

TOOL = "find_cut_off_zone_areas"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it loads the board with write_layer.load and reads raw track, via, pad, zone and Edge.Cuts tokens; it saves nothing "
    "(tests/test_zone_islands.py::test_the_board_is_not_changed)"
)
WORDING_ALLOWED = {
    "coverage_complete": "an output field name of the zone island check; the text says to read it with the status and that incomplete is never none_found",
}
