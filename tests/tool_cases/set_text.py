"""set_text: registration for the write-guard test (issue 147 contract, moved from the central lists by issue 448)."""

TOOL = "set_text"
WRITES = True


def scenario(h):
    return h._editing("set_text", lambda p: ([{"kind": "label", "old_text": "LBL", "text": "LBL2"}], True))


WORDING_ALLOWED = {
    "(write_not_verified, the sheet unchanged)": "the name of an error code on a refusal, not a claim",
}
