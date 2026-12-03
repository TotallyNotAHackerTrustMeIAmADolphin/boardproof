"""report_critical_nets: registration for the write-guard test (issue 147 contract, issue 299)."""

TOOL = "report_critical_nets"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it loads the board with write_layer.load and reads raw segment, arc and via tokens; it saves nothing "
    "(tests/test_critical_nets.py::test_the_board_is_not_changed)"
)
WORDING_ALLOWED = {
    "rows_complete": "an output field name of the critical net report: all named nets were read; the text says neighbours come from tracks only",
}
