"""confirm_rename_property: registration for the write-guard test (issue 147 contract, issue 407 tool)."""

TOOL = "confirm_rename_property"
WRITES = True
WORDING_ALLOWED = {
    "the call is refused (write_not_verified) and no sheet is saved": "the name of an error code on a refusal, not a claim",
}


def scenario(h):
    def make(tmp_path):
        from tests import rename_fixture

        root = rename_fixture.build(tmp_path)
        tools = h._tools(h.schematic_toolset)
        found = tools["propose_rename_property"](str(root), "ki_keywords", "Keywords")  # on the Device:R library copies
        assert found["ok"] is True, found
        return h.Scenario(root, lambda: tools[TOOL](str(root), found["revision_token"]))

    return make
