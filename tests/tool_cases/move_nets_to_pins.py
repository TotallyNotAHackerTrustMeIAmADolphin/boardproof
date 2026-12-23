"""move_nets_to_pins: registration for the write-guard test (issue 147 contract)."""

TOOL = "move_nets_to_pins"
WRITES = True


def scenario(h):
    def make(tmp_path):
        project = h._schematic_project(tmp_path)
        tools = h._tools(h.schematic_toolset)
        sch = str(project["sch"])
        assert tools["add_symbols"](sch, [{"lib_id": "Device:R", "x": 152.4, "y": 101.6, "ref": "R9", "value": "1k"}])["status"] == "ok"
        pin = tools["get_symbol_pins"](sch, ["R9"])["symbols"][0]["pins"][0]
        assert tools["add_labels"](sch, [{"kind": "label", "x": pin["x"], "y": pin["y"], "text": "MOVED", "snap": False}])["status"] == "ok"
        return h.Scenario(project["sch"], lambda: tools["move_nets_to_pins"](sch, [{"reference": "R9", "nets": {"MOVED": "2"}}]))
    return make


WORDING_ALLOWED = {
    "write_not_verified and the sheet is unchanged": "the name of an error code on a refusal, not a claim",
}
