"""set_properties: registration for the write-guard test (issue 147 contract, moved from the central lists by issue 448)."""

TOOL = "set_properties"
WRITES = True


def scenario(h):
    return h._editing("set_properties", lambda p: ([{"reference": "R1", "set": {"LCSC": "C25744"}}],))


WORDING_ALLOWED = {
    "(write_not_verified, the sheet unchanged)": "the name of an error code on a refusal, not a claim",
}
