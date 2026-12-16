"""connect_pins: registration for the write-guard test (issue 147 contract, moved from the central lists by issue 448)."""

TOOL = "connect_pins"
WRITES = True


def scenario(h):
    return h._connect_pins
