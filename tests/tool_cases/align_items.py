"""align_items: registration for the write-guard test (issue 147 contract, moved from the central lists by issue 448)."""

TOOL = "align_items"
WRITES = True


def scenario(h):
    return h._align_scenario("align_items", [{"kind": "symbol", "references": ["R2", "R3"], "edge": "top", "reference": "first"}])


WORDING_ALLOWED = {
    "(write_not_verified, the sheet unchanged)": "the name of an error code on a refusal, not a claim",
}
