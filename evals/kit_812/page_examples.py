"""The test of the judging page: python page_examples.py <new scratch folder> <a folder of pictures>

Eight made-up run folders (all with the given pictures), one of them broken; the page is built, opened in
Chromium (page_click.js), judged there, and the copied choices are counted against the bar.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import page

KIT = Path(__file__).resolve().parent


def main(folder: Path, pictures: Path) -> int:
    failed = []

    def expect(held: bool, what: str) -> None:
        if not held:
            failed.append(what)

    runs = []
    for group, n in sorted(page.NEEDED):
        run = folder / f"{group}{n}"
        shutil.copytree(pictures, run / "pictures")
        shutil.copytree(pictures, run / "before")
        meta = {"group": group, "n": n, "trial": False, "server_commit": "x", "given_sha256": "y"}
        (run / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        checked = {"broken": ["DRC: 1 DRC errors"] if (group, n) == ("A", 1) else []}
        (run / "check.json").write_text(json.dumps(checked), encoding="utf-8")
        runs.append(run)
    expect(page.chance() == (7, 70), f"chance: {page.chance()}")
    page.build(folder / "out", runs)

    def refused(folders: list, trial: bool = False) -> bool:
        try:
            page.build(folder / "refused", folders, trial)
        except SystemExit:
            return True
        return False

    expect(refused(runs[1:]), "built with a run missing")
    expect(refused(runs + runs[:1]), "built with a run twice")
    for field, value in {"given_sha256": "z", "server_commit": "z", "kit_commit": "z", "model": "z", "effort": "z", "trial": True}.items():
        meta = runs[0] / "meta.json"
        kept = meta.read_text(encoding="utf-8")
        meta.write_text(json.dumps(json.loads(kept) | {field: value}), encoding="utf-8")
        expect(refused(runs), f"built with another {field}")
        meta.write_text(kept, encoding="utf-8")
    html = (folder / "out" / "page.html").read_text(encoding="utf-8")
    key = json.loads((folder / "out" / "key.json").read_text(encoding="utf-8"))
    expect('"group"' not in html and "Boardproof" not in html, "the page names a group")
    expect(not any(f"{g}{n}" in json.dumps(key["pairs"]) for g, n in page.NEEDED), "a run name is a picture name")

    def judged(pick) -> str:
        """The choices a judge makes who picks per pair; the page's own text for them."""
        choices = [pick(i, [key["runs"][name]["group"] for name in pair]) for i, pair in enumerate(key["pairs"])]
        done = subprocess.run(["node", str(KIT / "page_click.js"), str(folder / "out" / "page.html"),
                               json.dumps(choices)], capture_output=True, text=True, timeout=200)
        expect(done.returncode == 0, f"page_click.js: {done.stderr[-500:]}")
        got = json.loads(done.stdout or "{}")
        expect(got.get("errors") == [] and got.get("broken") == 4 and got.get("unloaded") == 0, f"page: {got}")
        expect(got.get("reloaded") == got.get("text") and "are kept" in got.get("said", ""), "choices lost on reload")
        expect(got.get("without", {}).get("lines") == 1 and "does not keep" in got["without"]["said"], f"no storage: {got.get('without')}")
        return got.get("text", "")

    def side(group):
        return lambda i, groups: "left" if groups[0] == group else "right"

    text = judged(side("B"))
    result = page.count(key, text)
    expect(result["wins"] == {"A": 0, "B": 16, "same": 0} and result["result"] == "with Boardproof is better", f"B: {result}")

    def lines(b_wins: int) -> str:
        out = text.splitlines()
        for i in range(b_wins, len(out)):
            head, word = out[i].rsplit(": ", 1)
            out[i] = f"{head}: {'right' if word == 'left' else 'left'}"
        return "\n".join(out)

    expect(page.count(key, lines(13))["result"] == "with Boardproof is better", "13 of 16 is better")
    expect(page.count(key, lines(12))["result"] == "no difference shown", "12 of 16 is not")
    expect(page.count(key, lines(3))["result"] == "no difference shown", "a broken A run cannot be better")
    for name, bad in {"a pair missing": "\n".join(text.splitlines()[1:]), "a pair twice": text + "\n" + text.splitlines()[0],
                      "another word": text.replace("left", "up"), "no pair": "pair 99 a b: left"}.items():
        try:
            page.count(key, bad)
            failed.append(f"counted with {name}")
        except ValueError:
            pass
    broken_b = json.loads(json.dumps(key))
    next(r for r in broken_b["runs"].values() if r["group"] == "B")["broken"] = ["nets"]
    expect(page.count(broken_b, text)["result"] == "no difference shown", "a broken B run cannot be better")
    shutil.rmtree(runs[-1] / "pictures")
    (runs[-1] / "check.json").unlink()
    expect(page.load_run(runs[-1])["broken"] == ["not checked", "no picture"], "an unchecked run is shown as fine")
    print("\n".join(failed) or "all page expectations hold")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()))
