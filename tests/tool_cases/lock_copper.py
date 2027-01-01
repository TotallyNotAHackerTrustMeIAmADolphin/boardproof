"""lock_copper: registration for the write-guard test (issue 920)."""

from boardproof import write_layer

TOOL = "lock_copper"
WRITES = True


def scenario(h):
    def make(tmp_path):
        pcb = h._led(tmp_path)
        board = write_layer.load_pcb(pcb)
        board.add_trace((10.0, 8.0), (14.0, 8.0), width=0.25, layer="F.Cu", net="GND")
        write_layer.save_pcb(board, pcb)
        tools = h._tools(h.routing_toolset)
        return h.Scenario(pcb, lambda: tools[TOOL](str(pcb), nets=["GND"]))

    return make
