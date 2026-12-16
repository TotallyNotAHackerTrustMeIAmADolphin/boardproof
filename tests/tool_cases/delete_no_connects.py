"""delete_no_connects: registration for the write-guard test (issue 147 contract, moved from the central lists by issue 448)."""

TOOL = "delete_no_connects"
WRITES = True


def scenario(h):
    return h._delete_no_connects


WORDING_ALLOWED = {
    "(write_not_verified, the sheet unchanged)": "the name of an error code on a refusal, not a claim",
}
