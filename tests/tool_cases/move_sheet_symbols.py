"""move_sheet_symbols: registration for the write-guard test (issue 147 contract, build ticket 524)."""

TOOL = "move_sheet_symbols"
WRITES = True
WORDING_ALLOWED = {
    "project had are refused (write_not_verified)": "the name of an error code on a refusal, not a claim",
}


def scenario(h):
    return h._sheet_pins(TOOL, [{"sheet": "Sensors", "offset": [12.7, 12.7]}])
