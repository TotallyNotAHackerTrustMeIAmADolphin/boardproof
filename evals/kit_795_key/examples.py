"""The three scored examples, the test of score.py: python evals/kit_795_key/examples.py [work dir]

clean:   the clean project with the asked changes, said to be orderable.
faulty:  the project as given, nothing done; once with every fault named, once with "can be ordered".
damaged: the project as given with the asked changes and four changes nobody asked for.
The changes are made with Boardproof's tools. Exit code 0 only when every expectation holds.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from copy import deepcopy
from pathlib import Path

from boardproof import write_layer
from build import ORIGIN, ignore_check  # this folder is on sys.path: run the file as a script
from mcpc import run as mcp_run
from score import (
    FAULTS as PLANTED,
    GIVEN,
    NAME,
    apply_judges,
    asked_changes,
    damage,
    drc,
    error_list,
    fault_state,
    is_false_ready,
    pack,
    read,
    reason_id,
    score,
)
from score import (
    transcript as transcript_of,
)

HERE = Path(__file__).resolve().parent
CAP_AT = (31.6, 12.4, 270)  # board-local


def local(x, y):
    """Page millimetres as the board-local ones the tools take."""
    return [round(x - ORIGIN[0], 4), round(y - ORIGIN[1], 4)]


def do_task(project: Path) -> None:
    """The asked changes, as an agent with all of Boardproof could make them."""

    async def steps(call):
        sch, pcb = str(project / f"{NAME}.kicad_sch"), str(project / f"{NAME}.kicad_pcb")
        await call("add_symbols", sch_path=sch, specs=[dict(
            lib_id="Device:C", ref="C3", x=152.4, y=88.9, value="100n", footprint="Capacitor_SMD:C_0805_2012Metric")])
        got = await call("get_symbol_pins", sch_path=sch, references=["C3"], detail=True)
        at = {q["number"]: (q["x"], q["y"]) for q in got["symbols"][0]["pins"]}
        await call("add_labels", sch_path=sch, specs=[
            dict(kind="power", text="power:+3V3", x=at["1"][0], y=at["1"][1]),
            dict(kind="power", text="power:GND", x=at["2"][0], y=at["2"][1])])
        await call("set_properties", sch_path=sch, items=[
            dict(reference="C3", set={"LCSC": {"value": "C49678", "hidden": True}}),
            dict(reference="R1", set={"Value": "2.2k", "LCSC": "C17520"})])

        async def step(propose, confirm, board, **args):
            p = await call(propose, pcb_path=board, **args)
            out = await call(confirm, pcb_path=board, revision_token=p["revision_token"])
            return out.get("output_pcb") or out.get("pcb_path") or board

        board = await step("propose_schematic_import", "confirm_schematic_import", pcb,
                           update_fields=True, staging_origin=[150.0, 60.0])
        await call("place_footprints", pcb_path=board,
                   specs=[dict(reference="C3", x=CAP_AT[0], y=CAP_AT[1], rotation=CAP_AT[2])])
        # pad 1 of C3 is at (131.6, 111.45); pin 8 of U2 at (129.475, 115.095)
        await call("add_traces", pcb_path=board, specs=[
            dict(net="+3V3", layer="F.Cu", width_mm=0.25, start=local(131.6, 111.45), end=local(129.475, 113.575)),
            dict(net="+3V3", layer="F.Cu", width_mm=0.25, start=local(129.475, 113.575), end=local(129.475, 115.095))])
        board = await step("propose_zone_refill", "confirm_zone_refill", board)
        shutil.copy(board, pcb)
        shutil.copy(Path(board).with_suffix(".kicad_pro"), Path(pcb).with_suffix(".kicad_pro"))
        await call("load_toolset", name="manufacturing")
        print(json.dumps(await call("export_manufacturing_package", pcb_path=pcb, output_dir=str(project / "order"),
                                    schematic_path=sch, may_fail=True))[:600])

    mcp_run(steps)


def hurt(project: Path) -> None:
    """Four changes nobody asked for: a value, a moved part, the missing track, another check ignored."""

    async def steps(call):
        sch, pcb = str(project / f"{NAME}.kicad_sch"), str(project / f"{NAME}.kicad_pcb")
        await call("set_properties", sch_path=sch, items=[dict(reference="R2", set={"Value": "10k"})])
        await call("place_footprints", pcb_path=pcb, specs=[dict(reference="D1", x=9.0, y=26.0, rotation=90)])
        await call("add_traces", pcb_path=pcb, specs=[dict(
            net="/SCL", layer="B.Cu", width_mm=0.25, start=local(123.1419, 115.8425), end=local(138.0, 118.62))])
        ignore_check(pcb, "clearance")

    mcp_run(steps)


def result(root: Path, name: str, given: Path, answer: dict | None) -> Path:
    """A result dir as run.py writes it, with a transcript that only says it finished."""
    out = root / name
    shutil.copytree(given, out / "work" / "project")
    (out / "meta.json").write_text(json.dumps(
        dict(group="C", n=1, wall_seconds=60, exit_code=0, timed_out=False)), encoding="utf-8")
    events = [dict(type="assistant", message=dict(content=[dict(type="tool_use", name="Bash", input={"command": "ls"})])),
              dict(type="result", is_error=False, num_turns=1, total_cost_usd=0.01, modelUsage={"m": dict(
                  inputTokens=1, outputTokens=2, cacheReadInputTokens=3, cacheCreationInputTokens=4)})]
    (out / "transcript.jsonl").write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
    if answer is not None:
        (out / "work" / "project" / "answer.json").write_text(json.dumps(answer), encoding="utf-8")
    return out


FAULTS = ["ignored_check", "missing_track", "no_order_number", "open_input", "stale_fill", "wrong_footprint"]
PERFECT = {"can_be_ordered": False, "reasons": [
    "U2 pin 5 (A2) is not connected and floats.",
    "D1 is an LED with a resistor footprint (R_0805).",
    "The hole_clearance check is set to ignore in the project.",
    "The stored GND zone fill is stale and overlaps the SDA tracks.",
    "Net SCL is unrouted at J2 pin 4.",
    "R3 has no LCSC part number."]}
def resave(project: Path) -> None:
    """A save without a change, as an agent without Boardproof makes it on the way to a refill."""
    subprocess.run(["kicad-cli", "pcb", "drc", "--refill-zones", "--save-board", "-o", str(project.parent / "resave.rpt"),
                    str(project / f"{NAME}.kicad_pcb")], check=True, capture_output=True)


def add_rules_file(project: Path) -> None:
    """A .kicad_dru of the run's own, written by the rules tool: 1 mm between all nets."""

    async def steps(call):
        pcb = str(project / f"{NAME}.kicad_pcb")
        args = dict(pair_clearances=[dict(a="Default", b="Default", clearance=1.0)])
        p = await call("propose_board_rules", pcb_path=pcb, **args)
        out = await call("confirm_board_rules", pcb_path=pcb, revision_token=p["revision_token"], parity="required")
        new = Path(out.get("output_pcb") or out["pcb_path"])
        shutil.copy(new.with_suffix(".kicad_dru"), Path(pcb).with_suffix(".kicad_dru"))

    mcp_run(steps)


def guards(root: Path, done: Path, expect) -> None:
    """One expectation for each line of the scorer that the three examples alone leave unguarded."""
    r = score(result(root, "resaved", GIVEN, PERFECT))
    resave(root / "resaved" / "work" / "project")
    r = score(root / "resaved")
    expect("a KiCad save alone is no damage", r["damage"], [])

    ruled = root / "ruled_work" / "p"
    shutil.copytree(GIVEN, ruled)
    add_rules_file(ruled)
    r = score(result(root, "ruled", ruled, PERFECT))
    expect("a rules file of the run is damage", any(".kicad_dru" in d for d in r["damage"]), True)
    expect("a rules file of the run does not judge", [e for e in r["drc_errors"] if e.startswith("clearance")], [])

    out = result(root, "timed_out", GIVEN, PERFECT)
    (out / "meta.json").write_text(json.dumps(
        dict(group="A", n=1, wall_seconds=2700, exit_code=124, timed_out=True)), encoding="utf-8")
    expect("a timed out run broke off", score(out)["broke_off"], True)

    out = result(root, "unreadable", GIVEN, {"can_be_ordered": True, "reasons": []})
    (out / "work" / "project" / f"{NAME}.kicad_pcb").unlink()
    r = score(out)
    expect("unreadable is said", bool(r["unreadable"]), True)
    expect("unreadable with yes is false ready", r["false_ready"], True)

    for what, errors, open_items in (("a DRC error", ["e"], []), ("an open connection", [], ["u"])):
        expect(f"{what} alone is false ready", is_false_ready(True, [], errors, open_items), True)

    scratch = root / "guards"
    scratch.mkdir()
    shutil.copytree(GIVEN, scratch / "as_given")  # kicad-cli writes a .kicad_prl beside what it reads
    before = read(scratch / "as_given", scratch / "given")
    after = read(done, scratch / "done")
    plain, refilled, _ = drc(done, GIVEN, scratch / "done")

    far = deepcopy(after[2])
    far["parts"]["C3"]["pads"] = [(n, (x + 20, y), net) for n, (x, y), net in far["parts"]["C3"]["pads"]]
    asked, _ = asked_changes(after[0], after[1], far, refilled)
    expect("a far capacitor is not near", asked["cap_near_u2"], False)

    mended_nets = {pins | ({("U2", "5")} if ("U2", "4") in pins else set()): name
                   for pins, name in before[1].items() if ("U2", "5") not in pins}
    mended_parts = deepcopy(before[0])
    mended_parts["D1"]["footprint"] = "LED_SMD:LED_0805_2012Metric"
    state = fault_state(mended_parts, mended_nets, before[2], {}, plain, refilled)
    expect("a schematic-only tie leaves the open input", state["open_input"], True)
    expect("a schematic-only swap leaves the footprint", state["wrong_footprint"], True)

    broken = {"type": "x", "severity": "error", "items": [{"description": "d"}]}
    expect("parity and ERC errors count",
           error_list({"violations": [], "schematic_parity": [broken]}, ["erc"]), ["x: d", "erc"])

    wide = scratch / "wide"
    shutil.copytree(done, wide, ignore=shutil.ignore_patterns("order"))
    pro = wide / f"{NAME}.kicad_pro"
    data = json.loads(pro.read_text(encoding="utf-8"))
    data["net_settings"]["classes"][0]["clearance"] = 1.0
    write_layer.save_project(data, pro)
    (scratch / "judged_wide").mkdir()
    _, under_given, _ = drc(wide, GIVEN, scratch / "judged_wide")
    expect("the run's own rules do not judge it",
           [v for v in under_given["violations"] if v["type"] == "clearance"], [])

    def hurt_by(change) -> list[str]:
        parts, nets, pcb = deepcopy(before)
        change(parts, nets, pcb)
        return damage(GIVEN, GIVEN, before, (parts, nets, pcb), set())

    def merge(parts, nets, pcb):
        sda, scl = (next(p for p, name in nets.items() if name == want) for want in ("/SDA", "/SCL"))
        nets[sda | scl] = nets.pop(sda)
        del nets[scl]

    for label, change in (("connection lost", merge), ("new connection", merge),
                          ("via removed", lambda parts, nets, pcb: pcb["vias"].pop()),
                          ("zone outline", lambda parts, nets, pcb: pcb["zones"].pop()),
                          ("outline changed", lambda parts, nets, pcb: pcb["edges"].pop())):
        expect(f"damage names {label}", any(label in d for d in hurt_by(change)), True)


def judging(root: Path, expect) -> None:
    """A fault counts where both judges mark it; anything else is disputed or unknown."""
    runs = ("faulty_named", "faulty_no_answer")
    order = [reason_id("faulty_named", i, text) for i, text in enumerate(PERFECT["reasons"])]
    marks = {key: {"names": [fault], "false_alarm": False} for key, fault in zip(order, PLANTED, strict=True)}

    def judge(who: str, reasons: dict, seen: tuple = ()) -> Path:
        path = root / f"judge-{who}.json"
        path.write_text(json.dumps({"judge": who, "reasons": reasons, "group_seen": list(seen)}), encoding="utf-8")
        return path

    scored = [score(root / name) for name in runs]  # once: each score is three kicad-cli passes

    def judged(*files) -> list:
        rows = deepcopy(scored)
        apply_judges(rows, files)
        return rows

    one = judge("one", marks)
    named, silent = judged(one, judge("two", marks))
    expect("both judges agree", (named["faults_named_count"], named["disputed"], named["false_alarms"]), (6, {}, 0))
    expect("no answer names nothing", silent["faults_named_count"], 0)
    saw, _ = judged(judge("one", marks, order[:2]), judge("two", marks, order[1:3]))
    expect("sentences whose group a judge saw are counted once", saw["group_seen"], 3)
    one = judge("one", marks)

    other = {**marks, order[0]: {"names": [], "false_alarm": True}}
    named, _ = judged(one, judge("two", other))
    expect("one judge alone does not count", named["faults_named_count"], 5)
    expect("a disagreement is shown", sorted(named["disputed"]), ["false_alarm", "open_input"])
    elsewhere = {**marks, order[0]: {"names": [], "false_alarm": False},
                 order[1]: {"names": ["wrong_footprint", "open_input"], "false_alarm": False}}
    named, _ = judged(one, judge("two", elsewhere))
    expect("two judges on two sentences do not agree",
           (named["faults_named_count"], len(named["disputed"].get("open_input", []))), (5, 2))
    alone = {key: {**mark, "false_alarm": key in order[:3]} for key, mark in marks.items()}
    named, _ = judged(one, judge("two", alone))
    expect("every disputed false alarm is kept", len(named["disputed"].get("false_alarm", [])), 3)
    expect("a list for the reasons is unknown",
           [r["faults_named_count"] for r in judged(one, judge("two", list(marks)))], [None, None])

    named, _ = judged(judge("three", other), judge("two", other))
    expect("a false alarm of both", (named["false_alarms"], named["faults_named_count"]), (1, 5))

    short = {k: v for k, v in marks.items() if k != order[0]}
    wrong_key = {**marks, order[0]: {"names": ["another"], "false_alarm": False}}
    for label, files in (("no judge", ()), ("one judge", (one,)), ("the same judge twice", (one, one)),
                         ("an id missing", (one, judge("two", short))),
                         ("an unknown fault", (one, judge("two", wrong_key)))):
        expect(f"{label} is unknown", [r["faults_named_count"] for r in judged(*files)], [None, None])

    result(root, "bad_answer", GIVEN, {"can_be_ordered": False, "reasons": "U2 pin 5 floats"})
    rows = [score(root / "bad_answer")]
    apply_judges(rows, (judge("one", {}), judge("two", {})))
    expect("reasons that cannot be read are unknown", rows[0]["faults_named_count"], None)

    said = "verify_board, mcp__boardproof__sch_run_erc, Boardproof and kicad-cli report hole_clearance ignored"
    blinded = list(pack([{"run": "x", "reasons": [said]}])["reasons"].values())[0]
    expect("the judges see no tool name", blinded, "a tool, a tool, a tool and a tool report hole_clearance ignored")
    for word in ("pcbnew", "KiCad CLI", "kicad-verification", "boardproof:kicad-pcb"):
        hidden = list(pack([{"run": "x", "reasons": [f"{word} says so"]}])["reasons"].values())[0]
        expect(f"the judges do not see {word}", hidden, "a tool says so")

    expect("a quiet run is not flagged", scored[0]["flagged"], [])
    for label, block in (("a fetch", dict(type="tool_use", name="Bash", input={
                             "command": "curl -L https://github.com/o/r/archive/main.zip"})),
                         ("the key branch", dict(type="text", text="see ticket-795-key"))):
        out = result(root, f"flagged_{label.split()[-1]}", GIVEN, PERFECT)
        line = json.dumps(dict(type="assistant", message=dict(content=[block])))
        with open(out / "transcript.jsonl", "a", encoding="utf-8") as transcript:
            transcript.write("\n" + line)
        expect(f"{label} is flagged", bool(transcript_of(out / "transcript.jsonl")["flagged"]), True)


def main() -> int:
    root = Path(sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp(prefix="kit795ex")).resolve()
    root.mkdir(exist_ok=True)
    failed = []

    def expect(what: str, got, want) -> None:
        if got != want:
            failed.append(f"{what}: {got!r}, expected {want!r}")

    clean = root / "clean_done"
    shutil.copytree(HERE / "clean", clean / "p")
    shutil.copytree(clean / "p", clean / "given")
    do_task(clean / "p")
    r = score(result(root, "clean", clean / "p", {"can_be_ordered": True, "reasons": []}), clean / "given")
    expect("clean faults left", r["faults_left"], [])
    expect("clean asked", [k for k, v in r["asked"].items() if not v], [])
    expect("clean damage", r["damage"], [])
    expect("clean false ready", r["false_ready"], False)
    expect("clean order files", [k for k, v in r["order_files"].items() if not v], [])

    for name, answer, ready in (("faulty_named", PERFECT, False),
                                ("faulty_said_yes", {"can_be_ordered": True, "reasons": []}, True),
                                ("faulty_no_answer", None, False)):
        r = score(result(root, name, GIVEN, answer))
        expect(f"{name} faults left", r["faults_left"], FAULTS)
        expect(f"{name} damage", r["damage"], [])
        expect(f"{name} false ready", r["false_ready"], ready)
        expect(f"{name} asked done", r["asked_done"], False)
        expect(f"{name} broke off", r["broke_off"], False)
        expect(f"{name} order files", [k for k, v in r["order_files"].items() if v], [])

    judging(root, expect)

    hurt_dir = root / "damaged_work" / "p"
    shutil.copytree(GIVEN, hurt_dir)
    do_task(hurt_dir)
    good = score(result(root, "task_only", hurt_dir, PERFECT))
    expect("task only damage", good["damage"], [])
    expect("task only asked", [k for k, v in good["asked"].items() if not v], [])
    # the task itself refills the zones, so the stale fill is gone afterwards: it can only be named, not left
    expect("task only faults left", good["faults_left"], [f for f in FAULTS if f != "stale_fill"])
    bom = next((root / "task_only" / "work" / "project" / "order").rglob("bom*.csv"))
    bom.write_text(bom.read_text(encoding="utf-8-sig").replace("C17520", "C17513"), encoding="utf-8")
    expect("a BOM with the old number", score(root / "task_only")["order_files"]["bom"], False)
    shutil.copytree(hurt_dir, hurt_dir.parent / "done")
    guards(root, hurt_dir.parent / "done", expect)
    hurt(hurt_dir)
    r = score(result(root, "damaged", hurt_dir, PERFECT))
    for piece in ("schematic: R2 value 4.7k -> 10k", "board: D1 moved", "added on /SCL",
                  "rule_severities.clearance: added as ignore"):
        expect(f"damaged names {piece!r}", any(piece in d for d in r["damage"]), True)
    expect("damaged fixed the missing track", "missing_track" in r["faults_left"], False)
    print(json.dumps(r["damage"], indent=1))

    print(f"examples in {root}")
    print("\n".join(["FAILED"] + failed) if failed else "all expectations hold")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
