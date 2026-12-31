"""One run of issue 814: python3 evals/kit_814/run.py --group B --n 1..4 [--trial]

Group A has KiCad, kicad-cli and Python; group B has all of Boardproof as a user has it (the plugin with its
skills, the server with the toolsets it starts with, every toolset loadable). As `kit_795_r2/run.py` of
ticket-806, with these differences: the project is KiCad's installed demo as it is (nothing is planted, so
there is no key branch and no build step); --trial runs the real prompt and does not count (--probe asks the
agent about its surroundings instead); the finished project is judged here by check.py; what is published
holds figures, the agent's words and the scripts it wrote, and no file of the project; the agent's project is
moved out of its sight afterwards, so that a second trial in the same container does not find it.

Round 2 (issue 814, the manager's order of 2026-12-31): group B alone, with a newer server, against the cost of
the eight counted runs. So that the server is what differs, what those runs took as they found it is pinned here:
the Claude Code and KiCad versions, the Python packages of the server (constraints.txt) and the start project.
The whole skills folder is compared with the server commit, and the digest also holds each call's sizes.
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
SERVER_COMMIT = "68c2dc1f2eed1c8910b66f1090fd5c9040ea4f1c"  # the full id: it is fetched by it
BASE = Path("/srv/kit814")  # the agent's side
PRIVATE = Path("/tmp/kit814")  # given project, transcript, results: /tmp is empty for the agent
DEMOS = "/usr/share/kicad/demos"
# as the eight counted runs found them
CLAUDE_VERSION = "2.1.358"
KICAD_VERSION = "10.0.9"
GIVEN_SHA256 = "cd3b65f72f47b30882674d36126b881f16e2a4e9e1f2e47f2a4880724cc0daab"
MODEL = "claude-sonnet-5-6"
EFFORT = "medium"
LIMIT_S = 1800  # set by the manager (issue 814): for a run that hangs, not to measure speed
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
    run(venv / "bin" / "pip", "install", "-q", "-c", KIT / "constraints.txt", f"{src}[krt,copilot]")
    return venv / "bin" / "python"


def version_of(*command) -> str:
    return run(*command, capture_output=True, text=True).stdout.split()[0]


def pinned_claude(into: Path) -> str:
    """The `claude` of CLAUDE_VERSION: the installed one, or that release from the npm registry put into `into`."""
    found = shutil.which("claude")
    if found and version_of(found, "--version") == CLAUDE_VERSION:
        return found
    run("npm", "install", "--silent", "--prefix", into, f"@anthropic-ai/claude-code@{CLAUDE_VERSION}")
    installed = str(into / "node_modules" / ".bin" / "claude")
    if version_of(installed, "--version") != CLAUDE_VERSION:
        sys.exit(f"kit: Claude Code {CLAUDE_VERSION} cannot be had")
    return installed


def checked_skills(plugin: Path) -> int:
    """Every file of the server commit's skill folders, and no other, is in the plugin; returns how many."""
    listed = run("git", "-C", REPO, "ls-tree", "-r", SERVER_COMMIT, "--", ".claude/skills", capture_output=True,
                 text=True).stdout
    wanted = {line.split("\t", 1)[1]: line.split()[2] for line in listed.splitlines()}
    there = {str(p.relative_to(plugin)): run("git", "hash-object", p, capture_output=True, text=True).stdout.strip()
             for p in (plugin / ".claude" / "skills").rglob("*") if p.is_file()}
    if not wanted or there != wanted:
        differ = sorted(name for name in set(wanted) | set(there) if wanted.get(name) != there.get(name))
        sys.exit(f"kit: the plugin's skills are not those of {SERVER_COMMIT[:8]}: {differ[:5]}")
    return len(wanted)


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
    node = shutil.which("node")  # an installed release needs it beside its own folder
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin:" + ":".join(dict.fromkeys(str(Path(p).parent) for p in (claude, node) if p)),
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


def server_status(body: str) -> str:
    """The `status` word of a tool's JSON answer, whatever it is; "" for an answer that states none."""
    try:
        got = json.loads(body)
        got = got.get("result", got) if set(got) == {"result"} else got
        word = got.get("status")
    except (ValueError, TypeError, AttributeError):
        return ""
    return word[:40] if isinstance(word, str) else ""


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
                asked = len(json.dumps(given, ensure_ascii=False))
                calls[block["id"]] = line = {"tool": name, "status": "no result", "asked_chars": asked}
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
                    images = [len((b.get("source") or {}).get("data", "")) for b in body
                              if isinstance(b, dict) and b.get("type") == "image"]
                    if images:
                        line["answer_images"], line["answer_image_chars"] = len(images), sum(images)
                    body = " ".join(b.get("text", "") for b in body if isinstance(b, dict))
                line["answer_chars"] = len(str(body))
                if said := server_status(str(body)):
                    line["answer_status"] = said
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
    parser.add_argument("--group", choices="B", required=True)
    parser.add_argument("--n", type=int, choices=range(1, 5), required=True)
    parser.add_argument("--trial", action="store_true")
    parser.add_argument("--probe", action="store_true", help="a trial that asks the agent what it can see")
    parser.add_argument("--evaluate-only", action="store_true", help="judge what a broken run kept; starts no agent")
    args = parser.parse_args()
    trial = args.trial or args.probe
    name = f"{args.group}{args.n}" + ("-probe" if args.probe else "-trial" if args.trial else "")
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

    kicad = version_of("kicad-cli", "version")
    if kicad != KICAD_VERSION:
        sys.exit(f"kit: KiCad is {kicad}, the counted runs had {KICAD_VERSION}: the run has not happened")
    export_server(private / "src")
    python = venv_with_server(private / "src", private / "venv")
    shutil.copytree(Path(DEMOS) / "pic_programmer", given, ignore=shutil.ignore_patterns("*.kicad_prl"))
    if fingerprint(given) != GIVEN_SHA256:
        sys.exit("kit: the demo project is not the one of the counted runs: the run has not happened")
    shutil.copytree(given, run_dir / "work" / "project")
    server_args = install(run_dir / "env", private / "src", args.group)

    skill_files = checked_skills(run_dir / "env" / "plugin")
    packages = run(run_dir / "env" / "venv" / "bin" / "python", "-m", "pip", "freeze", capture_output=True,
                   text=True).stdout.splitlines()
    claude = pinned_claude(BASE / "claude-cli")
    env = agent_env(run_dir, claude)
    lookup = subprocess.run(["env", "-i", *(f"{k}={v}" for k, v in env.items()), str(python), "-c",
                             f"import httpx; httpx.get('{LOOKUP}', timeout=30)"], capture_output=True)
    prompt = PROBE if args.probe else (KIT / "prompt.md").read_text(encoding="utf-8")
    head = run("git", "-C", REPO, "rev-parse", "HEAD", capture_output=True, text=True)
    meta = {"group": args.group, "n": args.n, "trial": trial, "probe": args.probe, "kit_commit": head.stdout.strip(),
            "server_commit": SERVER_COMMIT, "model": MODEL, "limit_s": LIMIT_S, "effort": EFFORT, "given_sha256": fingerprint(given),
            "certificates_ok": lookup.returncode == 0, "claude_version": version_of(claude, "--version"),
            "kicad_version": kicad, "skill_files": skill_files,
            "packages": [p for p in packages if not p.startswith("boardproof ")],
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
    log = (private / "transcript.jsonl").read_bytes()  # stays on the machine; its size and hash show which it was
    meta |= {"log_bytes": len(log), "log_sha256": hashlib.sha256(log).hexdigest()}
    final = run_dir / "work" / "project"
    if not meta["probe"]:
        if (final / "answer.json").is_file():
            shutil.copy(final / "answer.json", out / "answer.json")
        judged = subprocess.run([str(private / "venv" / "bin" / "python"), str(KIT / "check.py"), str(private / "given"),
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
