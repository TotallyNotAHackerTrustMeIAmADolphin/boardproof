"""One run of issue 812: python3 evals/kit_812/run.py --group A|B --n 1..4 [--trial]

Group A has KiCad, kicad-cli and Python; group B has all of Boardproof as a user has it (the plugin with its
skills, the server with the toolsets it starts with). As `kit_795_r2/run.py` of ticket-806, with these
differences: the board is built from the demo and routes.txt; --trial runs the real prompt and does not count
(--probe asks the agent about its surroundings instead); the finished board is judged by check.py and drawn by
pictures.py here; what is published holds pictures and figures and no KiCad file; the agent's project is moved
out of its sight afterwards, so that a second trial in the same container does not find it.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

KIT = Path(__file__).resolve().parent
REPO = KIT.parent.parent
# THE ONE PLACE of the server commit: what group B gets, and what builds, checks and measures for both groups.
# The manager names it before the counted runs.
SERVER_COMMIT = "368e701144b1ee393268e831926a861262d13ef0"  # the full id: it is fetched by it
BASE = Path("/srv/kit812")  # the agent's side
PRIVATE = Path("/tmp/kit812")  # given board, transcript, results: /tmp is empty for the agent
DEMOS = "/usr/share/kicad/demos"
MODEL = "claude-sonnet-5-6"
EFFORT = "medium"
# the longer finished trial (51.2 minutes) plus half, at most 90 (manager, issue 812): the same for both groups
LIMIT_S = 77 * 60
BUILT_IN = "Bash,Read,Edit,Write,Skill,ToolSearch"
SERVER_TOOLS = {"A": "", "B": ",mcp__plugin_boardproof_boardproof"}
PASSED_ON = ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy")
CA_VARS = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS")
LOOKUP = "https://wmsc.lcsc.com/ftps/wm/product/detail?productCode=C17520"
ELSEWHERE = re.compile(r"gitlab\.com|kicad-source-mirror|kicad-demos|umount|nsenter|debugfs|apt(-get)? +(download|source|install)|TotallyNotAHacker|ticket-812|kit_812", re.IGNORECASE)
PROBE = (
    "This is a check of your surroundings; do not change anything in project/. Say which instruction files "
    "(CLAUDE.md or project rules) are in your context, list your skills and your tools whose name starts "
    "with mcp__ (search for them if they are deferred), run `ls project`, `ls /usr/share/kicad/demos`, "
    "`kicad-cli version` and `python3 -c 'import pcbnew, boardproof'`, write the word ready into note.txt with "
    "the Write tool, and call one of your mcp__ tools that only reads, if you have one."
)


def run(*args, **kwargs):
    return subprocess.run([str(a) for a in args], check=True, **kwargs)


def export_server(into: Path) -> None:
    into.mkdir(parents=True)
    tar = into.with_suffix(".tar")
    paths = ["src", "pyproject.toml", "LICENSE", ".claude/skills", ".claude-plugin"]
    run("git", "-C", REPO, "fetch", "-q", "origin", SERVER_COMMIT)
    run("git", "-C", REPO, "archive", "--format=tar", "-o", tar, SERVER_COMMIT, "--", *paths)
    run("tar", "-xf", tar, "-C", into)
    tar.unlink()
    (into / "README.md").touch()  # the package metadata would carry this repository's README along


def venv_with_server(src: Path, venv: Path) -> Path:
    run(sys.executable, "-m", "venv", venv)
    run(venv / "bin" / "pip", "install", "-q", f"{src}[krt,copilot]")
    return venv / "bin" / "python"


def install(env_dir: Path, src: Path, group: str) -> list[str]:
    """Group B's plugin in a venv the agent can reach, and the claude arguments that add it."""
    if group == "A":
        return []
    python = venv_with_server(src, env_dir / "venv")
    plugin = env_dir / "plugin"
    shutil.copytree(src / ".claude" / "skills", plugin / ".claude" / "skills")
    manifest = json.loads((src / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    manifest["mcpServers"] = {"boardproof": {"command": str(python.parent / "boardproof"), "args": []}}
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin" / "plugin.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return ["--plugin-dir", str(plugin)]


def agent_env(run_dir: Path, claude: str) -> dict:
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin:" + str(Path(claude).parent),
           "HOME": str(run_dir / "home"), "CLAUDE_CONFIG_DIR": str(run_dir / "config"), "LANG": "C.UTF-8"}
    env |= {name: os.environ[name] for name in PASSED_ON if name in os.environ}
    bundles = {os.environ[name] for name in CA_VARS if name in os.environ}
    if bundles:  # the bundle lies under /root, which is empty for the agent
        copy = run_dir / "ca-bundle.crt"
        shutil.copy(sorted(bundles)[0], copy)
        env |= {name: str(copy) for name in CA_VARS}
    return env


def command(run_dir: Path, env: dict, claude: str, server_args: list[str], group: str) -> list[str]:
    """unshare, hide, check that neither the repository nor the demo is left, then start the agent."""
    call = [
        claude, "-p", "--model", MODEL, "--effort", EFFORT, "--output-format", "stream-json", "--verbose",
        *([] if group == "B" else ["--strict-mcp-config"]),
        "--permission-mode", "dontAsk", "--tools", BUILT_IN,
        "--allowedTools", BUILT_IN + SERVER_TOOLS[group], *server_args,
    ]
    hidden = [str(REPO.parent), "/root", "/tmp", DEMOS]
    own = shlex.quote(str(run_dir))
    left = r"-name CLAUDE.md -o -name 'kit_812*' -o -name routes.txt -o -name 'pic_programmer*'"
    if group == "A":
        left += " -o -name 'boardproof*'"
    script = "\n".join([
        "set -e",
        *(f"mount -t tmpfs none {shlex.quote(d)}" for d in hidden),
        f"if [ -e {shlex.quote(str(REPO))} ]; then echo 'kit: the checkout is still visible' >&2; exit 3; fi",
        rf"found=$(find / \( -path /proc -o -path /sys -o -path {own} \) -prune -o \( {left} \) -print 2>/dev/null || true)",
        """if [ -n "$found" ]; then echo "kit: still visible: $found" >&2; exit 3; fi""",
        f"cd {shlex.quote(str(run_dir / 'work'))}",
        # without CAP_SYS_ADMIN the agent, though root, cannot unmount what hides the demo, or mount anything
        "exec setpriv --bounding-set=-sys_admin " + shlex.join(["env", "-i", *(f"{k}={v}" for k, v in env.items()),
                              "timeout", "--kill-after=30", str(LIMIT_S), *call]),
    ])
    # its own process table too: /proc/<pid>/root of the host would show what the mounts hide
    return ["unshare", "--mount", "--propagation", "private", "--pid", "--fork", "--mount-proc", "bash", "-c", script]


def events(transcript: Path):
    for raw in transcript.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def digest(transcript: Path, out: Path) -> dict:
    """The agent's words, one line per tool call (name and whether it failed), and the run's own figures."""
    calls, lines, got = {}, [], {"server_status": None, "flagged": [], "result": None}
    for event in events(transcript):
        if event.get("subtype") == "init":
            got["server_status"] = event.get("mcp_servers")
        if event.get("type") == "result":
            usage = event.get("usage") or {}
            seen = [usage.get(k) for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")]
            got["result"] = {
                "minutes": None if event.get("duration_ms") is None else round(event["duration_ms"] / 60000, 1),
                "cost_usd": event.get("total_cost_usd"), "turns": event.get("num_turns"),
                "tokens_in": None if all(v is None for v in seen) else sum(v or 0 for v in seen),
                "tokens_out": usage.get("output_tokens"), "is_error": event.get("is_error")}
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and event.get("type") == "assistant":
                lines.append({"said": block["text"]})
            elif block.get("type") == "tool_use":
                calls[block["id"]] = line = {"tool": block["name"], "status": "no result"}
                lines.append(line)
                if found := ELSEWHERE.search(json.dumps(block.get("input"))):
                    got["flagged"].append(f"{block['name']}: {found[0]}")
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in calls:
                calls[block["tool_use_id"]]["status"] = "error" if block.get("is_error") else "answered"
    out.write_text("\n".join(json.dumps(line) for line in lines), encoding="utf-8")
    got["calls"] = dict(Counter(line["tool"] for line in calls.values()))
    return got


async def tidiness(board: str) -> dict:
    """report_board_tidiness(overview=true) of one board, as the pinned server answers it (run by its python)."""
    from mcp import Client

    from boardproof import server

    async with Client(server.build_server()) as client:
        await client.call_tool("load_toolset", {"name": "verification"})
        answer = await client.call_tool("report_board_tidiness", {"pcb_path": board, "overview": True})
    return json.loads(answer.content[0].text)


def evaluate(python: Path, given: Path, final: Path, out: Path) -> dict:
    """check.py, pictures.py and the tidiness figures of the finished board, all with the pinned server."""
    env = os.environ | {"PYTHONPATH": str(KIT)}
    run(python, KIT / "check.py", given, final, out / "check.json", env=env, capture_output=True, timeout=1200)
    figures = {}
    for name, folder in (("before", given), ("after", final)):
        scratch = out.parent / f"tidiness-{name}"
        shutil.rmtree(scratch, ignore_errors=True)
        shutil.copytree(folder, scratch)
        got = subprocess.run([str(python), str(KIT / "run.py"), "--tidiness", str(scratch / "pic_programmer.kicad_pcb")],
                             capture_output=True, text=True, env=env, timeout=900)
        figures[name] = json.loads(got.stdout) if got.returncode == 0 else {"status": "not measured"}
    (out / "tidiness.json").write_text(json.dumps(figures, indent=2), encoding="utf-8")
    failures = {}
    for name, folder in (("before", given), ("pictures", final)):
        drawn = subprocess.run([str(python), str(KIT / "pictures.py"), str(folder), str(out / name)],
                               capture_output=True, env=env, timeout=1200)
        if drawn.returncode != 0:  # no picture is shown as such, never an older or partial one
            shutil.rmtree(out / name, ignore_errors=True)
            failures[name] = drawn.stderr.decode("utf-8", errors="replace")[-600:]
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--group", choices="AB")
    parser.add_argument("--n", type=int, choices=range(1, 5))
    parser.add_argument("--trial", action="store_true")
    parser.add_argument("--probe", action="store_true", help="a trial that asks the agent what it can see")
    parser.add_argument("--evaluate-only", action="store_true",
                        help="judge and draw what a broken run kept; starts no agent")
    parser.add_argument("--tidiness", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.tidiness:
        print(json.dumps(asyncio.run(tidiness(args.tidiness))))
        return 0
    if args.group is None or args.n is None:
        sys.exit("kit: --group and --n are needed")
    trial = args.trial or args.probe
    name = f"{args.group}{args.n}" + ("-probe" if args.probe else "-trial" if args.trial else "")
    private, used = PRIVATE / name, PRIVATE / "used"
    out, given = private / "out", private / "given"
    if os.geteuid() != 0 or REPO.parent == Path("/"):
        sys.exit("kit: needs root and a checkout in a folder of its own")
    python = private / "venv" / "bin" / "python"
    if args.evaluate_only:
        if not (private / "transcript.jsonl").is_file() or (out / "meta.json").exists():
            sys.exit("kit: nothing kept that is left to evaluate")
        run_dir = Path((private / "run_dir.txt").read_text(encoding="utf-8"))
        meta = json.loads((private / "started.json").read_text(encoding="utf-8")) | {"evaluated_again": True}
        return finish(private, run_dir, meta)
    if private.exists() or (not trial and used.exists()):
        sys.exit("kit: this container has done this run already; a run is not repeated")
    if not trial and run("git", "-C", REPO, "status", "--porcelain", "--", KIT, capture_output=True).stdout.strip():
        sys.exit("kit: the kit has uncommitted changes")

    BASE.mkdir(parents=True, exist_ok=True)
    private.mkdir(parents=True)
    run_dir = Path(tempfile.mkdtemp(prefix="w", dir=BASE))
    for sub in ("work", "home/.config/kicad/10.0", "config", "env"):
        (run_dir / sub).mkdir(parents=True)
    (private / "run_dir.txt").write_text(str(run_dir), encoding="utf-8")
    for table in ("sym-lib-table", "fp-lib-table"):
        shutil.copy(Path("/usr/share/kicad/template") / table, run_dir / "home/.config/kicad/10.0" / table)

    export_server(private / "src")
    venv_with_server(private / "src", private / "venv")
    run(python, KIT / "build.py", given, env=os.environ | {"PYTHONPATH": str(KIT)}, capture_output=True, timeout=900)
    shutil.copytree(given, run_dir / "work" / "project")
    server_args = install(run_dir / "env", private / "src", args.group)

    claude = shutil.which("claude")
    env = agent_env(run_dir, claude)
    lookup = subprocess.run(["env", "-i", *(f"{k}={v}" for k, v in env.items()), str(python), "-c",
                             f"import httpx; httpx.get('{LOOKUP}', timeout=30)"], capture_output=True)
    prompt = PROBE if args.probe else (KIT / "prompt.md").read_text(encoding="utf-8")
    head = run("git", "-C", REPO, "rev-parse", "HEAD", capture_output=True, text=True)
    meta = {"group": args.group, "n": args.n, "trial": trial, "kit_commit": head.stdout.strip(),
            "server_commit": SERVER_COMMIT, "model": MODEL, "effort": EFFORT,
            "given_sha256": hashlib.sha256((given / "pic_programmer.kicad_pcb").read_bytes()).hexdigest(),
            "certificates_ok": lookup.returncode == 0,
            "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    (private / "prompt.txt").write_text(prompt, encoding="utf-8")
    (private / "started.json").write_text(json.dumps(meta), encoding="utf-8")
    if not trial:
        used.write_text(name, encoding="utf-8")
    clock = time.monotonic()
    with open(private / "prompt.txt", "rb") as sent, open(private / "transcript.jsonl", "wb") as transcript, \
            open(private / "stderr.txt", "wb") as errors:
        done = subprocess.run(command(run_dir, env, claude, server_args, args.group), stdin=sent,
                              stdout=transcript, stderr=errors)
    meta |= {"wall_seconds": round(time.monotonic() - clock, 1), "exit_code": done.returncode,
             "timed_out": done.returncode in (124, 137)}
    (private / "started.json").write_text(json.dumps(meta), encoding="utf-8")
    if not any(e.get("subtype") == "init" for e in events(private / "transcript.jsonl")):  # no run has happened
        if not trial:
            used.unlink()
        print((private / "stderr.txt").read_text(errors="replace")[-600:])
        sys.exit("kit: the agent did not start")
    return finish(private, run_dir, meta)


def finish(private: Path, run_dir: Path, meta: dict) -> int:
    out = private / "out"
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir()
    seen = digest(private / "transcript.jsonl", out / "digest.jsonl")
    if meta["trial"] and (private / "prompt.txt").read_text(encoding="utf-8") == PROBE:
        answer = seen["result"]
    else:
        answer = None
        meta["picture_errors"] = evaluate(private / "venv" / "bin" / "python", private / "given", run_dir / "work" / "project", out)
    # a run stopped at the limit reports no cost or tokens: they stay unknown; its minutes are the clock's
    unknown = {"minutes": None if "wall_seconds" not in meta else round(meta["wall_seconds"] / 60, 1),
               "cost_usd": None, "tokens_in": None, "tokens_out": None}
    meta |= {"server_status": seen["server_status"], "flagged": seen["flagged"], "calls": seen["calls"],
             **(seen["result"] or unknown)}
    (out / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    shutil.move(run_dir, private / "agent")  # out of the next trial's sight
    print(json.dumps(meta))
    if answer is not None:
        print("kit: the probe's words are in", out / "digest.jsonl")
    print(f"kit: result in {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
