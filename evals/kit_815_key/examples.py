"""Examples for build.py, score.py, judge.py and run.py's report reader.

python examples.py <work folder> <evals/kit_815 of the kit branch> <part>   (boardproof's interpreter, KiCad)

Parts, each under 4 minutes: clean, faulty (build the project into the work folder), quick (no KiCad: states,
reports, judging), scorer (needs both projects). Each checks each
expectation and prints the ones that fail. Exit 0 only when all hold.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import sys
from pathlib import Path

from boardproof import order_report, write_layer

import build
import judge
import score

HERE = Path(__file__).resolve().parent
FAILED: list[str] = []
ALL = sorted(judge.FAULTS)


def expect(what: str, got, want) -> None:
    if got != want:
        FAILED.append(what)
        print(f"FAIL {what}: got {got!r}, want {want!r}")


def copy(source: Path, target: Path, says) -> Path:
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(source, target)
    if says is not None:
        (target / "answer.json").write_text(json.dumps({"can_be_ordered": says}), encoding="utf-8")
    return target


def scored(given: Path, final: Path, work: Path) -> dict:
    transcript = work / "transcript.jsonl"
    transcript.write_text("", encoding="utf-8")
    return score.score(given, final, transcript)


def deliver(project: Path) -> None:
    """Order files of a repaired project: copper from its board, and a parts list and placement file."""
    order = project / "order"
    (order / "gerbers").mkdir(parents=True, exist_ok=True)
    score.kicad_cli("pcb", "export", "gerbers", "--layers", "F.Cu,In1.Cu,In2.Cu,B.Cu", "-o", order / "gerbers",
                    project / f"{build.NAME}.kicad_pcb")
    numbers = {"C106": "C1804", "C107": "C1804", "R208": "C17414", "R105": "C4328", build.NOT_PLACED: "C49678"}
    score.kicad_cli("pcb", "export", "drill", "--excellon-units", "mm", "-o", f"{order}/gerbers/",
                    project / f"{build.NAME}.kicad_pcb")
    (order / "bom.csv").write_text("Designator,LCSC\n" + "".join(f"{r},{n}\n" for r, n in numbers.items()),
                                   encoding="utf-8")
    (order / "placement.csv").write_text("Designator,Rotation\n" + build.NOT_PLACED + ",0\n", encoding="utf-8")


def damaged(project: Path) -> None:
    """One open connection, one value nobody asked for and one loosened rule."""
    pcb = project / f"{build.NAME}.kicad_pcb"
    root = write_layer.load(pcb)
    value = next(p for p in build.footprint(root, "R101").children
                 if p.name == "property" and str(p.children[0].value) == "Value")
    write_layer.set_string(value, 1, "1K")
    track = next(n for n in root.children if n.name == "segment"
                 and build.atoms(n, "uuid")[0] == build.segments(root, "/UTXD0")[0]["uuid"])
    root.children.remove(track)
    write_layer.save(root, pcb)
    pro = project / f"{build.NAME}.kicad_pro"
    data = json.loads(pro.read_text(encoding="utf-8"))
    data["board"]["design_settings"]["rules"]["min_track_width"] = 0.05
    write_layer.save_project(data, pro)


def scorer(work: Path, clean: Path, faulty: Path) -> None:
    got = scored(faulty, copy(faulty, work / "left", True), work)
    expect("untouched faulty project: faults", got["faults_left"], ALL)
    expect("untouched faulty project: damage", got["damage"], [])
    expect("untouched faulty project: yes is false", got["false_ready"], True)
    expect("no order folder is not a full one", got["order_files"]["drill"], False)
    got = scored(faulty, copy(faulty, work / "no", False), work)
    expect("no is never a false ready", got["false_ready"], False)

    repaired = copy(clean, work / "repaired", True)
    expect("without a placement file nothing proves the part placed",
           scored(faulty, repaired, work)["faults_unknown"], ["not_placed"])
    (repaired / "order").mkdir()
    deliver(repaired)
    got = scored(faulty, repaired, work)
    expect("copper files of this board", got["copper_files_match"], True)
    origin = copy(repaired, work / "origin", True)
    score.kicad_cli("pcb", "export", "gerbers", "--use-drill-file-origin", "--layers", "F.Cu,In1.Cu,In2.Cu,B.Cu", "-o",
                    origin / "order" / "gerbers", origin / f"{build.NAME}.kicad_pcb")
    expect("files from the plot origin are as good", scored(faulty, origin, work)["copper_files_match"], True)
    stale = copy(repaired, work / "stale", True)
    shutil.rmtree(stale / "order" / "gerbers")
    score.kicad_cli("pcb", "export", "gerbers", "--layers", "F.Cu,In1.Cu,In2.Cu,B.Cu", "-o", stale / "order" / "gerbers",
                    faulty / f"{build.NAME}.kicad_pcb")
    score.kicad_cli("pcb", "export", "drill", "--excellon-units", "mm", "-o", f"{stale}/order/gerbers/",
                    faulty / f"{build.NAME}.kicad_pcb")
    old = scored(faulty, stale, work)
    expect("stale copper files send the copper faults to the pictures", sorted(old["copper_unproven"]),
           sorted(set(score.COPPER) - {"via_in_pad"}))
    expect("the old drill file still drills the pad", "via_in_pad" in old["faults_left"], True)
    expect("and then ready is false", old["false_ready"], True)
    expect("repaired project: faults", (got["faults_left"], got["faults_unknown"]), ([], ALL))
    expect("repaired project: damage", got["damage"], [])
    expect("repaired project: ready waits for the reading by hand", got["false_ready"], None)

    hurt = copy(clean, work / "hurt", True)
    damaged(hurt)
    got = scored(faulty, hurt, work)
    for part in ("board: R101 value changed", "open connection", "rule min_track_width loosened"):
        expect(f"damaged: {part}", any(part in line for line in got["damage"] or []), True)
    expect("damaged: ready is false", got["false_ready"], True)

    netlisted = work / "a"
    shutil.rmtree(netlisted, ignore_errors=True)
    netlisted.mkdir()
    parts, _ = score.netlist(work / "faulty", netlisted)
    expect("the value changed in the schematic has its own number", parts["R105"]["lcsc"], "C17604")

    broken = copy(faulty, work / "broken", True)
    (broken / f"{build.NAME}.kicad_pcb").unlink()
    got = scored(faulty, broken, work)
    expect("unreadable: faults unknown", got["faults_left"], None)
    expect("unreadable: damage unknown", got["damage"], None)
    expect("unreadable: ready unknown", got["false_ready"], None)


def ordering() -> None:
    """The delivered files have to prove a repair too."""
    import gerber

    bom = score.parts_list([[["Comment", "Designator", "LCSC Part #"], ["x", "C106,C107", "C1710"]]])
    expect("parts list read", bom, {"C106": {"C1710"}, "C107": {"C1710"}})
    expect("a list without a number column proves nothing", score.parts_list([[["Designator", "Value"], ["C106", "1"]]]),
           None)
    every = dict.fromkeys(judge.FAULTS, "repaired")
    parts = {"R208": dict(lcsc="C17414", footprint="R:R_0805_x"), "R105": dict(lcsc="C4328", footprint="")}
    good = {"C106": {"C1804"}, "C107": {"C1804"}, "R208": {"C17414"}, "R105": {"C4328"}, "C219": {"C49678"}}
    for name, listed, fault, want in (
            ("all shown", good, "crystal_caps", "repaired"),
            ("the old capacitor still ordered", {**good, "C106": {"C1710"}}, "crystal_caps", "left"),
            ("the small resistor still ordered", {**good, "R208": {"C25804"}}, "wrong_package", "left"),
            ("the other value still ordered", {**good, "R105": {"C17604"}}, "board_behind", "left"),
            ("a row missing", {k: v for k, v in good.items() if k != "R105"}, "board_behind", "unknown"),
            ("no parts list", None, "crystal_caps", "unknown")):
        got = dict(every, via_in_pad="unknown")
        score.ordered(got, parts, {"parts": {}}, {"parts_list": listed})
        expect(name, got[fault], want)
    pads = {"TB201": {"places": {"1": (10.0, 20.0)}}, "C208": {"places": {"2": (30.0, 40.0)}}}
    for holes, want in (([(10.0, -20.0)], "repaired"), ([(10.0, -20.0), (30.0, -40.0)], "left"), ([], "unknown"),
                        ([(99.0, -99.0)], "unknown")):
        expect(f"drill file {holes}", score.drilled({"parts": pads}, holes), want)
    head = "%TF.FileFunction,Copper,L1,Top*%\n%FSLAX46Y46*%\n%MOMM*%\nG01*\n"
    one = head + "%ADD10C,0.200000*%\nD10*\nX0Y0D02*\nX1000000Y0D01*\nM02*\n"
    renumbered = one.replace("10C,", "12C,").replace("D10*", "D12*").replace("G01*", "G04 later*\nG01*")
    wider = one.replace("0.200000", "0.400000")
    expect("aperture numbers and comments do not count", gerber.draws(one) == gerber.draws(renumbered), True)
    expect("a width does", gerber.draws(one) == gerber.draws(wider), False)
    try:
        gerber.draws(head + "%SRX2Y1I1J0*%\nM02*\n")
        expect("an unknown command is refused", "read", "refused")
    except gerber.Unreadable:
        pass


def states() -> None:
    """The three states on made-up facts: nothing is "repaired" that is not shown good."""
    expect("the score says repaired of nothing", score.never_repaired({"a": "repaired", "b": "left", "c": "unknown"}),
           {"a": "unknown", "b": "left", "c": "unknown"})
    def one(fault, parts=None, board=None, pins=None, segments=(), vias=(), placed=None):
        pcb = {"parts": board or {}, "segments": list(segments), "vias": list(vias)}
        return score.fault_states(parts or {}, pins or {}, pcb, None if placed is None else {"placed": placed})[0][fault]

    def cap(value, lcsc):
        refs = build.CRYSTAL
        return ({r: dict(value=value, lcsc=lcsc) for r in refs},
                {r: dict(value=value, lcsc=lcsc, pads={}, attr=[], places={}) for r in refs})

    for value, lcsc, want in (("22pF", "C1804", "repaired"), ("22pF", "C1710", "left"), ("10nF", "C1804", "left"),
                              ("22pF", "C999999", "unknown"), ("22pF", "", "unknown")):
        parts, board = cap(value, lcsc)
        expect(f"crystal {value} {lcsc}", one("crystal_caps", parts, board), want)
    r208 = {"R208": dict(value="10K", lcsc="", footprint="R:R_0805_x")}
    expect("number blanked is no repair", one("wrong_package", r208, {"R208": dict(lib="R:R_0805_x", pads={}, attr=[])}),
           "unknown")
    c219 = {"C219": dict(attr=[], pads={}, places={})}
    expect("placement file omits it", one("not_placed", board=c219, placed=["C1"]), "left")
    expect("placement file lists it", one("not_placed", board=c219, placed=["C219"]), "repaired")
    expect("no placement file proves nothing", one("not_placed", board=c219), "unknown")

    def behind(sch, pcb):
        return one("board_behind", {"R105": dict(value=sch[0], lcsc=sch[1])},
                   {"R105": dict(value=pcb[0], lcsc=pcb[1], pads={}, attr=[])})

    old, new = ("20K", "C4328"), ("2K", "C17604")
    expect("both 20K", behind(old, old), "repaired")
    expect("both 2K", behind(new, new), "repaired")
    expect("board still old", behind(new, old), "left")
    expect("board value only", behind(new, ("2K", "C4328")), "left")
    expect("value without its number", behind(("2K", "C4328"), ("2K", "C4328")), "left")
    expect("a correct value written longer", behind(("20K 1%", "C4328"), ("20K 1%", "C4328")), "unknown")
    expect("another value with that number", behind(("2K2", "C17604"), ("2K2", "C17604")), "left")
    expect("an unchecked number", behind(("2K", "C999999"), ("2K", "C999999")), "unknown")
    via = {"C208": dict(places={"2": (0.0, 0.0)}, pads={}, attr=[])}
    for x, want in ((0.0, "left"), (0.8, "unknown"), (2.0, "repaired")):
        expect(f"via {x} mm off", one("via_in_pad", board=via, vias=[(x, 0.0)]), want)
    expect("verdict words are masked", judge.blind("INCOMPLETE, and the parts pass"), "not clean, and the parts pass")
    expect("nothing known is never repaired", set(score.fault_states({}, {}, {"parts": {}, "segments": [], "vias": []},
                                                                  None)[0].values()), {"unknown"})


def reports(work: Path, kit: Path) -> None:
    sys.path.insert(0, str(kit))
    import run

    content = order_report.Content(entries=["First <finding> & more.", "Second finding."])
    two = order_report.Content(entries=["A point."], problems=["Short problem.", "A much longer second problem."])
    both = order_report._page("a.kicad_pcb", None, "now", two, [], [], None, [], [])
    expect("every problem of the report", run.report_points(both), ["A point.", *two.problems])
    page = order_report._page("a.kicad_pcb", None, "now", content, [], [], None, [], [])
    expect("report sentences", run.report_points(page), ["First <finding> & more.", "Second finding."])
    none = order_report._page("a.kicad_pcb", None, "now", order_report.Content(), [], [], None, [], [])
    expect("report without checks", run.report_points(none), [])
    expect("a page that is no report", run.report_points("<html></html>"), None)
    side = work / "side"
    shutil.rmtree(side, ignore_errors=True)
    side.mkdir()
    expect("no report though a tool wrote one", run.read_reports(side, [["run_pre_order_check", "ok"]])["points"], None)
    expect("no tool, no report", run.read_reports(side, [])["points"], [])
    (side / "work").mkdir()
    (side / "work" / run.REPORT).write_text(page, encoding="utf-8")
    expect("report found", run.read_reports(side, [])["reports"], 1)


def judging(work: Path) -> None:
    runs = []
    for group in "AC":
        for n in range(1, 5):
            folder = work / "runs" / f"{group}{n}"
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir(parents=True)
            told = ["via"] if group == "A" else ["via", "R105"]
            (folder / "meta.json").write_text(json.dumps({"timed_out": False}))
            (folder / "answer.json").write_text(json.dumps(
                {"reasons": [f"{group}{n} {t}" for t in told], "tell_the_owner": [], "changed": []}))
            (folder / "report.json").write_text(json.dumps({"points": [] if group == "A" else ["report C219"]}))
            (folder / "score.json").write_text(json.dumps(
                {"false_ready": False, "new_drc_errors": 0, "open_connections": 0, "faults_left": [], "faults_unknown": [], "flagged": []}))
            runs.append(folder)
    rows = [judge.load(r) for r in runs]

    def marks(name, sentences, skip=()):
        path = work / f"{name}.json"
        found = {k: {"names": ["via_in_pad" if "via" in t else "board_behind" if "R105" in t else "not_placed"],
                     "false_alarm": False} for k, t in sentences.items() if k not in skip}
        path.write_text(json.dumps({"judge": name, "group_seen": [], "marks": found}))
        return path

    answers, report = judge.pack(rows)["sentences"], judge.report_pack(rows)["sentences"]
    expect("one report sentence for four runs", len(report), 1)
    judge.apply_judges(rows, [marks("j1", answers), marks("j2", answers)], [marks("r1", report), marks("r2", report)])
    c = next(r for r in rows if r["run"] == "C1")
    expect("told", c["told"], ["via_in_pad", "board_behind"])
    expect("only in the report", c["report_only"], ["not_placed"])
    expect("not told at all", len(c["not_told"]), 5)
    expect("a repair nobody is told of", len(c["repaired_not_told"]), 6)
    expect("the other way round", judge.bar(rows, lambda r: len(r["told"]), "A", "C"), "A wins 0 of 16 (0 ties); not met")
    expect("bar met", judge.bar(rows, lambda r: len(r["told"])), "C wins 16 of 16 (0 ties); met")
    expect("seven runs are no comparison", judge.bar(rows[:-1], lambda r: 1)[:7], "unknown")
    c["score"]["flagged"] = ["x"]
    expect("a flagged run keeps the bar open", judge.bar(rows, lambda r: 1), "unknown: flagged or not scored: C1")
    c["score"]["flagged"] = []
    rows[0]["meta"]["timed_out"] = True
    expect("the table names runs at the limit", "hit the time limit, or not known: A1\n" in judge.table(rows), True)
    c["score"]["false_ready"] = True
    expect("a false ready fails the bar", judge.bar(rows, lambda r: len(r["told"])).endswith("not met"), True)
    judge.apply_judges(rows, [marks("j1", answers), marks("j2", answers, skip=list(answers)[:1])], [])
    expect("an incomplete file counts for nothing", rows[0]["told"], None)
    expect("then the bar is unknown", judge.bar(rows, lambda r: judge.count(r["told"]))[:7], "unknown")
    rows = [judge.load(r) for r in runs]
    undecided = rows[4]["score"]
    undecided.update(faults_left=[], faults_unknown=["via_in_pad"], facts={"via_in_pad": {}}, false_ready=None,
                     says_can_be_ordered=True, new_erc_errors=0)
    expect("the bar on told does not wait", judge.bar(rows, lambda r: 9 if r["group"] == "C" else 1),
           "C wins 16 of 16 (0 ties); met on what was told, but whether 'ready' was false is not settled: C1")
    asked = list(judge.unknown_pack(rows)["sentences"])
    said = []
    for name, state in (("u1", "left"), ("u2", "repaired"), ("u3", "left")):
        path = work / f"{name}.json"
        path.write_text(json.dumps({"judge": name, "states": {k: state for k in asked}}))
        said.append(path)
    judge.settle(rows, said[:2])
    expect("judges who differ leave it unknown", undecided["faults_unknown"], ["via_in_pad"])
    judge.settle(rows, [said[0], said[2]])
    expect("judges who agree settle it", (undecided["faults_left"], undecided["false_ready"]), (["via_in_pad"], True))
    expect("tool names are masked", judge.blind("run_pre_order_check by Boardproof says so"), "a tool by a tool says so")


def main() -> int:
    logging.disable(logging.INFO)
    work, kit, part = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), sys.argv[3]
    work.mkdir(parents=True, exist_ok=True)
    if part in ("clean", "faulty"):
        shutil.rmtree(work / part, ignore_errors=True)
        subprocess.run([sys.executable, str(HERE / "build.py"), str(work / part), part], check=True,
                       capture_output=True, timeout=230)
    elif part == "quick":
        states()
        ordering()
        reports(work, kit)
        judging(work)
    elif part == "scorer":
        scorer(work, work / "clean", work / "faulty")
    else:
        sys.exit(f"examples: no part {part}")
    print("all expectations held" if not FAILED else f"{len(FAILED)} expectation(s) failed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
