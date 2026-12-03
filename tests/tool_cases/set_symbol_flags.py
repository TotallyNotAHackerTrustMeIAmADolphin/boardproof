"""set_symbol_flags: registration for the write-guard test (issue 147 contract, issue 273 tool)."""

TOOL = "set_symbol_flags"
WRITES = True

WORDING_ALLOWED = {
    "(write_not_verified, check netlist_follows_flags, the sheet unchanged)": "the name of an error code on a refusal, not a claim",
}


def scenario(h):
    """The one-resistor sheet; the tool marks R1 do-not-populate."""
    return h._editing(TOOL, lambda p: ([{"reference": "R1", "dnp": True}],))
