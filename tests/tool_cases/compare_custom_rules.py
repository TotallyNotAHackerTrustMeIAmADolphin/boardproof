"""compare_custom_rules: registration for the write-guard test (issue 147 contract, issue 357)."""

TOOL = "compare_custom_rules"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it reads two states of a .kicad_dru (a file, or git show of a revision) and returns their diff; "
    "it writes no file (tests/test_dru_diff.py)"
)
