"""report_mask_opening_distances: registration for the write-guard test (issue 147 contract, issue 740 tool)."""

TOOL = "report_mask_opening_distances"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it loads the board with write_layer.load and measures mask openings and copper distances in memory; "
    "it saves nothing (tests/test_mask_opening_distance.py::test_read_only_and_tool_surface)"
)
WORDING_ALLOWED = {
    "coverage_complete": (
        'an output field name of the mask opening distance report; the text says unreadable items or '
        'solder_mask_expansion set coverage_complete=false and status="incomplete" (never none found)'
    ),
}
