"""confirm_rename_project: registration for the write-guard test (issue 147 contract, issue 557 tool)."""

TOOL = "confirm_rename_project"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from tests import rename_fixture

        root = rename_fixture.build(tmp_path)
        tools = h._tools(h.schematic_toolset)
        found = tools["propose_rename_project"](str(root.with_suffix(".kicad_pro")), "renamed")
        assert found["ok"] is True, found
        return h.Scenario(root, lambda: tools[TOOL](str(root.with_suffix(".kicad_pro")), found["revision_token"]))

    return make
