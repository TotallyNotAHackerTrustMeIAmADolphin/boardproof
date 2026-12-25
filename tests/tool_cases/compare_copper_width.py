"""compare_copper_width: registration for the write-guard test (issue 147 contract, issue 636)."""

TOOL = "compare_copper_width"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it loads both boards through copper_width.read_board and reads raw tokens; the zone refill runs on scratch copies "
    "(tests/test_copper_width_compare.py::test_a_new_zone_that_takes_copper_is_named compares the bytes of both boards)"
)
WORDING_ALLOWED: dict[str, str] = {}
