"""add_sheet_pins: registration for the write-guard test (issue 147 contract, moved from the central lists by issue 448)."""

TOOL = "add_sheet_pins"
WRITES = True


def scenario(h):
    return h._sheet_pins("add_sheet_pins", [{"sheet": "Sensors", "pins": [{"name": "OE_N", "direction": "output"}]}])
