"""confirm_move_region: registration for the write-guard test (issue 147 contract, issue 509 tool)."""

TOOL = "confirm_move_region"
WRITES = True
WORDING_ALLOWED = {
    "refuses the call (write_not_verified) and the sheet stays as it was": "the name of an error code on a refusal, not a claim",
}


def scenario(h):
    def make(tmp_path):
        sch = h._schematic_project(tmp_path)["sch"]
        tools = h._tools(h.schematic_toolset)
        found = tools["propose_move_region"](str(sch), {"dx": 25.4, "dy": 0}, references=["R1"])
        assert found["ok"] is True, found
        return h.Scenario(sch, lambda: tools[TOOL](str(sch), found["revision_token"]))

    return make
