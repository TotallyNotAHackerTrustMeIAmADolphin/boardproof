"""Build issue 815's project from KiCad's installed coldfire demo, with Boardproof's tools.

python build.py <new directory> clean|faulty      (run with the interpreter that has boardproof)

The demo's files are never committed: this script is the whole project. The result is read from the KiCad
installation of the machine it runs on. What no tool can write (a footprint's attribute, a part turned in
place, the board's own net swap) goes through the write layer.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import subprocess
import sys
from pathlib import Path

from mcp import Client

from boardproof import server, write_layer

HERE = Path(__file__).resolve().parent
DEMO = Path("/usr/share/kicad/demos/kit-dev-coldfire-xilinx_5213")
OLD = "kit-dev-coldfire-xilinx_5213"
NAME = "ctrl_board"
PARTS = json.loads((HERE / "parts.json").read_text(encoding="utf-8"))
TITLE = dict(title="Controller board", date="2026-11-09", rev="B", company="")

# --- the planted faults, by the part, net or setting that holds them ----------
SUPPLY_NETS = ("Net-(TB201-P1)", "Net-(F201-Pad1)", "Net-(D201-A)")  # the input path, at the class's 0.2 mm
SUPPLY_WIDTH = 0.2
CRYSTAL = ("C106", "C107")  # 22pF in the clean project, 10nF in the faulty one
REVERSED = "D201"  # the protection diode across the input, in schematic and board
WRONG_PACKAGE = "R208"  # an 0805 resistor with the number of the 0603 one
SWAPPED = ("UART_EN201", "2", "4", "/UTXD0", "/URXD0")  # transmit and receive crossed at the enable header
VIA_PART = ("C208", "2")  # an open via in this solder pad
NOT_PLACED = "C219"  # in the BOM, left out of the placement file
BOARD_BEHIND = ("R105", "2K", "R 2K 0805")  # value and number changed in the schematic only: the board keeps 20K


def kicad_cli(*args, cwd=None) -> None:
    subprocess.run(["kicad-cli", *map(str, args)], check=True, capture_output=True, timeout=600, cwd=cwd)


def components(sch: Path) -> list[dict]:
    """Reference, value and footprint of every part, from KiCad's netlist."""
    out = sch.parent / "_parts.net"
    kicad_cli("sch", "export", "netlist", "--format", "kicadsexpr", "-o", out, sch)
    text = out.read_text(encoding="utf-8")
    out.unlink()
    found = []
    for block in re.split(r"\(comp\s", text)[1:]:
        def first(key, block=block):
            match = re.search(rf'\({key} "([^"]*)"', block)
            return match.group(1) if match else ""

        found.append(dict(ref=first("ref"), value=first("value"), footprint=first("footprint")))
    return found


def key_of(part: dict) -> str | None:
    """The parts.json key of a part that the assembler places, else None (we fit it ourselves)."""
    ref, footprint = part["ref"], part["footprint"].split(":")[-1]
    value = part["value"].replace(",", ".")
    if value == "4K7":
        value = "4.7K"
    if re.fullmatch(r"C10[67]", ref):
        value = "22pF"
    if re.fullmatch(r"(R|C)\d+", ref) and re.match(r"[RC]_0805_", footprint):
        key = f"{ref[0]} {value} 0805"
        return key if key in PARTS else None
    if ref == "C108":
        return "tantalum 10uF 3216"
    if value == "LED" and footprint.startswith("LED_1206"):
        return "LED 1206"
    return None


def tree(pcb: str):
    return write_layer.load(pcb)


def child(node, name):
    return next(c for c in node.children if c.name == name)


def atoms(node, name) -> list[str]:
    return [str(a.value) for c in node.children if c.name == name for a in c.children if a.name is None]


def footprint(root, ref: str):
    for node in root.children:
        if node.name == "footprint" and any(
                p.name == "property" and [a.value for a in p.children[:2]] == ["Reference", ref] for p in node.children):
            return node
    raise SystemExit(f"no footprint {ref}")


def pads(node) -> dict:
    return {str(p.children[0].value): p for p in node.children if p.name == "pad"}


def pad_place(node, number: str) -> tuple[float, float]:
    """The pad's place on the board, from the raw (at ...) tokens."""
    import math

    x, y, *angle = map(float, atoms(node, "at"))
    turn = math.radians(angle[0] if angle else 0.0)
    px, py = map(float, atoms(pads(node)[number], "at")[:2])
    return (round(x + px * math.cos(turn) + py * math.sin(turn), 6),
            round(y - px * math.sin(turn) + py * math.cos(turn), 6))


def turn_in_place(pcb: str, ref: str) -> None:
    """Turn a two-pad part end for end so that the pads change places and the copper keeps its nets: the
    origin moves to the other pad's place, every pad angle turns by 180 (KiCad stores it as the board's), and
    the two pads swap nets."""
    root = tree(pcb)
    node = footprint(root, ref)
    one, two = pads(node)["1"], pads(node)["2"]
    other = pad_place(node, "2")
    at = child(node, "at")
    angle = float(at.children[2].value) if len(at.children) > 2 else 0.0
    write_layer.set_number(at, 0, other[0])
    write_layer.set_number(at, 1, other[1])
    for part in [node, one, two]:
        place = child(part, "at")
        turned = (float(place.children[2].value) if len(place.children) > 2 else 0.0) + 180
        if len(place.children) > 2:
            write_layer.set_number(place, 2, turned % 360)
        else:
            place.children.append(write_layer.number(180))
    assert abs(float(at.children[2].value) - (angle + 180) % 360) < 1e-9
    first, second = (next(i for i, c in enumerate(pad.children) if c.name == "net") for pad in (one, two))
    one.children[first], two.children[second] = two.children[second], one.children[first]
    write_layer.save(root, pcb)


def swap_pad_nets(pcb: str, ref: str, first: str, second: str) -> None:
    """The board's side of a swap made in the schematic: the two pads trade nets (the import applies only
    one-to-one renames). The copper is redrawn afterwards."""
    root = tree(pcb)
    found = pads(footprint(root, ref))
    one, two = found[first], found[second]
    i, j = (next(i for i, c in enumerate(pad.children) if c.name == "net") for pad in (one, two))
    one.children[i], two.children[j] = two.children[j], one.children[i]
    write_layer.save(root, pcb)


def leave_out_of_placement(pcb: str, refs: list[str]) -> None:
    root = tree(pcb)
    for ref in refs:
        attr = child(footprint(root, ref), "attr")
        if "exclude_from_pos_files" not in [str(a.value) for a in attr.children]:
            attr.children.append(write_layer.symbol("exclude_from_pos_files"))
    write_layer.save(root, pcb)


def segments(root, net: str) -> list[dict]:
    """The tracks of a net, read from the raw board."""
    names = {str(n.children[0].value): str(n.children[1].value) for n in root.children
             if n.name == "net" and len(n.children) > 1}
    found = []
    for node in root.children:
        if node.name != "segment":
            continue
        at = atoms(node, "net")[-1]
        if names.get(at, at) != net:
            continue
        found.append(dict(uuid=atoms(node, "uuid")[0], layer=atoms(node, "layer")[0],
                          width=float(atoms(node, "width")[0]), start=tuple(map(float, atoms(node, "start"))),
                          end=tuple(map(float, atoms(node, "end")))))
    return found


def outline_origin(root) -> tuple[float, float]:
    """The corner that add_traces counts from: the top left of the board's Edge.Cuts items."""
    points = [tuple(map(float, atoms(g, tag))) for g in root.children
              if g.name and g.name.startswith("gr_") and atoms(g, "layer") == ["Edge.Cuts"]
              for tag in ("start", "end", "mid") if atoms(g, tag)]
    return min(p[0] for p in points), min(p[1] for p in points)


async def build(out: Path, faulty: bool) -> None:
    shutil.copytree(DEMO, out, ignore=shutil.ignore_patterns("*.kicad_prl", "*.3dshapes"))  # models would pass for order files
    for sheet in sorted(out.glob("*.kicad_sch")):
        kicad_cli("sch", "upgrade", "--force", sheet)
    kicad_cli("pcb", "upgrade", "--force", out / f"{OLD}.kicad_pcb")

    async with Client(server.build_server()) as client:
        for toolset in ("schematic", "routing", "placement", "verification"):
            await client.call_tool("load_toolset", {"name": toolset})

        async def call(tool, **args):
            res = await client.call_tool(tool, args)
            text = "".join(c.text for c in res.content if hasattr(c, "text"))
            try:
                got = res.structured_content or json.loads(text)
            except ValueError:
                got = {"text": text}
            got = got.get("result", got) if set(got) == {"result"} else got
            if res.is_error or got.get("ok") is False or got.get("status") in ("blocked", "refused", "error"):
                raise SystemExit(f"{tool} failed: {json.dumps(got)[:1500]}")
            return got

        p = await call("propose_rename_project", path=str(out), new_name=NAME)
        await call("confirm_rename_project", path=str(out), revision_token=p["revision_token"])
        sch, pcb = str(out / f"{NAME}.kicad_sch"), str(out / f"{NAME}.kicad_pcb")

        async def confirmed(propose, confirm, **args):
            """Propose on the board, confirm, and move the new revision back onto the project's file."""
            p = await call(propose, pcb_path=pcb, **args)
            if not p.get("revision_token"):
                raise SystemExit(f"{propose}: no token: {json.dumps(p)[:800]}")
            got = await call(confirm, pcb_path=pcb, revision_token=p["revision_token"])
            new = got.get("output_pcb") or got.get("pcb_path")
            if new and Path(new) != Path(pcb):
                moved = await call("propose_apply_revision", pcb_path=pcb, revision_pcb_path=new)
                await call("confirm_apply_revision", pcb_path=pcb, revision_token=moved["revision_token"])
                shutil.rmtree(Path(new).parent)
            return got

        blank = {str(i): "" for i in range(1, 10)}
        sheets = sorted(out.glob("*.kicad_sch"))
        await call("set_title_block", sch_path=sch, items=[dict(sheet=s.name, comments=blank, **TITLE) for s in sheets])
        await confirmed("propose_board_title_block", "confirm_board_title_block", fields=TITLE)

        by_sheet = {}
        for sheet in sheets:
            here = await call("get_symbol_pins", sch_path=str(sheet), references=["*"], detail=True)
            by_sheet[str(sheet)] = sorted({s["reference"] for s in here["symbols"]})
        sheet_of = {ref: sheet for sheet, refs in by_sheet.items() for ref in refs}

        async def set_on(ref, **values):
            await call("set_properties", sch_path=sheet_of[ref], items=[dict(reference=ref, set=values)], root_sch=sch)

        parts = components(Path(sch))
        numbered = {p["ref"]: PARTS[key_of(p)]["lcsc"] for p in parts if key_of(p)}
        others = sorted(p["ref"] for p in parts if p["ref"] not in numbered)
        for ref in CRYSTAL:
            await set_on(ref, Value="22pF")
        for part in parts:  # one value, one spelling: three would read as one number on three values
            if part["value"] in ("4,7K", "4K7"):
                await set_on(part["ref"], Value="4.7K")
        for sheet, refs in by_sheet.items():
            put = [dict(reference=r, set={"LCSC": {"value": numbered[r], "hidden": True}}) for r in refs if r in numbered]
            flags = [dict(reference=r, in_bom=False) for r in refs if r in others]
            if put:
                await call("set_properties", sch_path=sheet, items=put, root_sch=sch)
            if flags:
                await call("set_symbol_flags", sch_path=sheet, items=flags, root_sch=sch)

        pro = out / f"{NAME}.kicad_pro"

        def renamed(value):
            if isinstance(value, dict):
                return {k: renamed(v) for k, v in value.items()}
            if isinstance(value, list):
                return [renamed(v) for v in value]
            return value.replace(f"{OLD}.", f"{NAME}.") if isinstance(value, str) else value

        data = json.loads(pro.read_text(encoding="utf-8"))
        write_layer.save_project(renamed(data), pro)

        if faulty:
            for ref in CRYSTAL:
                await set_on(ref, Value="10nF", LCSC=PARTS["C 10nF 0805"]["lcsc"])
            await set_on(WRONG_PACKAGE, LCSC=PARTS["R 10K 0603"]["lcsc"])
            await call("rotate_items", sch_path=sheet_of[REVERSED], items=[dict(references=[REVERSED], by=180)],
                       move_wires=False, allow_connectivity_change=True, root_sch=sch)
            turn_in_place(pcb, REVERSED)
            header, _, _, tx, rx = SWAPPED
            await call("set_text", sch_path=sheet_of[header], allow_connectivity_change=True, root_sch=sch, items=[
                dict(kind="label", old_text=tx[1:], text=rx[1:]), dict(kind="label", old_text=rx[1:], text=tx[1:])])

        if faulty:
            swap_pad_nets(pcb, SWAPPED[0], SWAPPED[1], SWAPPED[2])
            traces = await clear_stubs(confirmed, pcb)
        await confirmed("propose_schematic_import", "confirm_schematic_import", update_fields=True)
        leave_out_of_placement(pcb, others)

        if faulty:
            await call("add_traces", pcb_path=pcb, specs=traces)
            root = tree(pcb)
            found = {net: segments(root, net) for net in SUPPLY_NETS}
            if not all(found.values()):
                raise SystemExit(f"a supply net has no track: {[n for n, f in found.items() if not f]}")
            narrow = [s["uuid"] for net in SUPPLY_NETS for s in found[net] if s["width"] > SUPPLY_WIDTH]
            await confirmed("propose_track_width_edits", "confirm_track_edit",
                            edits=[dict(width_mm=SUPPLY_WIDTH, uuids=narrow, below_class_width=True)])
            node = footprint(tree(pcb), VIA_PART[0])
            net = atoms(pads(node)[VIA_PART[1]], "net")[-1]
            await confirmed("propose_via_edits", "confirm_track_edit", edits=[dict(
                action="add", at=list(pad_place(node, VIA_PART[1])), net=net, size_mm=0.6, drill_mm=0.4)])
            leave_out_of_placement(pcb, [NOT_PLACED])
            await set_on(BOARD_BEHIND[0], Value=BOARD_BEHIND[1], LCSC=PARTS[BOARD_BEHIND[2]]["lcsc"])

        await confirmed("propose_zone_refill", "confirm_zone_refill")
        print("parts", len(parts), "placed by the assembler", len(numbered), "fitted by us", len(others))


async def clear_stubs(confirmed, pcb: str) -> list:
    """Before the board takes the swap: take away each signal's last stub at the header. Returns the tracks that
    lead each signal to its new pad, both on the back, one of them around the right of the lower pad."""
    header, first, second, tx, rx = SWAPPED
    root = tree(pcb)
    node = footprint(root, header)
    places = {number: pad_place(node, number) for number in (first, second)}
    origin = outline_origin(root)
    windows, far = [], {}
    for net, was in ((tx, first), (rx, second)):
        stubs = [s for s in segments(root, net) if places[was] in (s["start"], s["end"])]
        if len(stubs) != 1:
            raise SystemExit(f"{net}: {len(stubs)} tracks at pad {was}, not one")
        stub = stubs[0]
        far[net] = stub["start"] if stub["end"] == places[was] else stub["end"]
        xs, ys = (far[net][0], places[was][0]), (far[net][1], places[was][1])
        windows.append(dict(net=net, layer="B.Cu", expected=1, x_min=min(xs), y_min=min(ys), x_max=max(xs),
                            y_max=max(ys)))
    await confirmed("propose_track_window_clear", "confirm_track_edit", windows=windows)
    (px, _), (qx, qy) = places[second], places[first]  # the lower pad and the upper one
    around = [far[rx], (px + 0.466, far[rx][1]), (px + 1.175, far[rx][1] - 0.709), (px + 1.175, qy + 0.851), (qx, qy)]
    runs = [(tx, [far[tx], places[second]]), (rx, around)]
    return [dict(start=[round(a[0] - origin[0], 6), round(a[1] - origin[1], 6)],
                 end=[round(b[0] - origin[0], 6), round(b[1] - origin[1], 6)], width_mm=0.254, layer="B.Cu", net=net)
            for net, points in runs for a, b in zip(points, points[1:], strict=False)]


if __name__ == "__main__":
    logging.disable(logging.INFO)
    asyncio.run(build(Path(sys.argv[1]).resolve(), {"clean": False, "faulty": True}[sys.argv[2]]))
