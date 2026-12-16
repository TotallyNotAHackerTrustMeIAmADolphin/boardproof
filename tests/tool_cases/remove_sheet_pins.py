"""remove_sheet_pins: registration for the write-guard test (issue 147 contract, moved from the central lists by issue 448)."""

TOOL = "remove_sheet_pins"
WRITES = True


def scenario(h):
    return h._sheet_pins("remove_sheet_pins", [{"sheet": "Sensors", "pins": ["SER"]}])
