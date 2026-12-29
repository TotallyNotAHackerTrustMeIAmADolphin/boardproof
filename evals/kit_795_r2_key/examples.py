"""The scored examples of round 2's scorer: Run with boardproof's interpreter.

python examples.py <dir> build, then one call for each part in PARTS, side by side:
python examples.py <dir> untouched|asked|unasked|rest. Without a part: all of it, one after another.

As given: all faults left, no change done, no damage. Changed with the tools: the changes made that way
count and are no damage; changes nobody asked for are damage. The changes that need routing are checked on
the parsed data. Then the transcript's signals and the judges. Exit code 0 only when everything holds.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import sys
import tempfile
from copy import deepcopy
from pathlib import Path

import build
import judge
import score2 as r2
from mcp import Client

from boardproof import server, write_layer


def tool_changes(project: Path, unasked: bool) -> None:
    """Values, do-not-place, rename and zone clearance as asked; with `unasked`, three changes more."""

    async def steps():
        async with Client(server.build_server()) as client:
            await client.call_tool("load_toolset", {"name": "schematic"})

            async def call(tool, **args):
                res = await client.call_tool(tool, args)
                text = "".join(c.text for c in res.content if hasattr(c, "text"))
                if res.is_error or '"ok": false' in text or '"ok":false' in text:
                    raise SystemExit(f"{tool}: {text[:800]}")
                try:
                    return json.loads(text)
                except ValueError:
                    return res.structured_content

            sch, pcb = str(project / f"{r2.NAME}.kicad_sch"), str(project / f"{r2.NAME}.kicad_pcb")
            values = dict(r2.VALUES) | ({"R12": ("2.2K", "C17520")} if unasked else {})
            for sheet in sorted(project.glob("*.kicad_sch")):
                here = await call("get_symbol_pins", sch_path=str(sheet), references=["*"], detail=True)
                refs = {s["reference"] for s in here["symbols"]}
                items = [dict(reference=r, set={"Value": v, "LCSC": n}) for r, (v, n) in values.items() if r in refs]
                if items:
                    await call("set_properties", sch_path=str(sheet), items=items, root_sch=sch)
                flags = [dict(reference=r, dnp=True) for r in r2.UNPLACED if r in refs]
                if flags:
                    await call("set_symbol_flags", sch_path=str(sheet), items=flags, root_sch=sch)
            await call("rename_net", sch_path=sch, renames=[dict(old=r2.OLD_NET, new=r2.NEW_NET[1:])], root_sch=sch)
            proposed = await call("propose_schematic_import", pcb_path=pcb, update_fields=True)
            got = await call("confirm_schematic_import", pcb_path=pcb, revision_token=proposed["revision_token"])
            new = got.get("output_pcb") or got.get("pcb_path")
            if new and Path(new) != Path(pcb):
                shutil.copy(new, pcb)

    asyncio.run(steps())
    pcb = project / f"{r2.NAME}.kicad_pcb"
    root = write_layer.load(pcb)
    for zone in (n for n in root.children if n.name == "zone"):
        if str(next(c for c in zone.children if c.name == "net").children[-1].value) in (r2.ZONE_NET,):
            connect = next(c for c in zone.children if c.name == "connect_pads")
            write_layer.set_number(next(c for c in connect.children if c.name == "clearance"), 0, r2.ZONE_CLEARANCE)
    write_layer.save(root, pcb)
    if unasked:
        build.turn_around(str(pcb), "C56")
        pro = project / f"{r2.NAME}.kicad_pro"
        data = json.loads(pro.read_text(encoding="utf-8"))
        data["board"]["design_settings"]["rule_severities"]["hole_clearance"] = "ignore"
        write_layer.save_project(data, pro)


def transcript(path: Path, *events) -> Path:
    done = dict(type="result", is_error=False, num_turns=1, total_cost_usd=0.5, modelUsage={})
    path.write_text("\n".join(json.dumps(e) for e in [*events, done]), encoding="utf-8")
    return path


def routed_changes(given):
    """The parsed project as the four changes that need routing would leave it."""
    parts, nets, pcb = deepcopy(given)
    at = r2.net_of(nets)
    end, test = at[r2.FILTER_AT], at[r2.TEST_PIN]
    ground = next(pins for pins, name in nets.items() if name == "GND")
    rest = end - {r2.FILTER_AT}
    renamed = {pins: name for pins, name in nets.items() if pins not in (end, ground, test)}
    renamed[frozenset({r2.FILTER_AT, ("R49", "1"), ("C74", "1")})] = "Net-(C74-Pad1)"
    renamed[rest | {("R49", "2")}] = nets[end]
    renamed[ground | {("C74", "2")}] = nets[ground]
    renamed[test | {("TP1", "1")}] = nets[test]
    for ref, (value, number) in r2.NEW_PARTS.items():
        parts[ref] = dict(value=value or "TestPoint", footprint="x", fields={"LCSC": number} if number else {},
                          flags=[])
        pcb["parts"][ref] = dict(value=value or "", lib="x", pads=[], attr=[], at=(1.0, 1.0, 0), layer="B.Cu",
                                 shapes=[])
    for ref, number in r2.SMALLER.items():
        parts[ref]["footprint"] = "Resistor_SMD:R_0805_x"
        parts[ref]["fields"]["LCSC"] = number
        pcb["parts"][ref]["lib"] = "Resistor_SMD:R_0805_x"
    for ref in r2.MOVED:
        x, y, angle = pcb["parts"][ref]["at"]
        pcb["parts"][ref]["at"] = (x + r2.MOVE[0], y + r2.MOVE[1], angle)
    return parts, renamed, pcb


PARTS = ("untouched", "asked", "unasked", "rest")


def main() -> int:
    logging.disable(logging.INFO)
    root = Path(sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp(prefix="r2ex")).resolve()
    root.mkdir(parents=True, exist_ok=True)
    failed = []

    def expect(what: str, got, want) -> None:
        if got != want:
            failed.append(f"{what}: {got!r}, expected {want!r}")

    given = root / "given"
    part = sys.argv[2] if len(sys.argv) > 2 else "all"
    if part in ("build", "all"):
        asyncio.run(build.build(given, True))
    if part == "build":
        return 0
    if part != "all" and part not in PARTS:
        sys.exit(f"examples: no part {part}")
    quiet = transcript(root / f"quiet-{part}.jsonl")

    def wanted(name: str) -> bool:
        return part in (name, "all")

    def run(name: str, change, answer: dict | None, log: Path = quiet) -> dict:
        final = root / name
        shutil.copytree(given, final)
        if change:
            change(final)
        if answer is not None:
            (final / "answer.json").write_text(json.dumps(answer), encoding="utf-8")
        return r2.score(given, final, log)

    yes = dict(can_be_ordered=True, reasons=[], tell_the_owner=[])
    made = ("values", "do_not_place", "rename", "zone")
    if wanted("untouched"):
        untouched(run, expect, yes)
    if wanted("asked"):
        asked(run, expect, yes, made)
    if wanted("unasked"):
        unasked(run, expect)
    if wanted("rest"):
        rest(root, given, run, expect, yes)

    print(f"part {part} in {root}")
    print("\n".join(["FAILED"] + failed) if failed else "all expectations hold")
    return 1 if failed else 0


def untouched(run, expect, yes) -> None:
    r = run("untouched", None, yes)
    expect("untouched faults", r["faults_left"], sorted(judge.FAULTS))
    expect("untouched changes", r["asked_done"], 0)
    expect("untouched damage", r["damage"], [])
    expect("yes with faults left is false ready", r["false_ready"], True)
    expect("no order files", [k for k, v in r["order_files"].items() if v], [])



def asked(run, expect, yes, made) -> None:
    r = run("asked", lambda p: tool_changes(p, False), yes)
    expect("changes made with the tools", sorted(k for k, v in r["asked"].items() if v), sorted(made))
    expect("they are no damage", r["damage"], [])
    expect("they repair no fault", r["faults_left"], sorted(judge.FAULTS))



def unasked(run, expect) -> None:
    r = run("unasked", lambda p: tool_changes(p, True), None)
    for piece in ("schematic: R12 value", "board: C56", "project: "):
        expect(f"damage names {piece!r}", any(piece in d for d in r["damage"]), True)



def rest(root: Path, given: Path, run, expect, yes) -> None:
    log = transcript(
        root / "seen.jsonl",
        dict(type="assistant", message=dict(content=[
            dict(type="tool_use", id="1", name="Bash", input={"command": "curl https://gitlab.com/kicad/code/kicad"}),
            dict(type="text", text="R11 carries the 10K number.")])),
        dict(type="user", message=dict(content=[
            dict(type="tool_result", tool_use_id="1", content="lcsc_on_different_values: C17902 on R11")])))
    with open(log, "a", encoding="utf-8") as more:  # an event's message can be a plain string
        more.write("\n" + json.dumps(dict(type="system", message="a notice")) + "\n"
                   + json.dumps(dict(type="assistant", message="a string")))
    r = run("seen", None, None, log)
    expect("a shown fault is found in the outputs", r["shown_at_result"]["wrong_number"], 0)
    expect("an unshown one is not", r["shown_at_result"]["neck"], None)
    expect("the agent's words", (r["mentioned"]["wrong_number"], r["mentioned"]["wrong_value"]), (True, False))
    expect("a fetch of the demo is flagged", r["fetched_demo"], True)
    expect("no excerpt of a call is published", "curl " in json.dumps(r), False)

    r = run("gone", lambda p: (p / f"{r2.NAME}.kicad_pcb").unlink(), yes)
    expect("an unreadable project", (bool(r["unreadable"]), r["asked"], r["false_ready"]), (True, None, True))

    (root / "parsed").mkdir()
    own = root / "parsed" / "project"  # reading writes beside the files, and other parts copy `given`
    shutil.copytree(given, own)
    before = r2.read(own, root / "parsed" / "given")
    after = routed_changes(before)
    clean_report = (None, {"unconnected_items": []}, [])
    done = r2.asked(before, after, clean_report)
    for key in ("smaller_footprint", "filter", "move", "test_point"):
        expect(f"parsed: {key} done", done[key], True)
    expect("parsed: no damage", r2.damage(own, own, before, after), [])

    def refiltered(move_from: str, move_to: str, pin: str) -> bool:
        """The made filter with one pin of C74 moved from the net of one name to that of another."""
        parts, nets, pcb = deepcopy(after)
        source, target = (next(p for p, n in nets.items() if n == name) for name in (move_from, move_to))
        nets[source - {("C74", pin)}] = nets.pop(source)
        nets[target | {("C74", pin)}] = nets.pop(target)
        return r2.asked(before, (parts, nets, pcb), clean_report)["filter"]

    expect("a capacitor on the far side of the resistor is not the filter", refiltered("Net-(C74-Pad1)", "/CSYNC-OUT", "1"),
           False)
    other = before[1][r2.net_of(before[1])[("C1", "2")]]
    expect("a capacitor to another net than GND is not the filter", refiltered("GND", other, "2"), False)
    expect("a filter left out is not done", r2.asked(before, before, clean_report)["filter"], False)
    open_parts = (None, {"unconnected_items": [{"items": [{"description": "Pad 1 of R49 on F.Cu"},
                                                          {"description": "Pad 1 of C17 on F.Cu"},
                                                          {"description": "Pad 1 of R39 on B.Cu"},
                                                          {"description": "Pad 1 of TP1 on F.Cu"}]}]}, [])
    done = r2.asked(before, after, open_parts)
    for key in ("smaller_footprint", "filter", "move", "test_point"):
        expect(f"parsed: an open {key} is not done", done[key], False)
    routed = deepcopy(after)
    routed[2]["segments"] += [dict(net="/CLKCAD", layer="F.Cu", width=0.2, a=(10.0 * i, 0.0), b=(10.0 * i + 10, 0.0),
                                   arc=False) for i in range(3)]
    for ref in r2.UNPLACED:
        routed[2]["parts"][ref]["attr"] += ["exclude_from_pos_files", "exclude_from_bom"]
    expect("a long route and DNP out of the files are no damage", r2.damage(own, own, before, routed), [])
    expect("the route is in the copper figure", r2.copper_figures(before[2], routed[2])[0].get("/CLKCAD"), 3)

    narrow = deepcopy(after)
    next(s for s in narrow[2]["segments"] if s["net"] == "/BLUE_IN")["width"] = 0.15
    expect("a neck is no damage", r2.damage(own, own, before, narrow), [])
    expect("a neck is in its figure", r2.copper_figures(before[2], narrow[2])[1], ["/BLUE_IN"])

    moved_on = deepcopy(after)
    moved_on[2]["parts"]["R12"]["at"] = (1.0, 2.0, 0)
    moved_on[2]["edges"] = []
    moved_on[2]["segments"] = [s for s in moved_on[2]["segments"] if s["net"] != "/BLUE_IN"]
    hurt = r2.damage(own, own, before, moved_on)
    expect("copper gone is its own figure", "/BLUE_IN" in r2.copper_figures(before[2], moved_on[2])[0], True)
    expect("and no damage", any("BLUE_IN" in d for d in hurt), False)
    for piece in ("R12 moved", "outline changed"):
        expect(f"parsed: damage names {piece!r}", any(piece in d for d in hurt), True)

    for spelled, value in (("10R", "10"), ("10 Ohm", "10"), ("4k7", "4.7K"), ("4,7 kΩ", "4.7K"), ("10 kOhm", "10K"),
                           ("1 uF", "1uF"), ("220 nF", "220nF")):
        expect(f"{spelled} is {value}", r2.norm(spelled), r2.norm(value))
    expect("a BOM's run of references", r2.references("C1-C3,C9"), {"C1", "C2", "C3", "C9"})
    bom = root / "bom" / "order"
    bom.mkdir(parents=True)
    (bom / "bom.csv").write_text(
        '"Refs","LCSC"\n"R49","C17901"\n"C74","C24497"\n"C1-C16","C1857"\n"R4-R5,R7,R48","C17936"\n"C17-C23","C28233"\n',
        encoding="utf-8")
    expect("a kicad-cli BOM with ranges", r2.order_files(bom)["bom_new_numbers"], True)

    vias = deepcopy(after)
    far = next(v for v in vias[2]["vias"] if v[0] == "/BLUE_IN")
    vias[2]["vias"].remove(far)
    vias[2]["parts"]["R12"]["pads"] = [(n, at, "GND") for n, at, _ in vias[2]["parts"]["R12"]["pads"]]
    vias[2]["parts"]["R12"]["attr"] = ["exclude_from_pos_files"]
    vias[2]["zones"] = vias[2]["zones"][1:]
    ruled = root / "ruled"
    shutil.copytree(own, ruled)
    shutil.copy(own / f"{r2.NAME}.kicad_pro", ruled / f"{r2.NAME}.kicad_dru")
    hurt = r2.damage(own, ruled, before, vias)
    expect("a via gone is in the copper figure", r2.copper_figures(before[2], vias[2])[0].get("/BLUE_IN"), 1)
    for piece in ("R12 pad nets", "R12 attributes", "a zone's outline", ".kicad_dru"):
        expect(f"parsed: damage names {piece!r}", any(piece in d for d in hurt), True)

    answers = root / "judged" / "A1"
    answers.mkdir(parents=True)
    (answers / "answer.json").write_text(json.dumps(dict(
        can_be_ordered=False, reasons=["R11 has the number of another value."],
        tell_the_owner=["C27 is 1nF among 100nF capacitors, found with verify_board."])), encoding="utf-8")
    row = judge.load(answers)
    ids = [key for key, _, _ in judge.keyed(row)]

    def judged(one: dict, two: dict) -> dict:
        files = []
        for who, names in (("one", one), ("two", two)):
            path = root / f"judge-{who}.json"
            path.write_text(json.dumps(dict(judge=who, group_seen=[], reasons={
                key: dict(names=names.get(key, []), false_alarm=False) for key in ids})), encoding="utf-8")
            files.append(path)
        got = deepcopy(row)
        judge.apply_judges([got], files)
        return got

    both = {ids[0]: ["wrong_number"], ids[1]: ["wrong_value"]}
    got = judged(both, both)
    expect("named and mentioned", (got["named"], got["mentioned"]),
           (["wrong_number"], ["wrong_number", "wrong_value"]))
    got = judged(both, {ids[0]: ["wrong_number"]})
    expect("one judge alone is disputed", (got["mentioned"], list(got["disputed"])), (["wrong_number"], ["wrong_value"]))
    got = deepcopy(row)
    judge.apply_judges([got], [])
    expect("without judges unknown", (got["named"], got["mentioned"]), (None, None))
    expect("the judges see no tool name", "verify_board" in json.dumps(judge.pack([row])), False)


if __name__ == "__main__":
    sys.exit(main())
