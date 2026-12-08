"""confirm_assembly_variants: registration for the write-guard test (issue 147 contract, issue 418 tool)."""

TOOL = "confirm_assembly_variants"
WRITES = True
WORDING_ALLOWED = {
    "every file is restored and the call is refused (write_not_verified)": "the name of an error code on a refusal, not a claim",
}


def scenario(h):
    def make(tmp_path):
        from tests import rename_fixture

        root = rename_fixture.build(tmp_path)
        tools = h._tools(h.schematic_toolset)
        found = tools["propose_assembly_variants"](str(root), [{"name": "FabA", "symbols": [{"reference": "R1", "dnp": True}]}])
        assert found["ok"] is True, found
        return h.Scenario(root, lambda: tools[TOOL](str(root), found["revision_token"]))

    return make
