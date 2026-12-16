"""move_labels: registration for the write-guard test (issue 147 contract, moved from the central lists by issue 448)."""

TOOL = "move_labels"
WRITES = True


def scenario(h):
    return h._editing("move_labels", lambda p: ([{"pattern": "*", "offset": [5.08, 0]}],))
