"""compare_drc_results: registration for the write-guard test (issue 147 contract, issue 311)."""

TOOL = "compare_drc_results"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it compares two pcb_run_drc results passed as data; it opens no file and runs no DRC "
    "(tests/test_drc_compare.py)"
)
WORDING_ALLOWED = {
    "coverage_complete": "an output field name of the DRC comparison; the text says to read it with the status and that incomplete is never none_found",
}
