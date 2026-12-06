"""check_changed_copper: registration for the write-guard test (issue 147 contract, issue 382 tool)."""

TOOL = "check_changed_copper"
WRITES = False
NOT_WRITING_REASON = "read-only: it parses the board, its project and its rules file and writes nothing (tests/test_changed_copper.py)"
