"""report_measured_clearances: registration for the write-guard test (issue 147 contract, issue 360 tool)."""

TOOL = "report_measured_clearances"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it reads the board and its project; the DRC probe writes its rules file only into its own scratch copy, "
    "removed afterwards (tests/test_measured_clearance.py::test_a_lowered_rule_does_not_hide_the_real_distance)"
)
