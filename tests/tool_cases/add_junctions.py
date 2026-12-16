"""add_junctions: registration for the write-guard test (issue 147 contract, moved from the central lists by issue 448)."""

TOOL = "add_junctions"
WRITES = True


def scenario(h):
    return h._sch("add_junctions", lambda p: ([[50.8, 60.96]],))
