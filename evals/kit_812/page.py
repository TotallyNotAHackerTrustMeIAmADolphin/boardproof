"""The page the owner judges with, and the count afterwards.

    python3 page.py build <out folder> <run folder>...   (the eight run folders, A1..A4 B1..B4)
    python3 page.py count <key.json> <choices.txt>

`build` writes `page.html` (one self-contained file: the sixteen pairs of one A run and one B run, order and
sides random, pictures under random names) and `key.json` (which name is which run, with check.py's results
and the figures). The page holds no group, run or figure. A run folder is what run.py published: meta.json,
check.json, pictures/, before/ (the board it was given, the same for all, which the page shows). A run whose board breaks a hard condition is marked so on the page; a run without
check.json or a picture is marked as broken, never shown as fine.
"""

from __future__ import annotations

import base64
import json
import random
import secrets
import sys
from itertools import combinations
from pathlib import Path

PICTURES = {
    "whole-front": "Whole board, front", "whole-back": "Whole board, back",
    "close1-front": "Place 1, front", "close1-back": "Place 1, back",
    "close2-front": "Place 2, front", "close2-back": "Place 2, back",
}
RUNS = 4  # per group
NEEDED = {(group, n) for group in "AB" for n in range(1, RUNS + 1)}
PAIRS = RUNS * RUNS
# set by the manager on the issue before any run: a group is better when it wins this many of the pairs and
# none of its runs breaks a hard condition; "no difference" counts for neither side
BAR = 13


def chance() -> tuple[int, int]:
    """(splits that reach the bar, all splits): a judge who ranks all eight pictures consistently and groups
    that do not differ; counted over the ways to give four of the eight ranks to one group."""
    splits = list(combinations(range(2 * RUNS), RUNS))
    wins = [sum(a > b for a in mine for b in set(range(2 * RUNS)) - set(mine)) for mine in splits]
    return sum(w >= BAR for w in wins), len(splits)

PAGE = """<!doctype html>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Which board is nicer?</title>
<style>
 body{font:16px/1.4 system-ui,sans-serif;margin:0;padding:12px;background:#f4f4f4;color:#111}
 section{background:#fff;border:1px solid #ccc;border-radius:6px;padding:12px;margin:0 0 24px}
 .row{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:6px 0}
 figure{margin:0} img{width:100%;border:1px solid #bbb;cursor:zoom-in;background:#fff;box-sizing:border-box}
 .whole img{max-height:40vh;object-fit:contain}
 img.big{position:fixed;inset:0;width:100vw;height:100vh;object-fit:contain;z-index:9;cursor:zoom-out;border:0}
 .broken{color:#a00;font-weight:bold}
 .vote{position:sticky;bottom:0;background:#fff;border-top:1px solid #ccc;padding:8px}
 .vote label{margin-right:24px} textarea{width:100%;height:11em} details{margin:8px 0}
</style>
<h1>Which board is nicer?</h1>
<p>Sixteen pairs. For each, say which routing looks nicer. Front above, back below. Tap a picture to enlarge it, tap again to close.
Two places close up, and the board both started from, are under the pictures. Board: KiCad demo <i>pic_programmer</i>, CC BY-SA 4.0.</p>
__NOTE__<p id="saved"></p>
<div id="pairs"></div>
<section><h2>Your choices</h2><p id="count"></p><textarea id="out" readonly></textarea>
<p><button id="copy">Copy the choices</button> <span id="copied"></span></p></section>
<script>
const DATA = __DATA__;
const WORDS = {left: "left is nicer", right: "right is nicer", same: "no difference"};
const chosen = {};
// kept over a reload where the browser allows it; a page with other pairs keeps its own
const STORE = "choices:" + JSON.stringify(DATA.pairs);
let store = null, kept = {};
try {
  window.localStorage.setItem(STORE + ":try", "1");
  window.localStorage.removeItem(STORE + ":try");
  store = window.localStorage;
} catch (e) { store = null; }
try { kept = (store && JSON.parse(store.getItem(STORE))) || {}; } catch (e) { kept = {}; }
const save = () => { try { if (store) store.setItem(STORE, JSON.stringify(chosen)); } catch (e) { store = null; say(); } };
const say = () => { document.getElementById("saved").textContent = store
  ? "Your choices are kept in this browser if you reload the page."
  : "This browser does not keep your choices: copy them before you reload or close the page."; };
const el = (tag, props, ...kids) => { const e = Object.assign(document.createElement(tag), props); e.append(...kids); return e; };
const img = (name, key) => {
  const src = DATA.pictures[name] && DATA.pictures[name][key];
  if (!src) return el("p", {className: "broken", textContent: "No picture: this board is broken."});
  const e = el("img", {src: "data:image/png;base64," + src, alt: DATA.titles[key]});
  e.onclick = () => e.classList.toggle("big");
  return e;
};
function show() {
  const lines = DATA.pairs.map((p, i) => chosen[i] ? `pair ${i + 1} ${p[0]} ${p[1]}: ${chosen[i]}` : null).filter(Boolean);
  document.getElementById("out").value = lines.join("\\n");
  document.getElementById("count").textContent = `${lines.length} of ${DATA.pairs.length} judged.`;
}
DATA.pairs.forEach(([left, right], i) => {
  const s = el("section", {}, el("h2", {textContent: `Pair ${i + 1}`}));
  const head = el("div", {className: "row"});
  for (const [side, name] of [["Left", left], ["Right", right]]) {
    const notes = DATA.broken[name];
    head.append(el("div", {}, el("b", {textContent: side}),
      el("div", {className: "broken", textContent: notes.length ? "Breaks a hard condition: " + notes.join(", ") : ""})));
  }
  s.append(head);
  const rows = (keys, names, titled) => keys.flatMap((key) => [
    ...(titled ? [el("h3", {textContent: DATA.titles[key]})] : []),
    el("div", {className: "row"}, ...names.map((name) => img(name, key)))]);
  const folded = (title, fill) => {
    const d = el("details", {}, el("summary", {textContent: title}));
    d.ontoggle = () => { if (d.open && d.children.length < 2) d.append(...fill()); };
    return d;
  };
  const whole = Object.keys(DATA.titles).filter((k) => k.startsWith("whole"));
  const close = Object.keys(DATA.titles).filter((k) => !k.startsWith("whole"));
  s.append(el("div", {className: "whole"}, ...rows(whole, [left, right], false)),
    folded("Close-ups", () => rows(close, [left, right], true)),
    folded("Board before", () => rows(Object.keys(DATA.titles), ["before"], true)));
  const vote = el("div", {className: "vote"});
  for (const [value, words] of Object.entries(WORDS)) {
    const radio = el("input", {type: "radio", name: `pair${i}`});
    radio.onchange = () => { chosen[i] = value; save(); show(); };
    if (kept[i] === value) { radio.checked = true; chosen[i] = value; }
    vote.append(el("label", {}, radio, " " + words));
  }
  s.append(vote);
  document.getElementById("pairs").append(s);
});
document.getElementById("copy").onclick = async () => {
  const box = document.getElementById("out");
  let done = false;
  try { await navigator.clipboard.writeText(box.value); done = true; }
  catch (e) { box.select(); done = document.execCommand("copy"); }
  document.getElementById("copied").textContent = done ? "Copied." : "Not copied: select the text and copy it.";
};
say();
show();
</script>
"""


def load_run(folder: Path) -> dict:
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    try:
        checked = json.loads((folder / "check.json").read_text(encoding="utf-8"))
        broken = [str(reason).split(":")[0] for reason in checked["broken"]]
    except (OSError, ValueError, KeyError, TypeError):
        checked, broken = None, ["not checked"]
    if any(not (folder / "pictures" / f"{key}.png").is_file() for key in PICTURES):
        broken.append("no picture")
    tidiness = folder / "tidiness.json"
    return {"meta": meta, "check": checked, "broken": broken,
            "tidiness": json.loads(tidiness.read_text(encoding="utf-8")) if tidiness.is_file() else None}


def encoded(folder: Path) -> dict:
    return {key: base64.b64encode((folder / f"{key}.png").read_bytes()).decode("ascii")
            for key in PICTURES if (folder / f"{key}.png").is_file()}


def build(out: Path, folders: list[Path], trial: bool = False) -> None:
    runs = {}
    for folder in folders:
        loaded = load_run(folder)
        which = (loaded["meta"]["group"], loaded["meta"]["n"])
        if which in runs:
            sys.exit(f"page: two folders of run {which}")
        if loaded["meta"]["trial"] and not trial:
            sys.exit(f"page: {folder} is a trial, which does not count (build-trial takes it)")
        runs[which] = loaded | {"folder": folder}
    if set(runs) != NEEDED and not trial:
        sys.exit(f"page: the runs A1 to A4 and B1 to B4 are needed, missing {sorted(NEEDED - set(runs))}")
    for field in ("server_commit", "kit_commit", "model", "effort"):
        if len({r["meta"].get(field) for r in runs.values()}) != 1:
            sys.exit(f"page: the runs did not all have one {field}")
    if len({r["meta"].get("given_sha256") for r in runs.values()}) != 1 or not folders or runs[min(runs)]["meta"].get("given_sha256") is None:
        sys.exit("page: the runs were not all given the same board")
    before = encoded(runs[min(runs)]["folder"] / "before")
    if len(before) != len(PICTURES):
        sys.exit("page: the pictures of the board before are missing")
    names = {}
    for which in runs:
        while (name := secrets.token_hex(3)) in names or name == "before":
            pass
        names[name] = which
    dice = random.SystemRandom()
    pairs = [[a, b] for a, x in names.items() if x[0] == "A" for b, y in names.items() if y[0] == "B"]
    dice.shuffle(pairs)
    for pair in pairs:
        dice.shuffle(pair)
    shown = sorted(names)  # the order of the data says nothing about the group
    data = {"titles": PICTURES, "pairs": pairs, "broken": {n: runs[names[n]]["broken"] for n in shown},
            "pictures": {"before": before} | {n: encoded(runs[names[n]]["folder"] / "pictures") for n in shown}}
    out.mkdir(parents=True, exist_ok=True)
    (out / "page.html").write_text(PAGE.replace("__NOTE__", "").replace("__DATA__", json.dumps(data)), encoding="utf-8")
    key = {"pairs": pairs, "runs": {n: {"group": w[0], "n": w[1], **{k: runs[w][k] for k in ("broken", "check", "meta", "tidiness")}}
                                    for n, w in names.items()}}
    (out / "key.json").write_text(json.dumps(key, indent=2), encoding="utf-8")
    print(f"page: {out / 'page.html'} ({len(pairs)} pairs); the key is {out / 'key.json'}")


def count(key: dict, choices: str) -> dict:
    """The bar: a group wins at least BAR of the pairs and none of its runs breaks a hard condition."""
    pairs, runs = key["pairs"], key["runs"]
    chosen = {}
    for line in filter(None, (x.strip() for x in choices.splitlines())):
        head, _, word = line.rpartition(":")
        parts, word = head.split(), word.strip()
        number = int(parts[1]) - 1 if len(parts) == 4 and parts[0] == "pair" and parts[1].isdigit() else -1
        if not 0 <= number < len(pairs) or parts[2:] != pairs[number] or number in chosen or word not in ("left", "right", "same"):
            raise ValueError(f"not a choice of this page: {line}")
        chosen[number] = {"left": 0, "right": 1, "same": None}[word]
    if len(chosen) != len(pairs) or len(pairs) != PAIRS:
        raise ValueError(f"{len(chosen)} of {PAIRS} pairs judged: no result")
    wins = {"A": 0, "B": 0, "same": 0}
    for number, side in chosen.items():
        wins["same" if side is None else runs[pairs[number][side]]["group"]] += 1
    broken = {f"{r['group']}{r['n']}": r["broken"] for r in runs.values() if r["broken"]}
    result = "no difference shown"
    for group, said in (("B", "with Boardproof is better"), ("A", "without Boardproof is better")):
        if wins[group] >= BAR and not any(run.startswith(group) for run in broken):
            result = said
    reach, splits = chance()
    return {"wins": wins, "broken": broken, "result": result,
            "bar": f"{BAR} of {PAIRS}; without a difference one group reaches it in {reach} of {splits} rankings"}


def main(argv: list[str]) -> int:
    if len(argv) >= 3 and argv[0] in ("build", "build-trial"):
        build(Path(argv[1]), [Path(a) for a in argv[2:]], trial=argv[0] == "build-trial")
        return 0
    if len(argv) == 3 and argv[0] == "count":
        key = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
        print(json.dumps(count(key, Path(argv[2]).read_text(encoding="utf-8")), indent=2))
        return 0
    sys.exit(__doc__)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
