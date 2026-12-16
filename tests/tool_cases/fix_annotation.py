"""fix_annotation: registration for the write-guard test (issue 147 contract, moved from the central lists by issue 448)."""

TOOL = "fix_annotation"
WRITES = True


def scenario(h):
    return h._sch("fix_annotation", lambda p: ())
