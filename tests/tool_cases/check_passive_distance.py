"""check_passive_distance: registration for the write-guard test (issue 147 contract, issue 536 tool)."""

TOOL = "check_passive_distance"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it loads the board with write_layer.load and reads raw pad tokens; it saves nothing and opens no "
    "scratch copy (tests/test_passive_distance.py::test_the_check_never_writes)"
)

WORDING_ALLOWED = {
    "status incomplete is never a clean result": "negation",
    "coverage_complete too": "an output field name of the check; the text says incomplete whenever anything was not measured",
}
