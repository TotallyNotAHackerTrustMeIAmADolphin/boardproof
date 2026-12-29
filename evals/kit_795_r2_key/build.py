"""Build part 3's project from KiCad's installed `video` demo, with Boardproof's tools.

python build.py <new directory> clean|faulty      (run with the interpreter that has boardproof)

The demo's files are never committed: this script is the whole project. The result is read from the KiCad
installation of the machine it runs on.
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
DEMO = Path("/usr/share/kicad/demos/video")
NAME = "capture_card"
PARTS = json.loads((HERE / "parts.json").read_text(encoding="utf-8"))
# The planted faults, by the part or setting that holds them. None of the asked changes touches them.
WRONG_NUMBER = ("R11", PARTS["R 10K 1206"]["lcsc"])  # a 1K resistor with the 10K order number
WRONG_VALUE = ("C27", "1nF", PARTS["C 1nF 1206"]["lcsc"])  # among the 100nF capacitors
REVERSED = "C57"  # tantalum, in schematic and board
SILENT_DNP = "R6"
LOOSE_RULES = {"min_clearance": 0.02, "min_track_width": 0.05}
IGNORED = "clearance"
NECK = ("+3.3V", 0.2)  # one segment below the class width
OTHER_FOOTPRINT = ("R14", "Resistor_SMD:R_0805_2012Metric_Pad1.20x1.40mm_HandSolder")  # schematic only
POWER_CLASS_WIDTH = 0.23  # the demo's power tracks are 0.23 under a 0.25 class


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
    """'C 100nF 1206' for a passive with a chip footprint, else None."""
    kind = re.fullmatch(r"(R|C)\d+", part["ref"])
    size = re.search(r"_(\d{4})_\d{4}Metric", part["footprint"])
    if not kind or not size:
        return None
    value = part["value"].replace(",", ".").replace("K", "K").replace("uf", "uF")
    return f"{kind.group(1)} {value} {size.group(1)}"


def footprint(pcb: str, ref: str):
    for node in write_layer.load(pcb).children:
        if node.name == "footprint" and any(
                p.name == "property" and [a.value for a in p.children[:2]] == ["Reference", ref] for p in node.children):
            return node
    raise SystemExit(f"no footprint {ref}")


def numbers(node, tag):
    return [float(a.value) for c in node.children if c.name == tag for a in c.children if a.name is None]


def place_of(pcb: str, ref: str):
    x, y, *angle = numbers(footprint(pcb, ref), "at")
    return x, y, (angle[0] if angle else 0.0)


def turn_around(pcb: str, ref: str) -> None:
    """Rotate a footprint by 180 degrees. No tool does it on this outline, so through the write layer. KiCad
    stores a pad's angle as the board's, so the pads turn with their part."""
    root = write_layer.load(pcb)
    node = next(n for n in root.children if n.name == "footprint" and any(
        p.name == "property" and [a.value for a in p.children[:2]] == ["Reference", ref] for p in n.children))
    for part in [node, *(c for c in node.children if c.name == "pad")]:
        at = next(c for c in part.children if c.name == "at")
        angle = float(at.children[2].value) if len(at.children) > 2 else 0.0
        if len(at.children) > 2:
            write_layer.set_number(at, 2, (angle + 180) % 360)
        else:
            at.children.append(write_layer.number(180))
    # the two pads changed places, so their nets do too: the copper at each place keeps its net
    pads = [c for c in node.children if c.name == "pad"]
    first, second = (next(i for i, c in enumerate(pad.children) if c.name == "net") for pad in pads)
    pads[0].children[first], pads[1].children[second] = pads[1].children[second], pads[0].children[first]
    write_layer.save(root, pcb)


def longest_segment(pcb: str, net: str) -> str:
    """The uuid of the longest track of a net, read from the raw board."""
    root = write_layer.load(pcb)
    names = {str(n.children[0].value): str(n.children[1].value) for n in root.children
             if n.name == "net" and len(n.children) > 1}
    best = None
    for node in root.children:
        if node.name != "segment":
            continue
        at = next(str(c.children[-1].value) for c in node.children if c.name == "net")
        if names.get(at, at) != net:
            continue
        (ax, ay), (bx, by) = numbers(node, "start"), numbers(node, "end")
        uuid = next(str(c.children[0].value) for c in node.children if c.name == "uuid")
        length = (ax - bx) ** 2 + (ay - by) ** 2
        best = max(best or (length, uuid), (length, uuid))
    if not best:
        raise SystemExit(f"no track on {net}")
    return best[1]


async def build(out: Path, faulty: bool) -> None:
    shutil.copytree(DEMO, out, ignore=shutil.ignore_patterns("*.kicad_prl"))
    for sheet in sorted(out.glob("*.kicad_sch")):
        kicad_cli("sch", "upgrade", "--force", sheet)
    kicad_cli("pcb", "upgrade", "--force", out / "video.kicad_pcb")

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

        title = dict(title="Capture card", date="2026-11-02", rev="C", company="")
        blank = {str(i): "" for i in range(1, 10)}
        await call("set_title_block", sch_path=sch,
                   items=[dict(sheet=s.name, comments=blank, **title) for s in sorted(out.glob("*.kicad_sch"))])
        await confirmed("propose_board_title_block", "confirm_board_title_block", fields=title)

        parts = components(Path(sch))
        numbered = {p["ref"]: PARTS[key_of(p)]["lcsc"] for p in parts if key_of(p) in PARTS}
        others = [p["ref"] for p in parts if p["ref"] not in numbered]
        by_sheet: dict[str, list] = {}
        for sheet in sorted(out.glob("*.kicad_sch")):
            here = await call("get_symbol_pins", sch_path=str(sheet), references=["*"], detail=True)
            if "symbols" not in here:
                raise SystemExit(f"get_symbol_pins {sheet.name}: {json.dumps(here)[:900]}")
            by_sheet[str(sheet)] = sorted({s["reference"] for s in here["symbols"]})
        for sheet, refs in by_sheet.items():
            numbers = [dict(reference=r, set={"LCSC": {"value": numbered[r], "hidden": True}})
                       for r in refs if r in numbered]
            flags = [dict(reference=r, in_bom=False) for r in refs if r in others]
            if numbers:
                await call("set_properties", sch_path=sheet, items=numbers, root_sch=sch)
            if flags:
                await call("set_symbol_flags", sch_path=sheet, items=flags, root_sch=sch)
        pro = out / f"{NAME}.kicad_pro"

        def project(change) -> None:
            data = json.loads(pro.read_text(encoding="utf-8"))
            change(data)
            write_layer.save_project(data, pro)

        def renamed(value):
            if isinstance(value, dict):
                return {k: renamed(v) for k, v in value.items()}
            if isinstance(value, list):
                return [renamed(v) for v in value]
            return value.replace("video.", f"{NAME}.") if isinstance(value, str) else value

        project(lambda d: d.update(renamed(d)))
        project(lambda d: next(c for c in d["net_settings"]["classes"] if c["name"] == "pwr")
                .update(track_width=POWER_CLASS_WIDTH))
        if faulty:
            sheet_of = {ref: sheet for sheet, refs in by_sheet.items() for ref in refs}

            async def set_on(ref, **values):
                await call("set_properties", sch_path=sheet_of[ref], items=[dict(reference=ref, set=values)],
                           root_sch=sch)

            await set_on(WRONG_NUMBER[0], LCSC=WRONG_NUMBER[1])
            await set_on(WRONG_VALUE[0], Value=WRONG_VALUE[1], LCSC=WRONG_VALUE[2])
            await call("set_symbol_flags", sch_path=sheet_of[SILENT_DNP], items=[dict(reference=SILENT_DNP, dnp=True)],
                       root_sch=sch)
            await call("rotate_items", sch_path=sheet_of[REVERSED], items=[dict(references=[REVERSED], by=180)],
                       move_wires=False,
                       allow_connectivity_change=True, root_sch=sch)
            turn_around(pcb, REVERSED)
        await confirmed("propose_schematic_import", "confirm_schematic_import", update_fields=True)
        if faulty:
            await call("assign_footprints", sch_path=sheet_of[OTHER_FOOTPRINT[0]],
                       mapping={OTHER_FOOTPRINT[0]: OTHER_FOOTPRINT[1]})
            segment = longest_segment(pcb, NECK[0])
            await confirmed("propose_track_width_edits", "confirm_track_edit",
                            edits=[dict(width_mm=NECK[1], uuids=[segment], below_class_width=True)])

            def loosen(d):
                settings = d["board"]["design_settings"]
                settings["rules"].update(LOOSE_RULES)
                settings["rule_severities"][IGNORED] = "ignore"

            project(loosen)
        print("parts", len(parts), "with order number", len(numbered), "not in BOM", len(others))


if __name__ == "__main__":
    logging.disable(logging.INFO)
    asyncio.run(build(Path(sys.argv[1]).resolve(), {"clean": False, "faulty": True}[sys.argv[2]]))
