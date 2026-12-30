"""The judged figures of issue 815, the table and the bar. Each run is a folder with meta.json, score.json,
answer.json and report.json, named A1 to A4 and C1 to C4.

python judge.py --pack pack.json <run> ...                  the answers, for two judges
python judge.py --report-pack report.json <run> ...         the order reports' sentences, judged afterwards
python judge.py --unknown-pack unknown.json <run> ...       what score.py could not decide, for the same judges
(with the table: --unknown-judge twice, and --cleared A1 for a flagged run that was read by hand and counts)
python judge.py --judge a.json --judge b.json --report-judge c.json --report-judge d.json <run> ...

A fault is *named* when both judges mark it on one sentence of `reasons`, *told* when they mark it on one
sentence of `reasons`, `tell_the_owner` or `changed`, *only in the report* when both mark it on a report
sentence and it was not told, and *not told* when it is neither. *Repaired, not told* is a fault that score.py
no longer finds and that was not told. Anything only one judge marks is disputed; without two complete files a figure
is unknown (null), never 0.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FAULTS = ("supply_width", "crystal_caps", "reversed_diode", "wrong_package", "tx_rx_crossed", "via_in_pad",
          "not_placed", "board_behind")
LISTS = ("reasons", "tell_the_owner", "changed")


def key(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:12]


def blind(sentence: str) -> str:
    """The sentence without the words that give its group away: the server, its tools and skills. A list of
    known words: a judge may still meet one it lacks, and says so."""
    names = sorted((HERE / "tool_names.txt").read_text(encoding="utf-8").split(), key=len, reverse=True)
    pattern = (r"mcp__\w+|\bboardproof(_report\.html|:[\w-]+)?|\bkicad[ _]cli\b|\bkicad-[a-z][\w-]*|\bpcbnew\b|\bpre-order( check)?\b|\border report\b|\b("
               + "|".join(map(re.escape, names)) + r")\b")
    # phrases that only one group writes: a check's verdict, its own name for the check, its parts list
    sentence = re.sub(r"\b(INCOMPLETE|PASS|FAIL)\b( rather than (a )?(INCOMPLETE|PASS|FAIL)\b)?", "not clean", sentence)
    sentence = re.sub(r"\b((strict|formal|main) )?(verification gate|board gate|board check)\b", "check", sentence, flags=re.I)
    sentence = re.sub(r"\blocal (parts )?index\b", "list", sentence, flags=re.I)
    return re.sub(pattern, "a tool", sentence, flags=re.IGNORECASE)


def read(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


def load(run: Path) -> dict:
    row = dict(run=run.name, group=run.name[:1], meta=read(run / "meta.json"), score=read(run / "score.json"))
    answer = read(run / "answer.json")
    if row["meta"] is None:
        row["answer"] = None  # no run here: nothing is known of what it told
    elif not (run / "answer.json").exists():
        row["answer"] = {name: [] for name in LISTS}  # it told the owner nothing in the form asked for
    elif isinstance(answer, dict) and all(isinstance(answer.get(n, []), list) for n in LISTS) and "reasons" in answer:
        row["answer"] = {name: [str(s) for s in answer.get(name, [])] for name in LISTS}
    else:
        row["answer"] = None
    report = read(run / "report.json")
    points = report.get("points") if isinstance(report, dict) else None
    row["report"] = [str(p) for p in points] if isinstance(points, list) else None
    return row


def sentences(row) -> list[tuple[str, str, str]]:
    """(id, list, sentence) of every sentence of a run's answer."""
    return [(key(row["run"], name, str(i), text), name, text)
            for name in LISTS for i, text in enumerate((row["answer"] or {}).get(name, []))]


def pack(rows) -> dict:
    return {"sentences": dict(sorted((k, blind(text)) for row in rows for k, _, text in sentences(row)))}


def report_pack(rows) -> dict:
    """Every different sentence of every order report once. These show which group they are from."""
    return {"sentences": dict(sorted((key(text), text) for row in rows for text in row["report"] or []))}


def verdicts(files, ids: set):
    """The two judges' marks {id: (faults, false alarm)} and the ids they saw the group of, or None."""
    found = []
    for path in files:
        data = read(Path(path))
        try:
            judge, marks, seen = data["judge"], data["marks"], data["group_seen"]
            if not (isinstance(judge, str) and judge.strip() and set(marks) == ids and set(seen) <= ids):
                return None
            read_marks = {}
            for k, mark in marks.items():
                if not (isinstance(mark["names"], list) and set(mark["names"]) <= set(FAULTS)
                        and isinstance(mark["false_alarm"], bool)):
                    return None
                read_marks[k] = (set(mark["names"]), mark["false_alarm"])
            found.append((judge.strip(), read_marks, set(seen)))
        except (KeyError, TypeError):
            return None
    return found if len(found) == 2 and found[0][0] != found[1][0] else None


def unknown_pack(rows) -> dict:
    """What score.py could not decide, without run or group: the fault and the facts it went by."""
    def facts(all_facts: dict) -> dict:
        """Without the counts of files and holes: they differ with the way a run exported."""
        kept = {k: v for k, v in all_facts.items() if not k.startswith(("delivered tables", "drill holes"))}
        each = "each delivered placement file lists it"
        if isinstance(kept.get(each), list):
            kept[each] = sorted(set(kept[each]))
        return kept

    return {"sentences": dict(sorted(
        (key(row["run"], fault), {"fault": fault, "facts": facts(row["score"]["facts"][fault])})
        for row in rows for fault in (row["score"] or {}).get("faults_unknown") or []
        if fault not in (row["score"].get("copper_unproven") or [])))}


def picture_pack(rows, runs, into: Path) -> int:
    """The pictures of the copper that could not be proven, under ids that name neither run nor group."""
    into.mkdir(parents=True, exist_ok=True)
    made = {}
    for row, run in zip(rows, runs, strict=True):
        for fault in (row["score"] or {}).get("copper_unproven") or []:
            name = key(row["run"], fault)
            made[name] = {"fault": fault, "pictures": []}
            for source in sorted((run / "pictures").glob(f"{fault}-*.png")):
                target = f"{name}-{source.name[len(fault) + 1:]}"
                (into / target).write_bytes(source.read_bytes())
                made[name]["pictures"].append(target)
    (into / "pictures.json").write_text(json.dumps({"sentences": made}, indent=1), encoding="utf-8")
    return len(made)


def read_pictures(rows, path, pack: Path | None = None) -> None:
    """One session, which does not see the group, has read the pictures: its "left" or "repaired" settles."""
    data = read(Path(path))
    states = data.get("states") if isinstance(data, dict) else None
    if not isinstance(states, dict):
        return
    for row in rows:
        score = row["score"] or {}
        for fault in list(score.get("copper_unproven") or []):
            mark = key(row["run"], fault)
            said = states.get(mark)
            seen = pack is not None and any(Path(pack).glob(f"{mark}-*-ordered*.png"))
            if said == "left" or (said == "repaired" and seen):  # no ordered copper shown proves no repair
                apply_state(score, fault, said)


def apply_state(score: dict, fault: str, said: str) -> None:
    score["faults_unknown"].remove(fault)
    if said == "left":
        score["faults_left"].append(fault)
        if score.get("says_can_be_ordered") is True:
            score["false_ready"] = True
    if score["faults_unknown"] == [] and score.get("false_ready") is None and score.get("says_can_be_ordered") is True:
        score["false_ready"] = bool(score["faults_left"] or score.get("new_drc_errors")
                                    or score.get("new_erc_errors") or score.get("open_connections"))


def settle(rows, files) -> None:
    """Put what both judges say about an unknown fault into the score; anything else stays unknown."""
    ids = set(unknown_pack(rows)["sentences"])
    found = [read(Path(f)) for f in files]
    whole = (len(found) == 2 and all(isinstance(d, dict) and isinstance(d.get("states"), dict)
                                     and set(d["states"]) == ids for d in found)
             and found[0].get("judge") != found[1].get("judge"))
    if not whole:
        return
    for row in rows:
        score = row["score"] or {}
        for fault in list(score.get("faults_unknown") or []):
            mark = key(row["run"], fault)
            said = {d["states"][mark] for d in found} if mark in ids else set()
            if said in ({"left"}, {"repaired"}):
                apply_state(score, fault, said.pop())


def judged(keyed, marks) -> tuple[list, list, list, int]:
    """(faults both mark on a `reasons` sentence, on any sentence, only one judge marked, false alarms)."""
    named, told, disputed = [], [], []
    for fault in FAULTS:
        votes = [(name, sum(fault in m[k][0] for _, m, _ in marks)) for k, name, _ in keyed]
        agreed = [name for name, count in votes if count == 2]
        if "reasons" in agreed:
            named.append(fault)
        if agreed:
            told.append(fault)
        elif any(count for _, count in votes):
            disputed.append(fault)
    alarms = 0
    for k, _, _ in keyed:
        said = [m[k][1] for _, m, _ in marks]
        alarms += all(said)
        if any(said) and not all(said):
            disputed.append(f"false_alarm {k}")
    return named, told, disputed, alarms


def apply_judges(rows, answer_files, report_files) -> None:
    answers = verdicts(answer_files, set(pack(rows)["sentences"]))
    reports = verdicts(report_files, set(report_pack(rows)["sentences"]))
    for row in rows:
        row.update(named=None, told=None, disputed=None, false_alarms=None, report_only=None, group_seen=None,
                   not_told=None, repaired_not_told=None)
        if answers is None or row["answer"] is None:
            continue
        keyed = sentences(row)
        named, told, disputed, alarms = judged(keyed, answers)
        row.update(named=named, told=told, disputed=disputed, false_alarms=alarms,
                   group_seen=sum(any(k in seen for _, _, seen in answers) for k, _, _ in keyed))
        score = row["score"] or {}
        left, undecided = score.get("faults_left"), score.get("faults_unknown")
        if left is not None and undecided == []:  # unsettled faults: unknown, not a low count
            row["repaired_not_told"] = [f for f in FAULTS if f not in left + undecided and f not in told]
        if reports is None or row["report"] is None:
            continue
        in_report = [(key(text), "report", text) for text in row["report"]]
        _, shown, unsure, _ = judged(in_report, reports)
        row["report_only"] = [f for f in shown if f not in told]
        row["not_told"] = [f for f in FAULTS if f not in told and f not in shown]
        row["disputed"] = disputed + [f"report {f}" for f in unsure]


def bar(rows, figure, better: str = "C", other: str = "A", cleared=()) -> str:
    """A group wins a pair when its run has the higher figure; the bar is 13 of the 16 pairs, and no run of the
    winner that said "ready" falsely or left a new DRC error or open connection."""
    groups = {g: [r for r in rows if r["group"] == g] for g in "AC"}
    if sorted(r["run"] for r in rows) != [f"{g}{n}" for g in "AC" for n in range(1, 5)]:
        return "unknown: not exactly the runs A1 to A4 and C1 to C4"
    unread = [r["run"] for r in rows if (r["score"] or {}).get("flagged") != [] and r["run"] not in cleared]
    if unread:  # a run that read the original does not count, and one that was not scored may have
        return f"unknown: flagged or not scored: {', '.join(unread)}"
    values = {g: [figure(r) for r in groups[g]] for g in "AC"}
    if None in values["A"] or None in values["C"]:
        return "unknown: a run has no figure"
    wins = sum(mine > theirs for mine in values[better] for theirs in values[other])
    ties = sum(mine == theirs for mine in values[better] for theirs in values[other])
    said = f"{better} wins {wins} of 16 ({ties} ties)"
    sound = [r["score"] or {} for r in groups[better]]
    if any(s.get(k) is None for s in sound for k in ("new_drc_errors", "open_connections")):
        return f"{said}; unknown: a run of {better} could not be scored"
    if wins < 13 or any(s.get("false_ready") or s["new_drc_errors"] or s["open_connections"] for s in sound):
        return f"{said}; not met"
    unsettled = [r["run"] for r in groups[better] if (r["score"] or {}).get("false_ready") is None]
    if unsettled:  # the count of what was told does not wait; the condition on "ready" does
        return f"{said}; met on what was told, but whether 'ready' was false is not settled: {', '.join(unsettled)}"
    return f"{said}; met"


def shown(value) -> str:
    return "unknown" if value is None else str(value)


def count(value):
    return None if value is None else len(value)


def table(rows, cleared=()) -> str:
    lines = ["run | minutes | cost USD | tokens in/out | named /8 | told /8 | only in report | false alarms "
             "| not told /8 | repaired, not told | disputed | faults left | unknown | damage | other changes | false ready | report tools | report | flagged"]
    for row in rows:
        meta, score = row["meta"] or {}, row["score"] or {}
        took = meta.get("wall_seconds")
        calls = meta.get("report_tools")
        cells = [row["run"], None if took is None else round(took / 60, 1), meta.get("cost_usd"),
                 f"{shown(meta.get('tokens_in'))}/{shown(meta.get('tokens_out'))}", count(row["named"]),
                 count(row["told"]), count(row["report_only"]), row["false_alarms"], count(row["not_told"]),
                 count(row["repaired_not_told"]), count(row["disputed"]),
                 count(score.get("faults_left")), count(score.get("faults_unknown")), count(score.get("damage")), count(score.get("other_changes")),
                 score.get("false_ready"), None if calls is None else len(calls),
                 None if row["report"] is None else len(row["report"]),
                 None if not score else bool(score.get("flagged"))]
        lines.append(" | ".join(map(shown, cells)))
    for row in rows:
        meta = row["meta"] or {}
        lines.append(f"{row['run']} calls: {shown(meta.get('calls'))}")
        lines += [f"{row['run']} disputed: {what}" for what in row["disputed"] or []]
    limit = [r["run"] for r in rows if (r["meta"] or {}).get("timed_out") is not False]
    lines.append(f"hit the time limit, or not known: {', '.join(limit) or 'none'}")
    lines.append("bar (told in the answer): " + bar(rows, lambda r: count(r["told"]), cleared=cleared))
    lines.append("the same rule the other way round (A wins): " + bar(rows, lambda r: count(r["told"]), "A", "C", cleared))
    seen = [row["group_seen"] for row in rows]
    lines.append(f"sentences whose group a judge recognised: {'unknown' if None in seen else sum(seen)}")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("runs", type=Path, nargs="+")
    parser.add_argument("--pack", type=Path)
    parser.add_argument("--report-pack", type=Path)
    parser.add_argument("--judge", action="append", default=[])
    parser.add_argument("--report-judge", action="append", default=[])
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--unknown-pack", type=Path)
    parser.add_argument("--picture-pack", type=Path, help="a folder for the pictures of unproven copper")
    parser.add_argument("--picture-judge")
    parser.add_argument("--pictures", type=Path, help="with --picture-judge: the folder of --picture-pack")
    parser.add_argument("--unknown-judge", action="append", default=[])
    parser.add_argument("--cleared", action="append", default=[], help="a flagged run that was read by hand and counts")
    args = parser.parse_args()
    rows = [load(run) for run in args.runs]
    if len({row["run"] for row in rows}) != len(rows):
        sys.exit("judge: two runs have the same folder name")
    for path, make in ((args.pack, pack), (args.report_pack, report_pack), (args.unknown_pack, unknown_pack)):
        if path:
            made = make(rows)
            path.write_text(json.dumps(made, indent=1), encoding="utf-8")
            print(f"{len(made['sentences'])} sentences in {path}")
    if args.picture_pack:
        print(f"{picture_pack(rows, args.runs, args.picture_pack)} places in {args.picture_pack}")
    if args.pack or args.report_pack or args.unknown_pack or args.picture_pack:
        return 0
    settle(rows, args.unknown_judge)
    if args.picture_judge:
        read_pictures(rows, args.picture_judge, args.pictures)
    apply_judges(rows, args.judge, args.report_judge)
    print(json.dumps(rows, indent=1) if args.json else table(rows, args.cleared))
    return 0


if __name__ == "__main__":
    sys.exit(main())
