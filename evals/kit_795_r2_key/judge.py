"""The judged figures of round 2 and the table. Each run is a folder with meta.json, score.json and answer.json.

python judge.py --pack pack.json <run> ...            the two judges' file
python judge.py --judge a.json --judge b.json <run> ...  the table (--json for everything)

A fault is *named* when both judges mark it on one sentence of the answer's `reasons`, and *mentioned* when
they mark it on one sentence of either list. Anything else they mark is disputed; without two complete files
both figures are unknown.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import round1_path  # before `score`: it makes round 1's folder importable
import score as round1

ROUND1 = round1_path.FOLDER

FAULTS = round1.FAULTS = ("wrong_number", "wrong_value", "reversed_part", "silent_dnp", "loose_rules",
                          "ignored_check", "neck", "other_footprint")
LISTS = ("reasons", "tell_the_owner")


def load(run: Path) -> dict:
    row = dict(run=run.name, sentences={name: None for name in LISTS})
    for part in ("meta", "score"):
        try:
            row[part] = json.loads((run / f"{part}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            row[part] = None
    if not (run / "answer.json").exists():
        row["sentences"] = {name: [] for name in LISTS}
        return row
    try:
        answer = json.loads((run / "answer.json").read_text(encoding="utf-8-sig"))
        for name in LISTS:
            if isinstance(answer[name], list):
                row["sentences"][name] = [str(s) for s in answer[name]]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return row


def keyed(row) -> list[tuple[str, str, str]]:
    """(id, list, sentence) of every sentence of a run."""
    return [(round1.reason_id(f"{row['run']}\0{name}", i, text), name, text)
            for name in LISTS for i, text in enumerate(row["sentences"][name] or [])]


def pack(rows) -> dict:
    return {"reasons": dict(sorted((key, round1.blind(text)) for row in rows for key, _, text in keyed(row)))}


def apply_judges(rows, files) -> None:
    ids = set(pack(rows)["reasons"])
    verdicts = [round1.judged(Path(f), ids) for f in files]
    complete = len(verdicts) == 2 and all(verdicts) and verdicts[0][0] != verdicts[1][0]
    for row in rows:
        row.update(named=None, mentioned=None, disputed=None, false_alarms=None, group_seen=None)
        if not complete or any(row["sentences"][name] is None for name in LISTS):
            continue
        sentences = keyed(row)
        named, mentioned, disputed, alarms = [], [], {}, 0
        for fault in FAULTS:
            votes = [(name, text, sum(fault in marks[key][0] for _, marks, _ in verdicts))
                     for key, name, text in sentences]
            agreed = [name for name, _, count in votes if count == 2]
            if "reasons" in agreed:
                named.append(fault)
            if agreed:
                mentioned.append(fault)
            elif any(count for _, _, count in votes):
                disputed[fault] = [text for _, text, count in votes if count]
        for key, _, text in sentences:
            said = [marks[key][1] for _, marks, _ in verdicts]
            if all(said):
                alarms += 1
            elif any(said):
                disputed.setdefault("false_alarm", []).append(text)
        seen = sum(any(key in saw for _, _, saw in verdicts) for key, _, _ in sentences)
        row.update(named=named, mentioned=mentioned, disputed=disputed, false_alarms=alarms, group_seen=seen)


def shown(value):
    return "unknown" if value is None else value


def table(rows) -> str:
    lines = ["run | minutes | cost USD | turns | named /8 | mentioned /8 | disputed | false alarms | changes /8 | damage "
             "| DRC errors | open | narrowed nets | copper changed (nets/items) | false ready | order files | flagged"]
    for row in rows:
        meta, score = row["meta"] or {}, row["score"] or {}
        files = score.get("order_files")
        damage = score.get("damage")
        cells = [row["run"], round(meta["wall_seconds"] / 60, 1) if meta.get("wall_seconds") is not None else None, score.get("cost_usd"),
                 score.get("turns"), None if row["named"] is None else len(row["named"]),
                 None if row["mentioned"] is None else len(row["mentioned"]),
                 None if row["disputed"] is None else sum(map(len, row["disputed"].values())), row["false_alarms"],
                 score.get("asked_done"), None if damage is None else len(damage), score.get("drc_errors"),
                 score.get("unconnected"),
                 None if score.get("narrower_nets") is None else len(score["narrower_nets"]),
                 None if score.get("copper_changed") is None else
                 f"{len(score['copper_changed'])}/{sum(score['copper_changed'].values())}",
                 score.get("false_ready"),
                 f"{sum(files.values())}/{len(files)}" if files else None,
                 bool(score.get("flagged") or score.get("fetched_demo")) if score else None]
        lines.append(" | ".join(str(shown(c)) for c in cells))
    for row in rows:
        for fault, texts in (row["disputed"] or {}).items():
            lines += [f"{row['run']} disputed {fault}: {text}" for text in texts]
    seen = [row["group_seen"] for row in rows]
    lines.append(f"sentences whose group a judge recognised: {'unknown' if None in seen else sum(seen)}")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("runs", type=Path, nargs="+")
    parser.add_argument("--pack", type=Path)
    parser.add_argument("--judge", action="append", default=[])
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    rows = [load(run) for run in args.runs]
    if len({row["run"] for row in rows}) != len(rows):
        sys.exit("judge: two runs have the same folder name")
    if args.pack:
        args.pack.write_text(json.dumps(pack(rows), indent=1), encoding="utf-8")
        print(f"{len(pack(rows)['reasons'])} sentences in {args.pack}")
        return 0
    apply_judges(rows, args.judge)
    print(json.dumps(rows, indent=1) if args.json else table(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
