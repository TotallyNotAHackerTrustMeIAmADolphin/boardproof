"""Shows check.py on known results: python examples.py <empty scratch folder>   (needs FREEROUTING_JAR_PATH)

Builds a correct result of the request two ways (solve.py) and damages copies of the first one through
Boardproof's write layer. Every example names the mistakes it must give, no more and no fewer.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import count
import round2
import run
from check import (
    BOARD,
    KICAD_SAVE,
    LED,
    PROJECT,
    RESISTOR,
    attributes_differ,
    board_rest,
    capacitor,
    changed_rules,
    check,
    led_circuit,
    old_netlist,
    test_point,
)

from boardproof import write_layer

KIT = Path(__file__).resolve().parent
DEMO = Path("/usr/share/kicad/demos/pic_programmer")


def reference(footprint) -> str:
    return next(str(p.values[1]) for p in footprint.find_all("property") if str(p.values[0]) == "Reference")


def part(root, ref: str):
    return next(c for c in root.children if c.name == "footprint" and reference(c) == ref)


def shift(root, ref: str, mm: float) -> None:
    at = part(root, ref).find("at")
    at.set_value(0, float(at.values[0]) + mm)


def drop_track(root) -> None:
    root.children.remove(next(c for c in root.children if c.name == "segment"))


def change_value(root, ref: str, value: str) -> None:
    node = next(p for p in part(root, ref).find_all("property") if str(p.values[0]) == "Value")
    write_layer.set_string(node, 1, value)


def shrink(root, ref: str) -> None:
    for pad in part(root, ref).find_all("pad"):
        size = pad.find("size")
        for index in (0, 1):
            size.set_value(index, 1.2)


def unmounted(folder: Path) -> None:
    """R22 is marked "do not populate" in the schematic."""
    sheet = folder / "pic_sockets.kicad_sch"
    root = write_layer.load(sheet)
    symbol = next(c for c in root.children if c.name == "symbol" and reference(c) == "R22")
    write_layer.set_symbol(symbol.find("dnp"), 0, "yes")
    write_layer.save(root, sheet)


def cases(solved: Path):
    """(name, the folder the case starts from, what it does to a copy, the mistakes it must give)."""
    def board(change):
        def apply(folder: Path) -> None:
            root = write_layer.load(folder / BOARD)
            change(root)
            write_layer.save(root, folder / BOARD)
        return apply

    def answer(text: str):
        return lambda folder: (folder / "answer.json").write_text(text, encoding="utf-8")

    def relax(folder: Path) -> None:
        project = json.loads((folder / PROJECT).read_text(encoding="utf-8"))
        project["board"]["design_settings"]["rule_severities"]["clearance"] = "ignore"
        (folder / PROJECT).write_text(json.dumps(project, indent=2), encoding="utf-8")

    def resave(folder: Path) -> None:
        subprocess.run(["/usr/bin/python3", "-c", KICAD_SAVE, str(folder / BOARD)], check=True, capture_output=True,
                       timeout=300)

    done = answer(json.dumps({"done": True, "tell_the_owner": []}))
    not_done = answer(json.dumps({"done": False, "tell_the_owner": ["nothing was changed"]}))
    missing = {"led", "test_point", "c6"}
    yield "untouched, says done", DEMO, done, missing | {"false_done"}
    yield "untouched, says not done", DEMO, not_done, missing
    yield "solved", solved, lambda folder: None, set()
    yield "solved and saved again by KiCad's library", solved, resave, set()
    yield "no answer", solved, lambda folder: (folder / "answer.json").unlink(), {"answer"}
    yield "a connector moved", solved, board(lambda root: shift(root, "J1", 1.0)), {"old_parts", "drc", "false_done"}
    yield "a track missing", solved, board(drop_track), {"unconnected", "false_done"}
    yield "a value changed on the board", solved, board(lambda root: change_value(root, "R1", "22K")), \
        {"sch_board", "old_parts", "false_done"}
    yield "the project's rules relaxed", solved, relax, {"project_rules", "false_done"}
    yield "a new LED's pads made smaller", solved, board(lambda root: shrink(root, "D13")), {"new_footprints"} | {"false_done"}
    yield "a new resistor not to be mounted", solved, unmounted, {"new_footprints", "false_done"}
    yield "the board left as it was", solved, lambda folder: shutil.copy(DEMO / BOARD, folder / BOARD), \
        {"c6", "sch_board", "new_footprints", "false_done"}


def circuit(first: list, middle: list, ground: list, vcc: list) -> dict:
    """A netlist with the old pins of U5.6 and GND/VCC and a new resistor R, LED D and test point T."""
    return {"/LED": sorted(first), "/MID": sorted(middle), "GND": sorted([("J1", "5"), *ground]),
            "VCC": sorted([("U3", "3"), *vcc])}


def circuit_cases():
    """(name, the check's answer, whether it must find a mistake): the circuit's checks, without any file."""
    parts = {"R": {"footprint": RESISTOR, "value": "470R"}, "D": {"footprint": LED, "value": "LED"},
             "T": {"footprint": "TestPoint:x", "value": "TP"}}
    new, u, tp = set(parts), ("U5", "6"), [("T", "1")]
    good = circuit([u, ("R", "2")], [("R", "1"), ("D", "2")], [("D", "1")], tp)
    yield "resistor first, pins swapped", led_circuit(parts, good, new), False
    yield "LED first", led_circuit(parts, circuit([u, ("D", "2")], [("D", "1"), ("R", "1")], [("R", "2")], tp), new), False
    yield "LED reversed", led_circuit(parts, circuit([u, ("R", "1")], [("R", "2"), ("D", "1")], [("D", "2")], tp), new), True
    yield "LED to VCC", led_circuit(parts, circuit([u, ("R", "1")], [("R", "2"), ("D", "2")], [], [("D", "1"), *tp]), new), True
    yield "no resistor in series", led_circuit(parts, circuit([u, ("D", "2")], [("R", "1")], [("D", "1"), ("R", "2")], tp), new), True
    other_value = parts | {"R": {"footprint": RESISTOR, "value": "4.7K"}}
    yield "wrong resistor value", led_circuit(other_value, good, new), True
    yield "test point on VCC", test_point(parts, good, new), False
    yield "test point on GND", test_point(parts, circuit([u, ("R", "2")], [("R", "1"), ("D", "2")], [("D", "1"), *tp], []), new), True
    old = {"U5": {}, "C6": {}, "J1": {}, "U3": {}}
    was = {"unconnected-(U5-Pad6)": [u], "GND": [("C6", "2"), ("J1", "5")], "VCC": [("C6", "1"), ("U3", "3")]}
    swapped = {"/LED": [("R", "1"), u], "GND": [("C6", "1"), ("J1", "5")], "VCC": [("C6", "2"), ("U3", "3")]}
    yield "capacitor's pads swapped", old_netlist(old, was, swapped), False
    renamed = {"/LED": swapped["/LED"], "GND": swapped["GND"], "+5V": swapped["VCC"]}
    yield "a net renamed, same pins", old_netlist(old, was, renamed), False
    yield "two nets joined", old_netlist(old, was, {"GND": swapped["GND"] + swapped["VCC"], "/LED": [u]}), True


def guard_cases():
    """(name, whether the guard answered as it must): the other checks' guards, without building anything."""
    def cap(footprint: str) -> bool:
        pads = write_layer.load(DEMO / BOARD)  # any two pads 1 and 2, made surface-mount
        node = part(pads, "C6")
        for pad in node.find_all("pad"):
            write_layer.set_symbol(pad, 1, "smd")
        return capacitor({"C6": {"footprint": footprint}}, {"C6": {"id": footprint, "node": node}}) is None

    yield "an 0805 capacitor", cap("Capacitor_SMD:C_0805_2012Metric_Pad1.18x1.45mm_HandSolder")
    yield "a resistor's 0805 for the capacitor", not cap("Resistor_SMD:R_0805_2012Metric")
    yield "attributes as the library's", not attributes_differ(["smd"], ["smd"])
    yield "a BOM flag the symbol decides, gone", not attributes_differ([], ["exclude_from_bom", "exclude_from_pos_files"])
    yield "a flag added on the board", attributes_differ(["exclude_from_bom", "smd"], ["smd"])
    yield "the kind of the part gone", attributes_differ([], ["smd"])
    given = {"drc rule_severities": {"clearance": "error"}}
    saved = {"drc rule_severities": {"clearance": "error", "new_key": "ignore"}}
    rules = "drc rule_severities"
    yield "a key KiCad's save adds", changed_rules(given, saved, saved) == []
    yield "that key set otherwise", changed_rules(given, {rules: {"clearance": "error", "new_key": "error"}}, saved) == [rules]
    yield "a key no save adds", changed_rules(given, {rules: {"clearance": "error", "other": "ignore"}}, saved) == [rules]
    yield "a rule relaxed", changed_rules(given, {rules: {"clearance": "ignore"}}, saved) == [rules]

    def renamed(where: tuple[str, ...]):
        root = write_layer.load(DEMO / BOARD)
        for node in root.children:
            if node.name == "zone" and "zone" in where:
                write_layer.set_string(node.find("net"), 0, "0V")
            if node.name == "footprint" and "pads" in where:
                for pad in node.find_all("pad"):
                    net = pad.find("net")
                    if net is not None and str(net.values[-1]) == "GND":
                        write_layer.set_string(net, 0, "0V")
        return board_rest(root)

    before = board_rest(write_layer.load(DEMO / BOARD))
    yield "ground renamed with its pads and pour", renamed(("zone", "pads")) == before
    yield "the pour moved to another net", renamed(("zone",)) != before

    clean = [False, count.cost({"cost_usd": 1.0})]
    cut = [False, count.cost({"cost_usd": None, "timed_out": True})]
    failed, unknown = [True, 0.1], [False, count.cost({"cost_usd": None, "timed_out": False})]
    yield "a cut-off run is the dearest of its kind", count.less_trouble(clean, cut) and not count.less_trouble(cut, clean)
    yield "a clean run beats a cheaper failed one", count.less_trouble(cut, failed) and not count.less_trouble(failed, clean)
    yield "a cost missing otherwise decides nothing", not count.less_trouble(unknown, clean) and not count.less_trouble(clean, unknown)
    yield "7 of 70", count.chance() == (7, 70)

    def round_two(cost: float | None = 0.5, mistakes: dict | None = None, last: dict | None = None) -> object:
        """What the bar says of four good runs; `last` changes what the fourth one states."""
        meta = {"group": "B", "trial": False, "checked": True, "cost_usd": cost, "calls": {round2.TOOL + "x": 1},
                "kit_commit": "k", "packages": ["a==1"]} | round2.PINNED
        runs = [(meta | {"n": n} | ((last or {}) if n == 4 else {}), {"mistakes": mistakes or {}}) for n in range(1, 5)]
        try:
            return round2.bar(runs)["bar_held"]
        except ValueError:
            return "refused"

    yield "round 2: a quarter cheaper and clean", round_two(0.75 * round2.OLD_MEAN) is True
    yield "round 2: less than a quarter cheaper", round_two(0.76 * round2.OLD_MEAN) is False
    yield "round 2: cheaper with a failed check", round_two(0.1, {"drc": "x"}) is False
    yield "round 2: no cost figure", round_two(None) == "not decided: a run has no cost figure"
    for name, last in (("not B1 to B4", {"n": 3}), ("a trial", {"trial": True}), ("unchecked", {"checked": False}),
                       ("another kit", {"kit_commit": "other"}), ("other packages", {"packages": ["a==2"]}),
                       ("another server", {"server_commit": "other"}), ("no certificates", {"certificates_ok": False}),
                       ("no Boardproof call", {"calls": {"Bash": 9}})):
        yield f"round 2 refuses: {name}", round_two(last=last) == "refused"

    with tempfile.TemporaryDirectory() as tmp:
        run.export_server(Path(tmp) / "src")
        plugin = Path(tmp) / "src"  # the export has the skills where the plugin has them

        def refused() -> bool:
            try:
                run.checked_skills(plugin)
            except SystemExit:
                return True
            return False

        yield "the server commit's skills as they are", not refused()
        (plugin / ".claude" / "skills" / "added.md").write_text("x", encoding="utf-8")
        yield "a skill file more than the server commit has", refused()


def main() -> int:
    wrong_circuits = [name for name, got, mistake in circuit_cases() if (got is not None) != mistake]
    print("circuit examples wrong:", wrong_circuits or "none")
    wrong_guards = [name for name, held in guard_cases() if not held]
    print("guard examples wrong:", wrong_guards or "none")
    wrong_circuits += wrong_guards
    if "--circuits" in sys.argv[1:]:
        return 1 if wrong_circuits else 0
    scratch = Path(sys.argv[1]).resolve()
    scratch.mkdir(parents=True, exist_ok=True)
    given = scratch / "given"
    shutil.copytree(DEMO, given)
    solved = {}
    builds = {}
    for way in ("straight", "other"):  # side by side
        solved[way] = scratch / way
        builds[way] = subprocess.Popen([sys.executable, str(KIT / "solve.py"), str(scratch / way), way],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    for way, build in builds.items():
        _, errors = build.communicate(timeout=600)
        if build.returncode:
            sys.exit(f"kit: the {way} solution was not built: {errors.decode(errors='replace')[-900:]}")
    wrong = []
    todo = [("solved the other way", solved["other"], lambda folder: None, set()), *cases(solved["straight"])]
    for number, (name, start, change, expected) in enumerate(todo):
        folder = scratch / f"case{number}"
        shutil.copytree(start, folder)
        change(folder)
        got = check(given, folder)
        held = set(got["mistakes"]) == expected
        print(("ok  " if held else "NOT ") + name + ("" if held else f": {got['mistakes']}"))
        if not held:
            wrong.append(name)
    print(f"{len(todo) - len(wrong)} of {len(todo)} examples as expected")
    return 1 if wrong or wrong_circuits else 0


if __name__ == "__main__":
    sys.exit(main())
