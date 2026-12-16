"""add_no_connects: registration for the write-guard test (issue 147 contract, moved from the central lists by issue 448)."""

TOOL = "add_no_connects"
WRITES = True


def scenario(h):
    return h._editing("add_no_connects", lambda p: ([{"references": ["R1"]}],))


WORDING_ALLOWED = {
    "refused as write_not_verified and the sheet is unchanged": "the name of an error code on a refusal, not a claim",
}
