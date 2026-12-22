"""report_copper_width: registration for the write-guard test (issue 147 contract, issue 537)."""

TOOL = "report_copper_width"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it loads the board with write_layer.load and reads raw pad, drill, segment, via and filled_polygon tokens; the zone "
    "refill runs on a scratch copy (tests/test_copper_width.py::test_the_stored_fill_is_measured_when_a_refill_confirms_it)"
)
WORDING_ALLOWED: dict[str, str] = {}
