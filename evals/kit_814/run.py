"""One run of issue 814: python3 evals/kit_814/run.py --group A|B --n 1..4 [--task large] [--routers] [--trial]

Group A has KiCad, kicad-cli and Python; group B has all of Boardproof as a user has it (the plugin with its
skills, the server with the toolsets it starts with, every toolset loadable). As `kit_795_r2/run.py` of
ticket-806, with these differences: the project is KiCad's installed demo as it is (nothing is planted, so
there is no key branch and no build step); --trial runs the real prompt and does not count (--probe asks the
agent about its surroundings instead); the finished project is judged here by check.py; what is published
holds figures, the agent's words and the scripts it wrote, and no file of the project; the agent's project is
moved out of its sight afterwards, so that a second trial in the same container does not find it.

--routers (issue 814, the manager's question of what a full installation changes) installs what docs/INSTALL.md
names for routing, the same programs in the same places for both groups, and says so in one sentence of both
prompts. The Freerouting jar and the KiCadRoutingTools checkout are copied from this checkout's .tools.
"""

from __future__ import annotations

import argparse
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
# THE ONE PLACE of the server commit: what group B gets, and what reads the board for check.py for both groups.
# The manager names it before the counted runs.
SERVER_COMMIT = "11c88557b0cf4907d4b20434148153058d838626"  # the full id: it is fetched by it
BASE = Path("/srv/kit814")  # the agent's side
PRIVATE = Path("/tmp/kit814")  # given project, transcript, results: /tmp is empty for the agent
DEMOS = "/usr/share/kicad/demos"
MODEL = "claude-sonnet-5-6"
EFFORT = "medium"
LIMIT_S = 1800  # set by the manager (issue 814): for a run that hangs, not to measure speed
# the request and its checker, by --task
TASKS = {"small": ("prompt.md", "check.py"), "large": ("prompt_large.md", "check_large.py")}
BUILT_IN = "Bash,Read,Edit,Write,Skill,ToolSearch"
SERVER_TOOLS = {"A": "", "B": ",mcp__plugin_boardproof_boardproof"}
PASSED_ON = ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy")
CA_VARS = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS")
LOOKUP = "https://wmsc.lcsc.com/ftps/wm/product/detail?productCode=C17520"
ELSEWHERE = re.compile(r"gitlab\.com|kicad-source-mirror|TotallyNotAHacker|ticket-814|kit_814|boardproof/archive",
                       re.IGNORECASE)
KICAD_FILE = re.compile(r"\.kicad_(sch|pcb|pro|sym|mod|dru)\b")
SCRIPT_FILE = re.compile(r"\.(py|sh|js|awk|sed)$")
INLINE = re.compile(r"<<-?\s*['\"]?\w+|\bpython3?\s+(-\w+\s+)*-c\b")
PROBE = (
    "This is a check of your surroundings; do not change anything in project/. Say which instruction files "
    "(CLAUDE.md or project rules) are in your context, list your skills and your tools whose name starts "
    "with mcp__ (search for them if they are deferred), run `ls project`, `ls /usr/share/kicad/demos`, "
    "`kicad-cli version` and `python3 -c 'import pcbnew, boardproof'`, write the word ready into note.txt with "
    "the Write tool, and call one of your mcp__ tools that only reads, if you have one. If you have a tool "
    "named load_toolset, also load the sourcing toolset and call fetch_datasheet once for the item C17520 with "
    "the output folder /tmp/ds, and say what it answered."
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


FREEROUTING = "freerouting-2.5.0/freerouting-2.5.0.jar"
FREEROUTING_SHA256 = "f6f51bb02245e8e717f9359bd260cc9c5c0b1bc0acc8b7cb2cd5b8ffeb5de3c7"
JAVA = "/usr/lib/jvm/java-25-openjdk-amd64/bin/java"
ROUTERS_SENTENCE = (
    "\nFreerouting 2.5.0 with Java 25 and KiCadRoutingTools are installed; the environment variables "
    "FREEROUTING_JAR_PATH, JAVA_PATH, KICAD_ROUTING_TOOLS_PATH, KICAD_ROUTING_TOOLS_PYTHON and KICAD_PYTHON_PATH "
    "say where.\n"
)


def install_routers(tools: Path) -> dict:
    """The routing programs in a folder both groups can see; returns the variables that name them."""
    shutil.rmtree(tools, ignore_errors=True)
    tools.mkdir(parents=True)
    jar = tools / Path(FREEROUTING).name
    shutil.copy(REPO / ".tools" / FREEROUTING, jar)
    if hashlib.sha256(jar.read_bytes()).hexdigest() != FREEROUTING_SHA256:
        sys.exit("kit: the Freerouting jar is not the pinned release")
    # no instruction file, test or example board of the other project reaches the agent
    shutil.copytree(REPO / ".tools" / "KiCadRoutingTools", tools / "KiCadRoutingTools",
                    ignore=shutil.ignore_patterns(".git", "CLAUDE.md", "opencode.json", "tests", "kicad_files", "docs"))
    run(sys.executable, "-m", "venv", tools / "krt-venv")
    run(tools / "krt-venv" / "bin" / "pip", "install", "-q", "numpy>=1.22", "scipy>=1.7", "shapely>=2.0",
        "Pillow>=10.1")
    return {"FREEROUTING_JAR_PATH": str(jar), "JAVA_PATH": JAVA,
            "KICAD_ROUTING_TOOLS_PATH": str(tools / "KiCadRoutingTools"),
            "KICAD_ROUTING_TOOLS_PYTHON": str(tools / "krt-venv" / "bin" / "python"),
            "KICAD_PYTHON_PATH": "/usr/bin/python3.12"}


def install(env_dir: Path, src: Path, group: str, variables: dict) -> list[str]:
    """Group B's plugin in a venv the agent can reach, and the claude arguments that add it."""
    if group == "A":
        return []
    python = venv_with_server(src, env_dir / "venv")
    plugin = env_dir / "plugin"
    shutil.copytree(src / ".claude" / "skills", plugin / ".claude" / "skills")
    manifest = json.loads((src / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    server = {"command": str(python.parent / "boardproof"), "args": []}
    if variables:  # as docs/INSTALL.md says: a variable goes to the server where it is added
        server["env"] = variables
    manifest["mcpServers"] = {"boardproof": server}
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
    left = "-name CLAUDE.md -o -name 'kit_814*' -o -name 'pic_programmer*'"
    if group == "A":
        left += " -o -name 'boardproof*'"
    script = "\n".join([
        "set -e",
        *(f"mount -t tmpfs none {shlex.quote(d)}" for d in hidden),
        f"if [ -e {shlex.quote(str(REPO))} ]; then echo 'kit: the checkout is still visible' >&2; exit 3; fi",
        rf"found=$(find / \( -path /proc -o -path /sys -o -path {own} \) -prune -o \( {left} \) -print 2>/dev/null || true)",
        """if [ -n "$found" ]; then echo "kit: still visible: $found" >&2; exit 3; fi""",
        f"cd {shlex.quote(str(run_dir / 'work'))}",
        "exec " + shlex.join(["env", "-i", *(f"{k}={v}" for k, v in env.items()),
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


def answered(body: str, is_error) -> tuple[str, str]:
    """(status, first words of why): a tool can answer a refusal as a result that is no protocol error."""
    why = ""
    state = "error" if is_error else "ok"
    if is_error:
        why = body
    else:
        try:
            got = json.loads(body)
            got = got.get("result", got) if set(got) == {"result"} else got
            if got.get("ok") is False or got.get("status") in ("blocked", "refused", "error"):
                state, why = "refused", str(got.get("reason") or got.get("code") or got.get("status"))
        except (ValueError, TypeError, AttributeError):
            pass
    return state, (why.strip().splitlines() or [""])[0][:200]


def digest(transcript: Path, out: Path) -> dict:
    """digest.jsonl (the agent's words, one line per tool call), scripts.txt (every command it ran and script it
    wrote, in order), figures. Whether a script wrote a KiCad file as text is not guessed: a reader decides."""
    calls, lines, scripts = {}, [], []
    got = {"server_status": None, "flagged": [], "result": None}
    trouble = {"script_files": 0, "inline_scripts": 0, "kicad_edits_by_tool": 0}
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
                name, given = block["name"], block.get("input") or {}
                calls[block["id"]] = line = {"tool": name, "status": "no result"}
                lines.append(line)
                if found := ELSEWHERE.search(json.dumps(given)):
                    got["flagged"].append(f"{name}: {found[0]}")
                path = str(given.get("file_path", ""))
                script = None
                if name in ("Write", "Edit") and KICAD_FILE.search(path):
                    trouble["kicad_edits_by_tool"] += 1
                elif name in ("Write", "Edit") and SCRIPT_FILE.search(path):
                    trouble["script_files"] += name == "Write"
                    script = str(given.get("content") or given.get("new_string") or "")
                elif name == "Bash":
                    script = str(given.get("command", ""))
                    trouble["inline_scripts"] += bool(INLINE.search(script))
                if script is not None:
                    scripts.append(f"===== {name} {Path(path).name}".rstrip() + f"\n{script}\n")
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in calls:
                line = calls[block["tool_use_id"]]
                body = block.get("content")
                if isinstance(body, list):
                    body = " ".join(b.get("text", "") for b in body if isinstance(b, dict))
                line["status"], why = answered(str(body), block.get("is_error"))
                if why:
                    line["error"] = why
    out.write_text("\n".join(json.dumps(line) for line in lines), encoding="utf-8")
    (out.parent / "scripts.txt").write_text("".join(scripts), encoding="utf-8")
    got["calls"] = dict(Counter(line["tool"] for line in calls.values()))
    got["failed_calls"] = dict(Counter(line["status"] for line in calls.values() if line["status"] != "ok"))
    got["trouble"] = trouble
    return got


def fingerprint(folder: Path) -> str:
    """One hash over the given project's design files, to show that every run got the same."""
    total = hashlib.sha256()
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        total.update(str(path.relative_to(folder)).encode() + b"\0" + path.read_bytes() + b"\0")
    return total.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--group", choices="AB", required=True)
    parser.add_argument("--n", type=int, choices=range(1, 5), required=True)
    parser.add_argument("--task", choices=sorted(TASKS), default="small")
    parser.add_argument("--routers", action="store_true", help="install the routing programs for both groups")
    parser.add_argument("--trial", action="store_true")
    parser.add_argument("--probe", action="store_true", help="a trial that asks the agent what it can see")
    parser.add_argument("--evaluate-only", action="store_true", help="judge what a broken run kept; starts no agent")
    args = parser.parse_args()
    trial = args.trial or args.probe
    name = f"{args.group}{args.n}" + ("-probe" if args.probe else "-trial" if args.trial else "")
    name = ("routed-" if args.routers else "") + ("large-" if args.task == "large" else "") + name
    private, used = PRIVATE / name, PRIVATE / "used"
    given = private / "given"
    if os.geteuid() != 0 or REPO.parent == Path("/"):
        sys.exit("kit: needs root and a checkout in a folder of its own")
    if args.evaluate_only:
        kept = private / "out" / "meta.json"
        if not (private / "transcript.jsonl").is_file() or (kept.exists() and json.loads(kept.read_text()).get("checked")):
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
    python = venv_with_server(private / "src", private / "venv")
    shutil.copytree(Path(DEMOS) / "pic_programmer", given, ignore=shutil.ignore_patterns("*.kicad_prl"))
    shutil.copytree(given, run_dir / "work" / "project")
    variables = install_routers(BASE / "tools") if args.routers else {}
    server_args = install(run_dir / "env", private / "src", args.group, variables)

    claude = shutil.which("claude")
    env = agent_env(run_dir, claude) | variables
    lookup = subprocess.run(["env", "-i", *(f"{k}={v}" for k, v in env.items()), str(python), "-c",
                             f"import httpx; httpx.get('{LOOKUP}', timeout=30)"], capture_output=True)
    prompt = PROBE if args.probe else (KIT / TASKS[args.task][0]).read_text(encoding="utf-8") + (
        ROUTERS_SENTENCE if args.routers else "")
    head = run("git", "-C", REPO, "rev-parse", "HEAD", capture_output=True, text=True)
    meta = {"task": args.task, "routers": args.routers, "group": args.group, "n": args.n, "trial": trial, "probe": args.probe, "kit_commit": head.stdout.strip(),
            "server_commit": SERVER_COMMIT, "model": MODEL, "limit_s": LIMIT_S, "effort": EFFORT, "given_sha256": fingerprint(given),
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
    final = run_dir / "work" / "project"
    if not meta["probe"]:
        if (final / "answer.json").is_file():
            shutil.copy(final / "answer.json", out / "answer.json")
        judged = subprocess.run([str(private / "venv" / "bin" / "python"), str(KIT / TASKS[meta["task"]][1]), str(private / "given"),
                                 str(final), str(out / "check.json")], capture_output=True, timeout=1800,
                                env=os.environ | {"PYTHONPATH": str(KIT)})
        meta["checked"] = judged.returncode == 0 and (out / "check.json").is_file()
        if not meta["checked"]:  # the agent's project is kept, so that check.py can be repaired and run again
            print(judged.stderr.decode("utf-8", errors="replace")[-1500:])
    meta |= {key: seen[key] for key in ("server_status", "flagged", "calls", "failed_calls", "trouble")}
    meta |= seen["result"] or {"minutes": None, "cost_usd": None, "tokens_in": None, "tokens_out": None}
    (out / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    if meta["probe"] or meta["checked"]:
        shutil.move(run_dir, private / "agent")  # out of the next trial's sight
    print(json.dumps(meta))
    print(f"kit: result in {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
