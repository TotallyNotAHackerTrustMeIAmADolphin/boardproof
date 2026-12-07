"""Rebuild the verify_pass_base fixture (issue 396) from zone_obstacle through the project's own tools.

Run from the repo root: python tests/fixtures/verify_pass_base/build.py
Steps: copy zone_obstacle, add_traces for VCC and LED_ANODE on F.Cu, propose/confirm_zone_refill
(kicad-cli refill, stored by the tool), then print the verify_board verdict.
"""
import json
import shutil
import sys
from pathlib import Path

from mcp.server.mcpserver import MCPServer  # same import the routing tests use

from boardproof import verify_board as vb
from boardproof.toolsets import routing

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / "zone_obstacle"
PCB = HERE / "verify_pass_base.kicad_pcb"


def main() -> int:
    for ext in ("kicad_pcb", "kicad_pro", "kicad_prl"):
        shutil.copyfile(SRC / f"zone_obstacle.{ext}", HERE / f"verify_pass_base.{ext}")
    mcp = MCPServer("build")
    routing.build(mcp)
    tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]
    pinned = vb.pin_baseline_file(PCB)
    w = 0.25
    ox, oy = 136.0, 77.5  # add_traces is board-local: Edge.Cuts min corner
    specs = [
        # VCC: J1 pad 1 (141, 86.23) to R1 pad 1 (147.5, 85.5)
        {"start": [141 - ox, 86.23 - oy], "end": [141 - ox, 85.5 - oy], "width_mm": w, "layer": "F.Cu", "net": "VCC"},
        {"start": [141 - ox, 85.5 - oy], "end": [147.5 - ox, 85.5 - oy], "width_mm": w, "layer": "F.Cu", "net": "VCC"},
        # LED_ANODE: R1 pad 2 (149.5, 85.5) to D1 pad 2 (157.27, 87.5), clear of D1 pad 1
        {"start": [149.5 - ox, 85.5 - oy], "end": [157.27 - ox, 85.5 - oy], "width_mm": w, "layer": "F.Cu", "net": "LED_ANODE"},
        {"start": [157.27 - ox, 85.5 - oy], "end": [157.27 - ox, 87.5 - oy], "width_mm": w, "layer": "F.Cu", "net": "LED_ANODE"},
        # GND: J1 pad 2 (141, 88.77) to D1 pad 1 (154.73, 87.5); the zone alone left J1 pad 2 cut off
        {"start": [141 - ox, 88.77 - oy], "end": [154.73 - ox, 88.77 - oy], "width_mm": w, "layer": "F.Cu", "net": "GND"},
        {"start": [154.73 - ox, 88.77 - oy], "end": [154.73 - ox, 87.5 - oy], "width_mm": w, "layer": "F.Cu", "net": "GND"},
    ]
    print(json.dumps(tools["add_traces"](str(PCB), specs), default=str)[:600])
    # confirm_zone_refill raised KeyError 'zones' at edd9772 (issue 395), so the fill is stored
    # with the project's kicad-cli refill-and-save helper instead.
    vb.kicad_refill_in_place(PCB, timeout=300)
    result = vb.verify_board(PCB, parity="not_applicable", parity_reason="fixture build", baseline_path=pinned["baseline_path"])
    print(json.dumps(vb.shape_for_display(result, detail=False), default=str)[:3000])
    return 0


if __name__ == "__main__":
    sys.exit(main())
