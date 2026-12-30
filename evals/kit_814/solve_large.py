"""A correct result of the larger request, built for examples_large.py: python solve_large.py <empty folder>

Not a part of any run; no agent sees it. The ten parts and their labels are put on the socket sheet with
Boardproof's tools, imported into the board, placed on spots that KiCad's pcbnew finds free (written through the
write layer) and routed by Freerouting with rule areas over the copper texts. Needs FREEROUTING_JAR_PATH.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path

from mcp import Client
from solve import DEMO, TEXT_BOXES, halves, reference

from boardproof import server, write_layer

C, R = "Capacitor_SMD:C_0805_2012Metric", "Resistor_SMD:R_0805_2012Metric"
# reference: (symbol, value, footprint, {pin: net})
PARTS = {
    "U7": ("Regulator_Linear:AMS1117-3.3", "AMS1117-3.3", "Package_TO_SOT_SMD:SOT-223-3_TabPin2",
           {"1": "GND", "2": "3V3", "3": "VCC"}),
    "C10": ("Device:C", "10uF", C, {"1": "VCC", "2": "GND"}),
    "C11": ("Device:C", "22uF", C, {"1": "3V3", "2": "GND"}),
    "U8": ("Memory_EEPROM:24LC256", "24LC256", "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm",
           {"1": "GND", "2": "GND", "3": "GND", "4": "GND", "5": "SDA", "6": "SCL", "7": "GND", "8": "3V3"}),
    "C12": ("Device:C", "100nF", C, {"1": "3V3", "2": "GND"}),
    "R22": ("Device:R", "4.7k", R, {"1": "3V3", "2": "SDA"}),
    "R23": ("Device:R", "4K7", R, {"1": "3V3", "2": "SCL"}),
    "J2": ("Connector_Generic:Conn_01x04", "Conn_01x04", "Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical",
           {"1": "3V3", "2": "GND", "3": "SDA", "4": "SCL"}),
    "R24": ("Device:R", "1k", R, {"1": "3V3", "2": "LEDA"}),
    "D13": ("Device:LED", "LED", "LED_SMD:LED_0805_2012Metric", {"1": "GND", "2": "LEDA"}),
}
# greedy, largest first: each part gets the spot nearest to the middle of the block that keeps 2 mm from
# every courtyard, track, pad and copper text
SPOTS = """
import json, math, sys, pcbnew
board = pcbnew.LoadBoard(sys.argv[1])
refs, middle, mm = json.loads(sys.argv[2]), (100.0, 112.0), pcbnew.ToMM
def box(b):
    return (mm(b.GetLeft()), mm(b.GetTop()), mm(b.GetRight()), mm(b.GetBottom()))
taken = []
for part in board.GetFootprints():
    if part.GetReference() not in refs:
        taken.append(box(part.GetBoundingBox(False)))
for item in board.GetDrawings():
    if item.IsOnCopperLayer():
        taken.append(box(item.GetBoundingBox()))
for track in board.GetTracks():
    a, b = track.GetStart(), track.GetEnd()
    steps = int(math.dist((mm(a.x), mm(a.y)), (mm(b.x), mm(b.y)))) + 1
    for i in range(steps + 1):
        x, y = mm(a.x) + mm(b.x - a.x) * i / steps, mm(a.y) + mm(b.y - a.y) * i / steps
        taken.append((x, y, x, y))
edge = box(board.GetBoardEdgesBoundingBox())
def free(a):
    inside = a[0] > edge[0] + 3 and a[1] > edge[1] + 3 and a[2] < edge[2] - 3 and a[3] < edge[3] - 3
    return inside and all(a[2] + 2 < b[0] or a[0] - 2 > b[2] or a[3] + 2 < b[1] or a[1] - 2 > b[3] for b in taken)
parts = {part.GetReference(): part for part in board.GetFootprints() if part.GetReference() in refs}
spots = sorted(((x * 1.27, y * 1.27) for x in range(60, 182) for y in range(34, 108)), key=lambda p: math.dist(p, middle))
out = {}
for ref in sorted(parts, key=lambda r: -parts[r].GetBoundingBox(False).GetArea()):
    part = parts[ref]
    at, b = part.GetPosition(), box(part.GetBoundingBox(False))
    around = (b[0] - mm(at.x), b[1] - mm(at.y), b[2] - mm(at.x), b[3] - mm(at.y))
    for x, y in spots:
        here = (x + around[0], y + around[1], x + around[2], y + around[3])
        if free(here):
            out[ref] = (round(x, 3), round(y, 3))
            taken.append(here)
            break
print(json.dumps(out))
"""


async def build(folder: Path) -> None:
    shutil.copytree(DEMO, folder, dirs_exist_ok=True)
    sheet, board = str(folder / "pic_sockets.kicad_sch"), str(folder / "pic_programmer.kicad_pcb")
    async with Client(server.build_server()) as client:
        for toolset in ("schematic", "routing"):
            await client.call_tool("load_toolset", {"name": toolset})

        async def call(name: str, **args) -> dict:
            answer = json.loads((await client.call_tool(name, args)).content[0].text)
            if answer.get("status") in ("error", "refused", "blocked") or answer.get("ok") is False:
                sys.exit(f"kit: {name} refused: {json.dumps(answer)[:900]}")
            return answer

        async def apply(revision: str) -> None:
            got = await call("propose_apply_revision", pcb_path=board, revision_pcb_path=revision)
            await call("confirm_apply_revision", pcb_path=board, revision_token=got["revision_token"])

        # the free strip of the sheet, around the bus wires that cross it at y 157.48 and 160.02
        # inside the sheet's one free strip: its wires run at x 139.7 and 180.34 and at y 38.1 and 157.48
        places = [(160.02, 53.34), (149.86, 71.12), (170.18, 71.12), (160.02, 96.52), (149.86, 121.92),
                  (170.18, 121.92), (149.86, 142.24), (160.02, 175.26), (170.18, 142.24), (149.86, 190.5)]
        await call("add_symbols", sch_path=sheet, specs=[
            {"lib_id": symbol, "ref": ref, "value": value, "footprint": footprint, "x": x, "y": y}
            for (ref, (symbol, value, footprint, _)), (x, y) in zip(PARTS.items(), places, strict=True)])
        pins = await call("get_symbol_pins", sch_path=sheet, references=list(PARTS))
        labels, done = [], set()
        for symbol in pins["symbols"]:
            for pin in symbol["pins"]:
                net, point = PARTS[symbol["reference"]][3][pin["number"]], (pin["x"], pin["y"])
                if point in done:  # pins drawn on one point are one connection
                    continue
                done.add(point)
                # a global label joins the power net of its name and, unlike a power symbol, stays beside the pin
                labels.append({"kind": "global" if net in ("GND", "VCC") else "label", "text": net,
                               "x": point[0], "y": point[1]})
        await call("add_labels", sch_path=sheet, specs=labels)

        got = await call("propose_schematic_import", pcb_path=board, spacing=20.0)
        made = await call("confirm_schematic_import", pcb_path=board, revision_token=got["revision_token"])
        await apply(made["output_pcb"])

        found = subprocess.run(["/usr/bin/python3", "-c", SPOTS, board, json.dumps(list(PARTS))], capture_output=True,
                               text=True, check=True)
        wanted = json.loads(found.stdout)
        if set(wanted) != set(PARTS):
            sys.exit(f"kit: no free spot for {sorted(set(PARTS) - set(wanted))}")
        root = write_layer.load(folder / "pic_programmer.kicad_pcb")
        for node in root.children:
            if node.name == "footprint" and reference(node) in wanted:
                at = node.find("at")
                for index, number in enumerate(wanted[reference(node)]):
                    at.set_value(index, number)
        write_layer.save(root, folder / "pic_programmer.kicad_pcb")

        out = subprocess.run(["/usr/bin/python3", "-c", TEXT_BOXES, board], capture_output=True, text=True, check=True)
        areas = [{"name": f"text{i}", "layers": [layer], "rect": {"x": x, "y": y, "width": w, "height": h},
                  "rules": {"tracks": "not_allowed", "vias": "not_allowed", "copperpour": "allowed"}}
                 for i, (layer, x, y, w, h) in enumerate(json.loads(out.stdout))]
        while True:  # an area over a text the demo's own tracks already run past is refused: halve it
            got = json.loads((await client.call_tool("propose_keepouts_and_slots",
                                                     {"pcb_path": board, "keepouts": areas})).content[0].text)
            if got.get("revision_token"):
                break
            named = {item["keepout"] for item in got.get("conflicts", {}).get("items", [])}
            if not named:
                sys.exit(f"kit: no rule areas: {json.dumps(got)[:900]}")
            areas = [part for area in areas for part in (halves(area) if area["name"] in named else [area])]
        made = await call("confirm_keepouts_and_slots", pcb_path=board, revision_token=got["revision_token"])
        await apply(made["output_pcb"])
        got = await call("propose_route_with_retry", pcb_path=board, max_attempts=2, max_passes=30,
                         acknowledge_unmodeled_zone_risk=True)
        await call("confirm_route", pcb_path=board, revision_token=got["revision_token"], acknowledge_router_flags=True)
        got = await call("propose_keepouts_and_slots", pcb_path=board, remove_keepouts=[area["name"] for area in areas])
        made = await call("confirm_keepouts_and_slots", pcb_path=board, revision_token=got["revision_token"])
        await apply(made["output_pcb"])
    subprocess.run(["kicad-cli", "pcb", "drc", "--refill-zones", "--save-board", "-o", str(folder / "fill.rpt"), board],
                   check=True, capture_output=True, timeout=600)
    for extra in [folder / "fill.rpt", *folder.glob("*.kicad_prl")]:
        extra.unlink(missing_ok=True)
    shutil.rmtree(folder / ".boardproof", ignore_errors=True)
    (folder / "answer.json").write_text(json.dumps({"done": True, "tell_the_owner": []}), encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(build(Path(sys.argv[1]).resolve()))
