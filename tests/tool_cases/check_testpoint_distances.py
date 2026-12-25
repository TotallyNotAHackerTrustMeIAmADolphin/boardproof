"""check_testpoint_distances: registration for the write-guard test (issue 147 contract, issue 641 tool)."""

TOOL = "check_testpoint_distances"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it loads the board with write_layer.load and lets kicad-cli plot into a TemporaryDirectory; it saves "
    "nothing (tests/test_testpoint_distance.py::test_the_reported_case)"
)
