"""add_wires: registration for the write-guard test (issue 147 contract, moved from the central lists by issue 448)."""

TOOL = "add_wires"
WRITES = True


def scenario(h):
    return h._sch("add_wires", lambda p: ([{"p1": [50, 50], "p2": [60, 50]}],))
