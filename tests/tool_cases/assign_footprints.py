"""assign_footprints: registration for the write-guard test (issue 147 contract, moved from the central lists by issue 448)."""

TOOL = "assign_footprints"
WRITES = True


def scenario(h):
    return h._sch("assign_footprints", lambda p: ({"R1": "Resistor_SMD:R_0603_1608Metric"},))
