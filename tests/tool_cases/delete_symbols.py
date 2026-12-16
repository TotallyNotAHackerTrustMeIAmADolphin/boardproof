"""delete_symbols: registration for the write-guard test (issue 147 contract, moved from the central lists by issue 448)."""

TOOL = "delete_symbols"
WRITES = True


def scenario(h):
    return h._editing("delete_symbols", lambda p: ([{"references": ["R1"]}],))


WORDING_ALLOWED = {
    "(write_not_verified, the sheet unchanged)": "the name of an error code on a refusal, not a claim",
}
