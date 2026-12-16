"""delete_wires: registration for the write-guard test (issue 147 contract, moved from the central lists by issue 448)."""

TOOL = "delete_wires"
WRITES = True


def scenario(h):
    return h._editing("delete_wires", lambda p: ([{"region": [0, 0, 300, 300]}],))


WORDING_ALLOWED = {
    "(write_not_verified, the sheet unchanged)": "the name of an error code on a refusal, not a claim",
}
