"""rename_sheet: registration for the write-guard test (issue 147 contract, build ticket 524)."""

TOOL = "rename_sheet"
WRITES = True
WORDING_ALLOWED = {
    "is refused too (write_not_verified)": "the name of an error code on a refusal, not a claim",
    "report no more ERC violations of any type (else write_not_verified)": "the name of an error code on a refusal, not a claim",
}


def scenario(h):
    return h._sheet_pins(TOOL, [{"sheet": "Sensors", "new": "Inputs"}])
