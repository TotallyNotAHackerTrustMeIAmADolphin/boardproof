"""create_sheets: registration for the write-guard test (issue 147 contract, moved from the central lists by issue 448)."""

TOOL = "create_sheets"
WRITES = True


def scenario(h):
    return h._create_sheets
