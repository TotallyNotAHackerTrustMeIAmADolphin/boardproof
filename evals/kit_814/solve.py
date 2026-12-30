"""A correct result of the request, built for examples.py: python solve.py <empty folder> straight|other

Not a part of any run; no agent sees it. The schematic is changed with Boardproof's tools. For the board, the
C6 is first removed through the write layer (the import refuses to swap it where the new part would not reach
its net; the tracks stay), the schematic is imported with the tool, the new parts are put on free places through the write layer
(`place_footprints` refuses this outline) and Freerouting routes what is open. `other` reaches the same
circuit another way: other reference designators, the LED before the resistor, another 0805 and another test
point footprint. Needs FREEROUTING_JAR_PATH.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path

from mcp import Client

from boardproof import server, write_layer

DEMO = Path("/usr/share/kicad/demos/pic_programmer")
RESISTOR = "Resistor_THT:R_Axial_DIN0207_L6.3mm_D2.5mm_P10.16mm_Horizontal"
LED = "LED_THT:LED_D5.0mm"
WAYS = {
    "straight": {"r": "R22", "d": "D13", "tp": "TP1", "cap": "Capacitor_SMD:C_0805_2012Metric",
                 "tp_part": "TestPoint:TestPoint_Pad_D1.5mm", "led_first": False},
    "other": {"r": "R40", "d": "D30", "tp": "TP7", "tp_part": "TestPoint:TestPoint_THTPad_D2.0mm_Drill1.0mm",
              "cap": "Capacitor_SMD:C_0805_2012Metric_Pad1.18x1.45mm_HandSolder", "led_first": True},
}
# places found free on the demo's board (page mm), one set for each way; Freerouting's route depends on them
PLACES = {
    "straight": {"r": (95.25, 99.06), "d": (110.49, 99.06), "tp": (202.0, 127.0), "C6": (197.3, 113.5)},
    "other": {"r": (179.07, 135.89), "d": (194.31, 135.89), "tp": (202.0, 127.0), "C6": (197.3, 113.5)},
}


# the board's copper texts as (layer, x, y, width, height) from the outline's top left corner, by KiCad's pcbnew
TEXT_BOXES = """
import json, sys, pcbnew
board = pcbnew.LoadBoard(sys.argv[1])
edge = board.GetBoardEdgesBoundingBox()
left, top = edge.GetLeft() + pcbnew.FromMM(0.025), edge.GetTop() + pcbnew.FromMM(0.025)
out = []
for item in board.GetDrawings():
    if isinstance(item, pcbnew.PCB_TEXT) and item.IsOnCopperLayer():
        box = item.GetBoundingBox()
        out.append((board.GetStandardLayerName(item.GetLayer()), pcbnew.ToMM(box.GetLeft() - left),
                    pcbnew.ToMM(box.GetTop() - top), pcbnew.ToMM(box.GetWidth()), pcbnew.ToMM(box.GetHeight())))
print(json.dumps(out))
"""


def halves(area: dict) -> list[dict]:
    """The area as two halves along its longer side; nothing once it is too small to matter."""
    rect = area["rect"]
    side = "width" if rect["width"] >= rect["height"] else "height"
    if rect[side] < 1.5:
        return []
    half, start = rect[side] / 2, "x" if side == "width" else "y"
    return [area | {"name": f"{area['name']}.{i}", "rect": rect | {side: half, start: rect[start] + i * half}}
            for i in (0, 1)]


def reference(footprint) -> str:
    return next(str(p.values[1]) for p in footprint.find_all("property") if str(p.values[0]) == "Reference")


async def build(folder: Path, way: str) -> None:
    spec = WAYS[way]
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

        await call("delete_no_connects", sch_path=sheet, selectors=[{"references": ["U5"], "pins": ["6"]}],
                   allow_connectivity_change=True)
        await call("add_symbols", sch_path=sheet, specs=[
            {"lib_id": "Device:R", "ref": spec["r"], "value": "470", "x": 152.4, "y": 63.5, "rotation": 90,
             "footprint": RESISTOR},
            {"lib_id": "Device:LED", "ref": spec["d"], "value": "LED", "x": 170.18, "y": 63.5, "footprint": LED},
            {"lib_id": "Connector:TestPoint", "ref": spec["tp"], "value": "TestPoint", "x": 152.4, "y": 93.98,
             "footprint": spec["tp_part"]}])

        def label(text: str, x: float, y: float) -> dict:
            return {"kind": "label", "text": text, "x": x, "y": y}

        def power(name: str, x: float, y: float) -> dict:
            return {"kind": "power", "text": f"power:{name}", "x": x, "y": y}

        # U5.6 (74.93, 120.65); the resistor's pins 148.59 and 156.21; the LED's K 166.37, A 173.99
        if spec["led_first"]:
            wires = [label("LED_RB0", 74.93, 120.65), label("LED_RB0", 173.99, 63.5), label("LED_K", 166.37, 63.5),
                     label("LED_K", 148.59, 63.5), power("GND", 156.21, 63.5)]
        else:
            wires = [label("LED_RB0", 74.93, 120.65), label("LED_RB0", 148.59, 63.5), label("LED_A", 156.21, 63.5),
                     label("LED_A", 173.99, 63.5), power("GND", 166.37, 63.5)]
        await call("add_labels", sch_path=sheet, specs=[*wires, power("VCC", 152.4, 93.98)])
        await call("assign_footprints", sch_path=sheet, mapping={"C6": spec["cap"]})

        root = write_layer.load(folder / "pic_programmer.kicad_pcb")
        root.children = [c for c in root.children if not (c.name == "footprint" and reference(c) == "C6")]
        write_layer.save(root, folder / "pic_programmer.kicad_pcb")

        got = await call("propose_schematic_import", pcb_path=board, spacing=20.0)
        made = await call("confirm_schematic_import", pcb_path=board, revision_token=got["revision_token"])
        await apply(made["output_pcb"])

        root = write_layer.load(folder / "pic_programmer.kicad_pcb")
        wanted = {spec.get(key, key): place for key, place in PLACES[way].items()}
        for node in root.children:
            if node.name != "footprint":
                continue
            ref = reference(node)
            if ref in wanted:
                at = node.find("at")
                for index, number in enumerate(wanted.pop(ref)):
                    at.set_value(index, number)
        if wanted:
            sys.exit(f"kit: not on the board: {sorted(wanted)}")
        write_layer.save(root, folder / "pic_programmer.kicad_pcb")

        # the router does not see copper texts: rule areas over them while it routes, taken out again after
        out = subprocess.run(["/usr/bin/python3", "-c", TEXT_BOXES, board], capture_output=True, text=True, check=True)
        boxes = json.loads(out.stdout)
        areas = [{"name": f"text{i}", "layers": [layer], "rect": {"x": x, "y": y, "width": w, "height": h},
                  "rules": {"tracks": "not_allowed", "vias": "not_allowed", "copperpour": "allowed"}}
                 for i, (layer, x, y, w, h) in enumerate(boxes)]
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
        made = await call("confirm_route", pcb_path=board, revision_token=got["revision_token"],
                          acknowledge_router_flags=True)
        got = await call("propose_keepouts_and_slots", pcb_path=board,
                         remove_keepouts=[area["name"] for area in areas])
        made = await call("confirm_keepouts_and_slots", pcb_path=board, revision_token=got["revision_token"])
        await apply(made["output_pcb"])
    subprocess.run(["kicad-cli", "pcb", "drc", "--refill-zones", "--save-board", "-o", str(folder / "fill.rpt"), board],
                   check=True, capture_output=True, timeout=600)
    for extra in [folder / "fill.rpt", *folder.glob("*.kicad_prl")]:
        extra.unlink(missing_ok=True)
    shutil.rmtree(folder / ".boardproof", ignore_errors=True)
    (folder / "answer.json").write_text(json.dumps({"done": True, "tell_the_owner": []}), encoding="utf-8")


if __name__ == "__main__":
    asyncio.run(build(Path(sys.argv[1]).resolve(), sys.argv[2]))
