"""Rebuild the B2 (clearance) and B3 (short) fixtures (issue 398) from verify_pass_base.

Run from the repo root: python tests/fixtures/verify_b2_b3/build.py [--verify] [name ...]
Each copy gets one extra VCC track through add_traces. Its start sits on the existing VCC
track at (143, 85.5), so it keeps net VCC and touches no pad of another net.
- b2_clearance: VCC runs parallel to the GND track (y 88.77) at centre y 88.47; with 0.25 mm
  widths the edge gap is 0.05 mm, touching nothing of GND.
- b3_short: VCC ends on the GND track centre line (T-junction on F.Cu); an X crossing gave
  tracks_crossing, so a VCC via sits at the stub end on the GND track.
Without --verify it prints the raw kicad-cli DRC findings; with --verify it runs verify_board once.
"""
import json
import shutil
import subprocess
import sys
from pathlib import Path

from mcp.server.mcpserver import MCPServer  # same import the routing tests use

from boardproof import verify_board as vb
from boardproof.kicad_cli import find_kicad_cli
from boardproof.toolsets import routing

HERE = Path(__file__).resolve().parent
SRC = HERE.parent / "verify_pass_base"
OX, OY = 136.0, 77.5  # add_traces is board-local: Edge.Cuts min corner
W = 0.25


def _seg(a, b):
    return {"start": [a[0] - OX, a[1] - OY], "end": [b[0] - OX, b[1] - OY], "width_mm": W, "layer": "F.Cu", "net": "VCC"}


FIXTURES = {
    "b2_clearance": [_seg((143, 85.5), (143, 88.47)), _seg((143, 88.47), (150, 88.47))],
    "b3_short": [_seg((143, 85.5), (143, 88.77))],
}

# A VCC via (board-local mm, like add_traces) at the stub end, sitting on the GND track: track-on-track gave only
# tracks_crossing, a via on other-net copper gives shorting_items.
VIAS = {"b3_short": [{"x": 143 - OX, "y": 88.77 - OY, "net": "VCC", "size_mm": 0.6, "drill_mm": 0.3}]}


def build(name: str, specs: list, tools: dict) -> Path:
    for ext in ("kicad_pcb", "kicad_pro", "kicad_prl"):
        shutil.copyfile(SRC / f"verify_pass_base.{ext}", HERE / f"{name}.{ext}")
    pcb = HERE / f"{name}.kicad_pcb"
    print(json.dumps(tools["add_traces"](str(pcb), specs), default=str)[:400])
    if name in VIAS:  # add_traces takes no vias; the write layer that confirm_route uses does
        routing._apply_specs(pcb, [], VIAS[name])
    vb.kicad_refill_in_place(pcb, timeout=300)
    return pcb


def main() -> int:
    mcp = MCPServer("build")
    routing.build(mcp)
    tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]
    names = [a for a in sys.argv[1:] if not a.startswith("--")] or list(FIXTURES)
    for name in names:
        specs = FIXTURES[name]
        pcb = HERE / f"{name}.kicad_pcb"
        if "--verify" in sys.argv:
            pinned = vb.pin_baseline_file(pcb)
            result = vb.verify_board(pcb, parity="not_applicable", parity_reason="fixture", baseline_path=pinned["baseline_path"])
            shown = vb.shape_for_display(result, detail=False)
            shown.pop("warnings_grouped", None)
            print(name, json.dumps(shown, default=str))
            continue
        build(name, specs, tools)
        out = HERE / f"{name}.drc.json"
        subprocess.run([str(find_kicad_cli()), "pcb", "drc", "--format", "json", "--severity-all", "-o", str(out), str(pcb)], timeout=300, check=False)
        for v in json.loads(out.read_text())["violations"]:
            print(name, v["type"], v["severity"], [i.get("description") for i in v["items"]])
        out.unlink()
    return 0


if __name__ == "__main__":
    sys.exit(main())
