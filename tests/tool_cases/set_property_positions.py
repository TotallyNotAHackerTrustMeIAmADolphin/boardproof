"""set_property_positions: registration for the write-guard test (issue 147 contract, moved from the central lists by issue 448)."""

TOOL = "set_property_positions"
WRITES = True


def scenario(h):
    return h._editing("set_property_positions", lambda p: ([{"references": ["R1"], "properties": {"Value": {"offset": [3.81, 0]}}}],))
