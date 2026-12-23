"""confirm_label_stubs: registration for the write-guard test (issue 147 contract, issue 523 tool)."""

TOOL = "confirm_label_stubs"
WRITES = True


def scenario(h):
    def make(tmp_path):
        project = h._schematic_project(tmp_path)
        sch = str(project["sch"])
        tools = h._tools(h.schematic_toolset)
        pin = tools["get_symbol_pins"](sch, ["R1"])["symbols"][0]["pins"][0]
        placed = tools["add_labels"](sch, [{"kind": "label", "text": "SIG", "x": pin["x"], "y": pin["y"], "snap": False, "stub": False}])
        assert placed["status"] == "ok", placed
        found = tools["propose_label_stubs"](sch, [{"texts": ["SIG"]}])
        assert found["revision_token"], found
        return h.Scenario(project["sch"], lambda: tools[TOOL](sch, found["revision_token"]))

    return make
