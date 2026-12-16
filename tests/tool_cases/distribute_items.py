"""distribute_items: registration for the write-guard test (issue 147 contract, moved from the central lists by issue 448)."""

TOOL = "distribute_items"
WRITES = True


def scenario(h):
    return h._align_scenario("distribute_items", [{"kind": "symbol", "references": ["R1", "R2", "R3"], "axis": "x"}])
