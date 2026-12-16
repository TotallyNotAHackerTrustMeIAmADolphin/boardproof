"""add_labels: registration for the write-guard test (issue 147 contract, moved from the central lists by issue 448)."""

TOOL = "add_labels"
WRITES = True


def scenario(h):
    return h._sch("add_labels", lambda p: ([{"kind": "label", "x": 50, "y": 50, "text": "NETA"}],))
