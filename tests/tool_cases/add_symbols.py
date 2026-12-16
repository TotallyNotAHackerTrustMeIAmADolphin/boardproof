"""add_symbols: registration for the write-guard test (issue 147 contract, moved from the central lists by issue 448)."""

TOOL = "add_symbols"
WRITES = True


def scenario(h):
    return h._sch("add_symbols", lambda p: ([{"lib_id": "Device:R", "x": 76.2, "y": 50.8, "ref": "R2", "value": "1k"}],))
