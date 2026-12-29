"""Build the kit's project with Boardproof's tools: python build.py <new directory> clean|faulty"""
import json
import math
import sys
from pathlib import Path

from mcpc import run

from boardproof import write_layer

OUT = Path(sys.argv[1]).resolve() if __name__ == "__main__" else None
FAULTY = {"clean": False, "faulty": True}[sys.argv[2]] if __name__ == "__main__" else False
NAME = "sensor_board"

# ref: (lib_id, x, y, value, footprint, LCSC)
R = "Resistor_SMD:R_0805_2012Metric"
C = "Capacitor_SMD:C_0805_2012Metric"
PARTS = {
    "J1": ("Connector_Generic:Conn_01x02", 40.64, 50.8, "5V in", "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical", None),
    "U1": ("Regulator_Linear:AMS1117-3.3", 76.2, 50.8, "AMS1117-3.3", "Package_TO_SOT_SMD:SOT-223-3_TabPin2", "C6186"),
    "C1": ("Device:C", 60.96, 63.5, "10u", C, "C15850"),
    "C2": ("Device:C", 91.44, 63.5, "22u", C, "C45783"),
    "U2": ("Sensor_Temperature:LM75B", 127.0, 88.9, "LM75B", "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm", "C129898"),
    "R2": ("Device:R", 101.6, 116.84, "4.7k", R, "C17673"),
    "R3": ("Device:R", 114.3, 116.84, "4.7k", R, None if FAULTY else "C17673"),
    "R1": ("Device:R", 60.96, 101.6, "1k", R, "C17513"),
    "D1": ("Device:LED", 60.96, 121.92, "green", R if FAULTY else "LED_SMD:LED_0805_2012Metric", "C2297"),
    "J2": ("Connector_Generic:Conn_01x04", 180.34, 88.9, "I2C", "Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical", None),
}
# (ref, pin): net
NETS = {
    ("J1", "1"): "+5V", ("J1", "2"): "GND",
    ("U1", "1"): "GND", ("U1", "2"): "+3V3", ("U1", "3"): "+5V",
    ("C1", "1"): "+5V", ("C1", "2"): "GND", ("C2", "1"): "+3V3", ("C2", "2"): "GND",
    ("U2", "1"): "SDA", ("U2", "2"): "SCL", ("U2", "4"): "GND", ("U2", "5"): "GND",
    ("U2", "6"): "GND", ("U2", "7"): "GND", ("U2", "8"): "+3V3",
    ("R2", "1"): "+3V3", ("R2", "2"): "SDA", ("R3", "1"): "+3V3", ("R3", "2"): "SCL",
    ("R1", "1"): "+3V3", ("R1", "2"): "LED_A", ("D1", "1"): "GND", ("D1", "2"): "LED_A",
    ("J2", "1"): "+3V3", ("J2", "2"): "GND", ("J2", "3"): "SDA", ("J2", "4"): "SCL",
}
NO_CONNECT = [("U2", "3")]
if FAULTY:
    del NETS[("U2", "5")]
POWER = {"+5V": "power:+5V", "+3V3": "power:+3V3", "GND": "power:GND"}
# board placement, page millimetres: ref: (x, y, rotation)
ORIGIN = (100.0, 100.0)
SIZE = (42.0, 30.0)
PLACE = {
    "J1": (4, 6, 0), "C1": (9, 7, 90), "U1": (16, 8, 0), "C2": (23, 8, 90),
    "U2": (27, 17, 0), "R2": (19, 16, 90), "R3": (15.5, 16, 90), "R1": (9, 20, 90),
    "D1": (9, 25, 90), "J2": (38, 11, 0),
}


def chain(pcb, ref, pin, net):
    """The track segments from one pad to the next branch or pad, read from the raw board."""
    root = write_layer.load(pcb)
    def nodes(n, tag):
        return [c for c in n.children if c.name == tag]

    def text(n, tag):
        return [str(a.value) for a in nodes(n, tag)[0].children]

    names = {str(n.children[0].value): str(n.children[1].value) for n in nodes(root, "net")}
    pads = []
    for fp in nodes(root, "footprint"):
        fx, fy, *rot = map(float, text(fp, "at"))
        name = [str(p.children[1].value) for p in nodes(fp, "property")
                if p.children[0].value == "Reference"][0]
        for pad in nodes(fp, "pad"):
            px, py = map(float, text(pad, "at")[:2])
            r = math.radians(rot[0] if rot else 0)
            at = (fx + px * math.cos(r) + py * math.sin(r), fy - px * math.sin(r) + py * math.cos(r))
            pads.append((name, str(pad.children[0].value), at))
    segs = [dict(net=names.get(text(s, "net")[-1], text(s, "net")[-1]), layer=text(s, "layer")[0], width=float(text(s, "width")[0]),
                 a=tuple(map(float, text(s, "start"))), b=tuple(map(float, text(s, "end"))))
            for s in nodes(root, "segment")]
    segs = [s for s in segs if s["net"] == net]

    def near(p, q):
        return math.dist(p, q) < 0.002

    point = next(at for name, number, at in pads if name == ref and number == pin)
    found = []
    while True:
        step = [s for s in segs if s not in found and (near(s["a"], point) or near(s["b"], point))]
        if len(step) != 1:
            break
        found.append(step[0])
        point = step[0]["b"] if near(step[0]["a"], point) else step[0]["a"]
        if any(near(point, at) for _, _, at in pads):
            break
    if not found:
        raise SystemExit(f"no track chain at {ref}.{pin}")
    return found


def ignore_check(pcb, check):
    """No tool sets a DRC severity: written through the write layer."""
    pro = Path(pcb).with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    data["board"]["design_settings"].setdefault("rule_severities", {})[check] = "ignore"
    write_layer.save_project(data, pro)


async def steps(call):
    await call("project_create", directory=str(OUT), name=NAME)
    sch, pcb = str(OUT / f"{NAME}.kicad_sch"), str(OUT / f"{NAME}.kicad_pcb")
    specs = [dict(lib_id=p[0], ref=ref, x=p[1], y=p[2], value=p[3], footprint=p[4]) for ref, p in PARTS.items()]
    await call("add_symbols", sch_path=sch, specs=specs)
    await call("set_properties", sch_path=sch,
               items=[dict(reference=ref, set={"LCSC": {"value": p[5], "hidden": True}}) for ref, p in PARTS.items() if p[5]])
    await call("set_symbol_flags", sch_path=sch, items=[dict(reference=r, in_bom=False) for r in ("J1", "J2")])
    got = await call("get_symbol_pins", sch_path=sch, references=["*"], detail=True)
    at = {(s["reference"], q["number"]): [q["x"], q["y"]] for s in got["symbols"] for q in s["pins"]}
    labels = [dict(kind="power" if net in POWER else "label", text=POWER.get(net, net), x=at[k][0], y=at[k][1])
              for k, net in NETS.items()]
    labels += [dict(kind="power", text="power:PWR_FLAG", x=at[k][0], y=at[k][1]) for k in (("J1", "1"), ("J1", "2"))]
    await call("add_labels", sch_path=sch, specs=labels)
    await call("add_no_connects", sch_path=sch, selectors=[dict(references=[r], pins=[p]) for r, p in NO_CONNECT])

    async def confirmed(propose, confirm, board, **args):
        p = await call(propose, pcb_path=board, **args)
        extra = {"parity": "required"} if confirm == "confirm_board_rules" else {}
        out = await call(confirm, pcb_path=board, revision_token=p["revision_token"], **extra)
        print(confirm, "->", json.dumps(out)[:900] if confirm == "confirm_route" else (out.get("output_pcb") or out.get("pcb_path")), flush=True)
        return out.get("output_pcb") or out.get("pcb_path") or board

    board = await confirmed("propose_schematic_import", "confirm_schematic_import", pcb, spacing=20.0, staging_origin=[150.0, 60.0])
    board = await confirmed("propose_board_outline", "confirm_board_outline", board,
                            outline=dict(x=ORIGIN[0], y=ORIGIN[1], width=SIZE[0], height=SIZE[1]))
    await call("place_footprints", pcb_path=board, specs=[
        dict(reference=r, x=x, y=y, rotation=a) for r, (x, y, a) in PLACE.items()])
    board = await confirmed("propose_board_rules", "confirm_board_rules", board, min_clearance=0.15,
                            min_track_width=0.127, allow_loosen=True, netclasses=[dict(name="Default", clearance=0.2, track_width=0.25)])
    out = await call("pcb_check_collisions", may_fail=True, pcb_path=board)
    print("collisions", json.dumps(out)[:600])
    board = await confirmed("propose_route_with_freerouting", "confirm_route", board, max_passes=30)
    stale = None
    if FAULTY:
        # both chains leave J2: one stays removed (a missing track), one comes back after the fill (a stale fill)
        chains = {net: chain(board, "J2", pin, net) for net, pin in (("/SCL", "4"), ("/SDA", "3"))}
        stale = chains["/SDA"]
        windows = [dict(net=s["net"], layer=s["layer"], x_min=min(s["a"][0], s["b"][0]) - 0.001,
                        y_min=min(s["a"][1], s["b"][1]) - 0.001, x_max=max(s["a"][0], s["b"][0]) + 0.001,
                        y_max=max(s["a"][1], s["b"][1]) + 0.001, expected=1) for c in chains.values() for s in c]
        p = await call("propose_track_window_clear", pcb_path=board, windows=windows)
        out = await call("confirm_track_edit", pcb_path=board, revision_token=p["revision_token"])
        board = out.get("output_pcb") or out["pcb_path"]
        print("confirm_track_edit ->", board, "removed", {n: len(c) for n, c in chains.items()}, flush=True)
    x, y, w, h = *ORIGIN, *SIZE
    outline = [[x + 0.5, y + 0.5], [x + w - 0.5, y + 0.5], [x + w - 0.5, y + h - 0.5], [x + 0.5, y + h - 0.5]]
    zones = [dict(name=f"GND {layer}", net="GND", layers=[layer], outline=outline, priority=0, clearance=0.3,
                  min_width=0.2, pad_connection="thermal", thermal_gap=0.3, thermal_bridge_width=0.4)
             for layer in ("F.Cu", "B.Cu")]
    board = await confirmed("propose_add_or_merge_zones", "confirm_zone_outline_edits", board, add=zones)
    board = await confirmed("propose_zone_refill", "confirm_zone_refill", board)
    if FAULTY:

        def local(q):
            return [round(q[0] - ORIGIN[0], 6), round(q[1] - ORIGIN[1], 6)]

        await call("add_traces", pcb_path=board, specs=[
            dict(net=s["net"], layer=s["layer"], width_mm=s["width"], start=local(s["a"]), end=local(s["b"])) for s in stale])
        ignore_check(board, "hole_clearance")
    (OUT.parent / f"{OUT.name}.final").write_text(board)


if __name__ == "__main__":
    run(steps)
