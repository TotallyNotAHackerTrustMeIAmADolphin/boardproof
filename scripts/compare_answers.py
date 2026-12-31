"""Compare the answers of two checkouts on the KiCad demo boards, byte for byte (ticket 877; docs/TESTING.md).

    python scripts/compare_answers.py OLD NEW WORK [--boards a,b] [--answers x,y] [--without-largest N] [--jobs N] [--timeout S]

OLD and NEW are checkouts (their ``src`` committed), WORK a new scratch directory outside them. The old side runs
twice. "same" is said only for three byte-identical texts; a random revision token is masked first. Every run records
the ``boardproof`` it imported and that checkout's commit, and counts only when they are those of its side. The demos
are only read; every run works on a fresh copy.

Exit code: 0 every board and answer compared and the same; 1 the new side failed (not finished included), or differs
where both old runs agree; 2 anything else: refused, an old run that did not finish, a commit or ``src`` that changed
during the run, old runs that differ (the places are named), or the script itself failed. An answer that names a list file (a cut ``collisions`` answer) holds that file's random
name, so it ends at 2: no fault; the file's content is compared as ``list_file``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# Answers of the tools that read through redundant_copper, pads_cover or track_bundles, and of pcb_check_collisions.
# A ticket about other tools adds its answers here.
ANSWERS = ("redundant", "jogs", "widths", "bundles", "bundles_wide", "tidy", "overview", "cleanup_plan", "pads", "collisions",
           "cleanup", "jogfix", "pitch", "schematic_import")


def _without_largest(board: Path, count: int) -> list[str] | None:
    """Every net with tracks but the ``count`` with the most: a part of a board on which a whole run does not finish."""
    if not count:
        return None
    from boardproof import raw_geometry, write_layer

    root = write_layer.load(board)
    table = raw_geometry.net_table(root)
    tracks = Counter(raw_geometry.net_name(n, table) for n in root.children if not n.is_atom and n.name == "segment")
    nets = sorted(net for net, _n in tracks.most_common()[count:] if net)
    if not nets:
        raise SystemExit(f"no net is left without the {count} largest: nothing would be asked")
    return nets


def _pads(board: Path) -> dict:
    """``pads_cover`` on every track end of every net (against a ``PadIndex`` where the checkout has one), and every pad's
    reach and centre: what jogs, width changes, the track cleanup and the schematic import ask."""
    from boardproof import raw_geometry, write_layer

    root = write_layer.load(board)
    table = raw_geometry.net_table(root)
    nodes = [n for n in root.children if not n.is_atom and n.name == "footprint"]
    by_net: dict = {}
    rows = []
    for fp, node in zip(raw_geometry.read_footprints(root), nodes, strict=True):
        for pad, pnode in zip(fp.pads, [c for c in node.children if not c.is_atom and c.name == "pad"], strict=True):
            by_net.setdefault(raw_geometry.net_name(pnode, table), []).append(pad)
            rows.append([pad.uuid, repr(raw_geometry.pad_reach(pad)), repr(raw_geometry.front_centre(pad))])
    ends: dict = {}
    for n in root.children:
        if n.is_atom or n.name not in ("segment", "arc"):
            continue
        layer = str(n.find("layer").values[0])
        for key in ("start", "end"):
            x, y = n.find(key).values[:2]
            ends.setdefault((raw_geometry.net_name(n, table), layer), set()).add((float(x), float(y)))
    covered = []
    for (net, layer), points in sorted(ends.items()):
        pads = by_net.get(net, [])
        pads = raw_geometry.PadIndex(pads) if hasattr(raw_geometry, "PadIndex") else pads
        covered.append([net, layer, "".join({True: "T", False: "F", None: "N"}[raw_geometry.pads_cover(pads, layer, p)] for p in sorted(points))])
    return {"pads": rows, "covered": covered}


def _tool_list() -> list:
    """Name, text and schema of every tool, all toolsets loaded."""
    from boardproof import server

    mcp = server.build_server()

    async def listed() -> list:
        answer = await mcp.call_tool("list_toolsets", {})
        names = [row["name"] for part in answer.content for row in [json.loads(part.text)]]
        await mcp.call_tool("load_toolset", {"name": names})
        return await mcp.list_tools()

    return sorted([t.name, t.description, t.input_schema] for t in asyncio.run(listed()))


def _answer(name: str, board: Path, out_dir: Path, without_largest: int) -> object:
    if name == "tool_list":
        return _tool_list()
    if name in ("redundant", "jogs"):
        from boardproof import redundant_copper, track_jogs

        find = redundant_copper.find_redundant_copper if name == "redundant" else track_jogs.find_track_jogs
        return find(board, _without_largest(board, without_largest), detail=True)
    if name == "widths":
        from boardproof import track_width_changes

        return track_width_changes.find_track_width_changes(board, detail=True, all_joints=True)
    if name in ("bundles", "bundles_wide"):
        from boardproof import track_bundles

        wide = (5.0, 10.0, 20.0, 0.05) if name == "bundles_wide" else ()
        return track_bundles.report_track_bundles(board, *wide)
    if name in ("tidy", "overview"):
        from boardproof import board_tidiness

        if name == "tidy":
            return board_tidiness.report_board_tidiness(board, detail=True, net_counts=True)
        return board_tidiness.report_board_tidiness(board, overview=True, detail=True)
    if name == "cleanup_plan":
        from boardproof import track_merge, write_layer

        return track_merge._plan(write_layer.load(board))  # noqa: SLF001 - also behind verify_board's own warnings
    if name == "pads":
        return _pads(board)
    if name == "collisions":
        from mcp.server.mcpserver import MCPServer

        from boardproof.toolsets import verification

        mcp = MCPServer("compare")
        verification.build(mcp)
        result = asyncio.run(mcp.call_tool("pcb_check_collisions", {"pcb_path": str(board), "detail": True}))
        return json.loads(result.content[0].text)
    if name == "schematic_import":
        from boardproof import schematic_import

        return schematic_import.propose_schematic_import(board, output_dir=out_dir, detail=True)
    if name == "cleanup":
        from boardproof import track_merge

        return track_merge.propose_track_cleanup(board, out_dir)
    if name == "jogfix":
        from boardproof import jog_straightening

        return jog_straightening.propose_jog_straightening(board, output_dir=out_dir)
    if name == "pitch":
        from boardproof import bundle_pitch, track_bundles

        found = [b for b in track_bundles.report_track_bundles(board)["bundles"] if b["uneven_pitch"]][:3]
        if not found:
            raise SystemExit("no uneven bundle: propose_bundle_pitch was not asked")
        return [bundle_pitch.propose_bundle_pitch(board, [{"layer": b["layer"], "nets": b["nets"], "pitch_mm": b["pitch_max_mm"],
                                                           "member": [b["members"][0]["from"], b["members"][0]["to"]]}], out_dir)
                for b in found]
    raise SystemExit(f"unknown answer {name}")


def _git(checkout: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(checkout), *args], capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise SystemExit(f"{checkout} is no git checkout that can be read: {done.stderr.strip()}")
    return done.stdout.strip()


def _identity(checkout: Path) -> dict:
    """The code of a checkout: its ``boardproof``, commit and whether ``src`` has uncommitted changes."""
    package = checkout / "src" / "boardproof" / "__init__.py"
    if not package.is_file():
        raise SystemExit(f"{checkout} holds no src/boardproof")
    if Path(_git(checkout, "rev-parse", "--show-toplevel")).resolve() != checkout:
        raise SystemExit(f"{checkout} is not the top of its git checkout")
    changed = bool(_git(checkout, "status", "--porcelain", "--untracked-files=all", "--", "src"))
    return {"boardproof": str(package), "commit": _git(checkout, "rev-parse", "HEAD"), "uncommitted": changed}


def _worker(name: str, board: str, out: str, out_dir: str, without_largest: str) -> None:
    import boardproof

    ran = _identity(Path(boardproof.__file__).resolve().parents[2])
    Path(out).with_suffix(".ran").write_text(json.dumps(ran), encoding="utf-8")
    value = _answer(name, Path(board), Path(out_dir), int(without_largest))
    named = value.get("full_lists") if isinstance(value, dict) else None
    if isinstance(named, dict) and "path" in named:  # the list file's content is part of the answer
        value = {**value, "list_file": json.loads(Path(named["path"]).read_text(encoding="utf-8"))}
    text = json.dumps(value, indent=1, default=repr)
    Path(out).write_text(re.sub(r'("revision_token": ")[^"]+"', r'\1TOKEN"', text), encoding="utf-8")  # a token is random


def _demo_boards() -> dict[str, Path]:
    cli = shutil.which("kicad-cli")
    demos = os.environ.get("KICAD_DEMOS_DIR") or (str(Path(cli).resolve().parents[1] / "share" / "kicad" / "demos") if cli else "")
    if not demos or not Path(demos).is_dir():
        raise SystemExit("no demo boards: set KICAD_DEMOS_DIR to the demos directory of the KiCad install")
    return {p.stem.replace(" ", "_"): p for p in sorted(Path(demos).rglob("*.kicad_pcb"), key=lambda p: p.stat().st_size)}


def _run(side: Path, label: str, job: tuple[str, str], boards: dict, args: argparse.Namespace, code: dict) -> bool:
    """Whether the run used another code than ``code``."""
    board, name = job
    out = args.work / label / f"{board}__{name}.json"
    place = args.work / "run" / f"{board}__{name}"  # the same path on every side: answers name their files
    shutil.rmtree(place, ignore_errors=True)
    if board:
        shutil.copytree(boards[board].parent, place / "board")
    target = place / "board" / boards[board].name if board else place
    command = [sys.executable, str(Path(__file__).resolve()), "--worker", name, str(target), str(out), str(place / "out"), str(args.without_largest)]
    try:
        done = subprocess.run(command, env={**os.environ, "PYTHONPATH": str(side / "src"), "BOARDPROOF_ANSWER_DIR": str(place / "lists")}, cwd=args.work, capture_output=True,
                              text=True, timeout=args.timeout, check=False)
        problem = "" if done.returncode == 0 else f"exit code {done.returncode}: {done.stderr[-600:]}"
    except subprocess.TimeoutExpired:
        problem = f"not finished in {args.timeout:g} s"
    record = out.with_suffix(".ran")
    ran = json.loads(record.read_text(encoding="utf-8")) if record.is_file() else None
    other = ran is not None and ran != code
    if not problem and ran != code:
        problem = f"ran other code than its side's: {ran}"
    if problem:
        out.unlink(missing_ok=True)
        out.with_suffix(".failed").write_text(problem, encoding="utf-8")
    shutil.rmtree(place, ignore_errors=True)
    print(f"{label}\t{board or '-'}\t{name}\t{problem.splitlines()[0] if problem else 'ran'}", flush=True)
    return other


def differences(one: object, two: object, new: object, at: str = "$") -> tuple[list[str], list[str]]:
    """(places where the two old runs agree and ``new`` does not, places where the old runs differ)."""
    def same(a: object, b: object) -> bool:
        return json.dumps(a) == json.dumps(b)

    if same(one, two):
        return ([] if same(one, new) else [at]), []
    if isinstance(one, dict) and isinstance(two, dict) and isinstance(new, dict) and list(one) == list(two):
        parts = [(f"{at}.{k}", one[k], two[k], new[k]) for k in one if k in new]
        differ = [] if list(new) == list(one) else [f"{at} (keys)"]
    elif isinstance(one, list) and isinstance(two, list) and isinstance(new, list) and len(one) == len(two):
        parts = [(f"{at}[{i}]", a, b, c) for i, (a, b, c) in enumerate(zip(one, two, new, strict=False))]
        differ = [] if len(new) == len(one) else [f"{at} (length)"]
    else:
        return [], [at]
    unstable: list[str] = []
    for place, a, b, c in parts:
        found, loose = differences(a, b, c, place)
        differ += found
        unstable += loose
    return differ, unstable


def main(argv: list[str]) -> int:
    try:
        return _compare(argv)
    except SystemExit as stop:
        if not isinstance(stop.code, str):
            raise
        print(stop.code, file=sys.stderr)  # a refusal: nothing was compared
    except Exception:  # noqa: BLE001 - a failure of the script is no difference
        traceback.print_exc()
    return 2


def _compare(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("old", type=Path)
    parser.add_argument("new", type=Path)
    parser.add_argument("work", type=Path)
    parser.add_argument("--boards", help="board names, comma separated (default: every demo)")
    parser.add_argument("--answers", help=f"comma separated out of {', '.join(ANSWERS)} (default: all, and the tool list)")
    parser.add_argument("--without-largest", type=int, default=0, help="redundant and jogs: leave out the N nets with most tracks")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=300.0, help="seconds per board and answer")
    args = parser.parse_args(argv)
    args.old, args.new, args.work = args.old.resolve(), args.new.resolve(), args.work.resolve()
    boards = _demo_boards()
    chosen = args.boards.split(",") if args.boards else list(boards)
    answers = args.answers.split(",") if args.answers else [*ANSWERS, "tool_list"]
    if unknown := sorted(set(chosen) - set(boards)) + sorted(set(answers) - {*ANSWERS, "tool_list"}):
        parser.error(f"unknown: {', '.join(unknown)}")
    jobs = [(b, a) for b in chosen for a in answers if a != "tool_list"] + ([("", "tool_list")] if "tool_list" in answers else [])
    if not boards or not jobs:
        parser.error("no demo board or nothing to compare")
    codes = {"old": _identity(args.old), "new": _identity(args.new)}
    for side, code in codes.items():
        print(f"{side}: {code['boardproof']} at {code['commit']}, uncommitted changes under src: {code['uncommitted']}")
    if dirty := [side for side, code in codes.items() if code["uncommitted"]]:
        parser.error(f"uncommitted changes under src on the {' and '.join(dirty)} side: its commit would not name the code")
    if args.work.exists() and any(args.work.iterdir()):
        parser.error("WORK must be new or empty: an answer of an earlier run must not be compared")
    changed = False
    for label, side in (("old1", args.old), ("old2", args.old), ("new", args.new)):
        (args.work / label).mkdir(parents=True)
        with ThreadPoolExecutor(args.jobs) as pool:
            code = codes[label.rstrip("12")]
            changed |= any(list(pool.map(lambda job, side=side, label=label, code=code: _run(side, label, job, boards, args, code), jobs)))

    worst, count = 0, Counter()
    for board, name in jobs:
        texts = {label: (args.work / label / f"{board}__{name}.json") for label in ("old1", "old2", "new")}
        texts = {label: p.read_text(encoding="utf-8") if p.is_file() else None for label, p in texts.items()}
        what = f"{board or '-'}\t{name}"
        if texts["old1"] is None or texts["old2"] is None:
            verdict, code = "NOT COMPARED: the old side did not finish", 2
        elif texts["new"] is None:
            verdict, code = "NEW SIDE FAILED", 1
        elif texts["old1"] == texts["old2"] == texts["new"]:
            verdict, code = "same", 0
        else:
            differ, unstable = differences(*(json.loads(texts[label]) for label in ("old1", "old2", "new")))
            if differ or texts["old1"] == texts["old2"]:
                verdict, code = f"DIFFERENT at {differ[:5] or 'the text only'}", 1
            else:
                verdict, code = f"UNSTABLE: the old runs differ at {unstable[:5]} ({len(unstable)} places)", 2
        count[verdict.split(":")[0].split(" at ")[0].split(";")[0]] += 1
        if verdict != "same":
            print(f"{what}\t{verdict}")
        worst = 1 if 1 in (worst, code) else max(worst, code)
    part = f" (redundant and jogs without the {args.without_largest} largest nets)" if args.without_largest else ""
    print(f"{len(jobs)} answers{part}: {dict(count)}")
    if changed or codes != {"old": _identity(args.old), "new": _identity(args.new)}:
        print("A CHECKOUT CHANGED DURING THE RUN: nothing here counts")
        return 2
    return worst


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        _worker(*sys.argv[2:])
    else:
        sys.exit(main(sys.argv[1:]))
