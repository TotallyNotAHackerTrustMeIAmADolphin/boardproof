"""add_sheet_symbols: registration for the write-guard test (issue 147 contract, moved from the central lists by issue 448)."""

TOOL = "add_sheet_symbols"
WRITES = True


def scenario(h):
    return h._add_sheet_symbols


WORDING_ALLOWED = {
    "is refused (write_not_verified, naming the instance data)": "the name of an error code on a refusal, not a claim",
    "ok: false with code write_not_verified and nothing is changed": "the name of an error code on a refusal, not a claim",
}
