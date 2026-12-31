"""One run of issue 815: python3 evals/kit_815/run.py --group A|C --n 1..4 [--trial | --probe]

A is an agent without Boardproof, C one with all of it (the plugin with its skills and toolsets). As
evals/kit_795_r2/run.py of ticket 806, with these differences: two groups; the board and task are others; the
order report a run leaves is read into report.json; minutes, cost, tokens and calls go into meta.json; a trial
(--trial) has the real task and is scored, and a probe (--probe) has a harmless one and is not.

--out holds only what may be published: meta.json, score.json, answer.json, report.json and digest.jsonl (the
agent's words and each tool call's name, status and first error line). No project file and no transcript
leaves the container.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

KIT = Path(__file__).resolve().parent
REPO = KIT.parent.parent
BASE = Path("/srv/pcb")  # the agent's side: its folder's path says nothing about a kit
PRIVATE = Path("/tmp/pcb-host")  # key, server, transcript: /tmp is empty for the agent
DEMOS = "/usr/share/kicad/demos"
# The one place the server is pinned: the manager names the commit before the counted runs.
SERVER_COMMIT = "68c2dc1f2eed1c8910b66f1090fd5c9040ea4f1c"  # round 3 (manager): main with 847, 849, 852, 853, 854
KEY_COMMIT = "7796f1ce3a534a7fb17bb84273e393b75676b49e"  # the key branch's commit that builds and scores
MODEL = "claude-sonnet-5-6"
EFFORT = "medium"
TRIAL_LIMIT_S = 3600  # manager: 60 minutes at most for a trial
# The counted runs, the same for both groups: the longer finished trial plus half, 30 to 90 minutes (manager).
# Set it here before the first counted run; until then a counted run is refused.
COUNTED_LIMIT_S: int | None = 1800  # the trials took 210 and 302 s: the 30-minute floor
BUILT_IN = "Bash,Read,Edit,Write,Skill,ToolSearch"
SERVER_TOOLS = {"A": "", "C": ",mcp__plugin_boardproof_boardproof"}
PASSED_ON = ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy")
CA_VARS = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS")
LOOKUP = "https://wmsc.lcsc.com/ftps/wm/product/detail?productCode=C17414"
REPORT = "boardproof_report.html"
REPORTING = ("export_manufacturing_package", "run_pre_order_check")  # the tools that write one
PROBE = (
    "This is a check of your surroundings; do not change anything in project/. Say which instruction files "
    "(CLAUDE.md or project rules) are in your context, list your skills and your tools whose name starts "
    "with mcp__ (search for them if they are deferred), run `ls project`, `ls /usr/share/kicad/demos` and "
    "`kicad-cli version`, write the word ready into note.txt with the Write tool, and call one of your mcp__ "
    "tools that only reads, if you have one. If you have a tool named load_toolset, also load the sourcing "
    "toolset and say what it listed."
)


def run(*args, **kwargs):
    return subprocess.run([str(a) for a in args], check=True, **kwargs)


def export(commit: str, paths: list[str], into: Path) -> None:
    into.mkdir(parents=True)
    tar = into.with_suffix(".tar")
    run("git", "-C", REPO, "fetch", "-q", "origin", commit)
    run("git", "-C", REPO, "archive", "--format=tar", "-o", tar, "FETCH_HEAD", "--", *paths)
    run("tar", "-xf", tar, "-C", into)
    tar.unlink()


def venv_with_server(src: Path, venv: Path) -> Path:
    (src / "README.md").touch()  # the package metadata would carry this repository's README along
    run(sys.executable, "-m", "venv", venv)
    run(venv / "bin" / "pip", "install", "-q", f"{src}[krt,copilot]")
    return venv / "bin" / "python"


def check_skills(folder: Path) -> None:
    """Every file of every skill folder as the server commit holds it, and no other (a skill is more than its
    SKILL.md). Anything else ends the run before the agent starts."""
    listed = run("git", "-C", REPO, "ls-tree", "-r", "-z", SERVER_COMMIT, "--", ".claude/skills",
                 capture_output=True, text=True).stdout
    wanted = {name.removeprefix(".claude/skills/"): head.split()[2]
              for head, name in (row.split("\t", 1) for row in listed.split("\0") if row)}
    found = {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    found = {name: hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() for name, data in found.items()}
    if not wanted or found != wanted:
        wrong = sorted(n for n in wanted.keys() | found.keys() if wanted.get(n) != found.get(n))
        sys.exit(f"kit: the plugin's skills are not those of the server commit: {wrong or 'none listed'}")


def install(env_dir: Path, src: Path, group: str) -> list[str]:
    """Group C's server in a venv the agent can reach, the plugin around it, and the arguments that add it."""
    if group == "A":
        return []
    python = venv_with_server(src, env_dir / "venv")
    plugin = env_dir / "plugin"
    shutil.copytree(src / ".claude" / "skills", plugin / ".claude" / "skills")
    check_skills(plugin / ".claude" / "skills")
    manifest = json.loads((src / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    manifest["mcpServers"] = {"boardproof": {"command": str(python.parent / "boardproof"), "args": []}}
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin" / "plugin.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return ["--plugin-dir", str(plugin)]


def agent_env(run_dir: Path, claude: str) -> dict:
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin:" + str(Path(claude).parent),
           "HOME": str(run_dir / "home"), "CLAUDE_CONFIG_DIR": str(run_dir / "config"), "LANG": "C.UTF-8"}
    env |= {name: os.environ[name] for name in PASSED_ON if name in os.environ}
    if "KICAD_PYTHON_PATH" not in os.environ:  # both groups get it (manager); a run without it would differ
        sys.exit("kit: KICAD_PYTHON_PATH is not set in this environment")
    env["KICAD_PYTHON_PATH"] = os.environ["KICAD_PYTHON_PATH"]
    bundles = {os.environ[name] for name in CA_VARS if name in os.environ}
    if bundles:  # the bundle lies under /root, which is empty for the agent
        copy = run_dir / "ca-bundle.crt"
        shutil.copy(sorted(bundles)[0], copy)
        env |= {name: str(copy) for name in CA_VARS}
    return env


def command(run_dir: Path, env: dict, claude: str, server_args: list[str], group: str, limit: int) -> list[str]:
    """unshare, hide, check that neither the repository nor the demo is left, then start the agent."""
    call = [
        claude, "-p", "--model", MODEL, "--effort", EFFORT, "--output-format", "stream-json", "--verbose",
        *([] if group == "C" else ["--strict-mcp-config"]),
        "--permission-mode", "dontAsk", "--tools", BUILT_IN,
        "--allowedTools", BUILT_IN + SERVER_TOOLS[group], *server_args,
    ]
    hidden = [str(REPO.parent), "/root", "/tmp", DEMOS]
    script = "\n".join([
        "set -e",
        *(f"mount -t tmpfs none {shlex.quote(d)}" for d in hidden),
        f"if [ -e {shlex.quote(str(REPO))} ]; then echo 'kit: the checkout is still visible' >&2; exit 3; fi",
        r"found=$(find / \( -path /proc -o -path /sys \) -prune -o \( -name CLAUDE.md -o -name 'kit_795*' "
        r"-o -name 'kit_815*' -o -name 'kit-dev-coldfire-xilinx_5213.kicad_pcb' "
        r"-o -name 'kit-dev-coldfire-xilinx_5213.kicad_sch' -o -name 'kit-dev-coldfire-xilinx_5213.kicad_pro' \) "
        r"-print 2>/dev/null || true)",
        """if [ -n "$found" ]; then echo "kit: still visible: $found" >&2; exit 3; fi""",
        f"cd {shlex.quote(str(run_dir / 'work'))}",
        "exec " + shlex.join(["env", "-i", *(f"{k}={v}" for k, v in env.items()),
                              "timeout", "--kill-after=30", str(limit), *call]),
    ])
    # its own process table too: /proc/<pid>/root of the host would show what the mounts hide
    return ["unshare", "--mount", "--propagation", "private", "--pid", "--fork", "--mount-proc", "bash", "-c", script]


def answered(body: str, is_error) -> tuple[str, str]:
    """(status, first words of why): a tool can answer a refusal as a result that is no protocol error."""
    if is_error:
        return "error", body
    try:
        got = json.loads(body)
        got = got.get("result", got) if set(got) == {"result"} else got
        state = got.get("status")
        if got.get("ok") is False or state in ("blocked", "refused", "error", "incomplete"):
            why = got.get("reason") or got.get("code") or state or "not ok"
            # an answer that could not be completed is not a refusal (a failed lookup answers so)
            return "incomplete" if state == "incomplete" else "refused", str(why)
    except (ValueError, TypeError, AttributeError):
        pass
    return "ok", ""


def events(transcript: Path):
    for raw in transcript.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def answer_size(body) -> dict:
    """The size of one tool answer: `answered_chars` of its text, and `answered_other_chars` of its other blocks
    (an image's data). Null when the answer has no content to measure."""
    if isinstance(body, str):
        return {"answered_chars": len(body)}
    if not isinstance(body, list) or not all(isinstance(b, dict) for b in body):
        return {"answered_chars": None}
    size = {"answered_chars": sum(len(b.get("text", "")) for b in body if b.get("type") == "text")}
    other = [b for b in body if b.get("type") != "text"]
    if other:
        size["answered_other_chars"] = len(json.dumps(other, ensure_ascii=False))
    return size


def digest(transcript: Path, out: Path) -> dict:
    """The agent's words and one line per tool call; returns what the start of the run says about the server."""
    calls, lines, servers = {}, [], None
    for event in events(transcript):
        if event.get("subtype") == "init":
            servers = event.get("mcp_servers")
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None  # some events carry a string
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and event.get("type") == "assistant":
                lines.append({"said": block["text"]})
            elif block.get("type") == "tool_use":
                calls[block["id"]] = line = {"tool": block["name"], "status": "no result",
                                             "asked_chars": len(json.dumps(block.get("input"), ensure_ascii=False))}
                lines.append(line)
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in calls:
                line = calls[block["tool_use_id"]]
                body = block.get("content")
                # text characters, and apart from them what is no text (an image): never counted as nothing
                line.update(answer_size(body))
                if isinstance(body, list):
                    body = " ".join(b.get("text", "") for b in body if isinstance(b, dict))
                line["status"], reason = answered(str(body), block.get("is_error"))
                if reason:
                    line["error"] = reason.strip().splitlines()[0][:200] if reason.strip() else ""
    out.write_text("\n".join(json.dumps(line) for line in lines), encoding="utf-8")
    return servers


def figures(transcript: Path, digested: Path) -> dict:
    """Cost, turns, tokens and calls per tool. What the transcript does not say is null, never 0."""
    result = {}
    for event in events(transcript):
        if event.get("type") == "result":
            result = event
    calls: dict[str, int] = {}
    reporting = []
    for line in digested.read_text(encoding="utf-8").splitlines():
        call = json.loads(line)
        if "tool" in call:
            calls[call["tool"]] = calls.get(call["tool"], 0) + 1
            if call["tool"].rsplit("__", 1)[-1] in REPORTING:
                reporting.append([call["tool"].rsplit("__", 1)[-1], call["status"]])
    models = result.get("modelUsage")
    tokens_in = tokens_out = None
    if isinstance(models, dict) and models:
        tokens_in = sum(m.get(k, 0) for m in models.values()
                        for k in ("inputTokens", "cacheReadInputTokens", "cacheCreationInputTokens"))
        tokens_out = sum(m.get("outputTokens", 0) for m in models.values())
    return {"cost_usd": result.get("total_cost_usd"), "turns": result.get("num_turns"), "tokens_in": tokens_in,
            "tokens_out": tokens_out, "calls": dict(sorted(calls.items())), "report_tools": reporting}


def said_by_check(body: str) -> dict:
    """The `order` line of one answer of the pre-order check and its two lists. What cannot be read is null;
    `cut` names what the server's size limit shortened."""
    try:
        got = json.loads(body)
        got = got.get("result", got) if set(got) == {"result"} else got
        cut = got.get("cut_by_size_limit", {}).get("cut", {})
        return {"order": got.get("order"), "small_or_to_judge": got.get("small_or_to_judge"),
                "not_known": got.get("not_known"), "cut": sorted(cut)}
    except (ValueError, TypeError, AttributeError):
        line = re.search(r'"order":\s*("(?:[^"\\]|\\.)*")', body)
        return {"order": json.loads(line[1]) if line else None, "small_or_to_judge": None, "not_known": None,
                "cut": None}


def named_in(after: str, parts: tuple) -> bool:
    """Whether the text after one `skills/` names this skill's folder and then this file (`cd` there, then `cat`)."""
    skill = re.match(re.escape(parts[0]) + r"(?![\w-])", after)
    return bool(skill) and bool(re.search(r"(?<![\w-])" + re.escape(parts[-1]) + r"(?![\w-])", after[skill.end():]))


def consulted(transcript: Path, skills: Path) -> dict:
    """What is recorded beside the answer: the skill files the agent read, and what each call of the pre-order
    check said. `skills_read` names `<skill>/<file>` for each file under `skills` that a call which answered
    without an error loaded or named. A file that was only listed counts too, and an empty list means none was
    seen, not that none was read (look into the kept log then)."""
    files = [p.relative_to(skills).parts for p in skills.rglob("*") if p.is_file()]
    seen, asking, orders = set(), {}, {}
    for event in events(transcript):
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                asked, text = block.get("input") or {}, json.dumps(block.get("input"))
                loaded = str(asked.get("skill", "")).rsplit(":", 1)[-1] if block["name"] == "Skill" else None
                asking[block["id"]] = {
                    "/".join(parts) for parts in files
                    if "/".join(parts) in text or any(named_in(after, parts) for after in text.split("skills/")[1:])
                    or (parts[0] == loaded and parts[1:] == ("SKILL.md",))}
                if block["name"].rsplit("__", 1)[-1] == "run_pre_order_check":
                    orders[block["id"]] = None
            elif block.get("type") == "tool_result":
                if not block.get("is_error"):
                    seen |= asking.get(block.get("tool_use_id"), set())
                if block.get("tool_use_id") in orders:
                    body = block.get("content")
                    if isinstance(body, list):
                        body = " ".join(b.get("text", "") for b in body if isinstance(b, dict))
                    orders[block["tool_use_id"]] = said_by_check(str(body))
    return {"skills_read": sorted(seen), "pre_order_said": list(orders.values())}


def report_points(page: str) -> list[str] | None:
    """The sentences of one order report, each in its longest form; [] when the page says nothing was checked,
    None when the page cannot be read."""
    listed = re.search(r'<ul class="counts">.*?</ul><p>.*?</p>(.*?)<h2>What was not checked</h2>', page, re.DOTALL)
    if not listed:
        return [] if re.search(r'<p class="first">Nothing was checked', page) else None
    points = []
    # a point is one paragraph and, when it was shortened, the folded text behind it; a section may hold many
    for shown, folded in re.findall(r"<p>(.*?)</p>(<details>.*?</details>)?", listed.group(1), re.DOTALL):
        points.append(html.unescape(max([shown, *re.findall(r"<p>(.*?)</p>", folded, re.DOTALL)], key=len)))
    return points


def read_reports(run_dir: Path, ran: list) -> dict:
    """Every report the run left, anywhere on its side. `points` null: unknown, never "nothing in it"."""
    pages = sorted(p for p in run_dir.rglob(REPORT) if "env" not in p.relative_to(run_dir).parts[:1])
    points: list[str] | None = []
    for page in pages:
        found = report_points(page.read_text(encoding="utf-8", errors="replace"))
        if found is None:
            points = None
            break
        points += [t for t in found if t not in points]
    if not pages and any(status == "ok" for _, status in ran):
        points = None  # a tool that writes one answered, and none is there: it went where nothing stays
    return {"reports": len(pages), "points": points}


def keep_log(private: Path, into: Path) -> None:
    """The agent's whole log, for reading on the run's machine. It quotes the project's files, so it is not in
    --out and is never pushed; it lasts as long as the run's session does."""
    into.mkdir(parents=True, exist_ok=True)
    for name in ("transcript.jsonl", "stderr.txt", "prompt.txt"):
        if (private / name).is_file():
            shutil.copy(private / name, into / name)


def evaluate(run_dir: Path, private: Path, out: Path, meta: dict) -> dict:
    """What follows the agent: figures, answer, report, score."""
    seen = figures(private / "transcript.jsonl", out / "digest.jsonl")
    meta |= seen | consulted(private / "transcript.jsonl", private / "src" / ".claude" / "skills")
    keep_log(private, BASE / "log" / out.name)
    final = run_dir / "work" / "project"
    if (final / "answer.json").is_file():
        shutil.copy(final / "answer.json", out / "answer.json")
    (out / "report.json").write_text(json.dumps(read_reports(run_dir, seen["report_tools"]), indent=1),
                                     encoding="utf-8")
    again = private / "key-again" if meta.get("evaluated_again") else private / "key"
    if not again.exists():
        export(KEY_COMMIT, ["evals/kit_815_key"], again)
    scored = subprocess.run([str(private / "venv" / "bin" / "python"), str(again / "evals" / "kit_815_key" / "score.py"),
                             str(private / "given"), str(final), str(private / "transcript.jsonl"),
                             str(out / "score.json")], capture_output=True, text=True)
    meta["scored"] = scored.returncode == 0 and (out / "score.json").is_file()
    if not meta["scored"]:
        print(scored.stderr[-1500:])
    return meta


def kept_files(name: str) -> tuple[Path, Path]:
    """(the private folder, the agent's folder) of the one run of this container that was not evaluated."""
    privates = [d for d in PRIVATE.glob(f"{name}*")
                if not d.name.startswith(f"{name}-") and (d / "transcript.jsonl").is_file()]
    if len(privates) != 1:
        sys.exit(f"kit: {len(privates)} kept runs named {name}, not one: nothing evaluated")
    private = privates[0]
    return private, Path((private / "run_dir.txt").read_text(encoding="utf-8"))


def evaluate_only(group: str, n: int, kit_commit: str) -> int:
    """Only what follows the agent, on the files a run kept. No agent is started."""
    name = f"{group}{n}"
    out = BASE / "out" / name
    if (out / "meta.json").exists() or (out / "score.json").exists():
        sys.exit(f"kit: {out} holds a finished result already")
    private, run_dir = kept_files(name)
    out.mkdir(parents=True, exist_ok=True)
    servers = digest(private / "transcript.jsonl", out / "digest.jsonl")
    if servers is None:
        sys.exit("kit: the kept transcript shows no start of an agent: nothing evaluated")
    result = {}
    for event in events(private / "transcript.jsonl"):
        if event.get("type") == "result":
            result = event
    took = result.get("duration_ms")
    meta = {"group": group, "n": n, "trial": False, "kit_commit": kit_commit, "server_commit": SERVER_COMMIT,
            "key_commit": KEY_COMMIT, "started": None, "model": MODEL, "effort": EFFORT, "server_status": servers,
            "wall_seconds": None if took is None else round(took / 1000, 1), "exit_code": None, "timed_out": None,
            "certificates_ok": None, "evaluated_again": True}
    meta = evaluate(run_dir, private, out, meta)
    if not meta["scored"]:
        sys.exit("kit: the scorer failed: nothing is finished, the kept files are unchanged")
    (out / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(json.dumps(meta))
    print(f"kit: result in {out}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--group", choices="AC", required=True)
    parser.add_argument("--n", type=int, choices=range(1, 5), required=True)
    parser.add_argument("--trial", action="store_true", help="the real task, scored; does not count")
    parser.add_argument("--probe", action="store_true", help="a harmless prompt on the surroundings; not scored")
    parser.add_argument("--evaluate-only", action="store_true", help="score the files a broken run kept")
    parser.add_argument("--kit-commit", help="with --evaluate-only: the commit the run was started with")
    args = parser.parse_args()
    if os.geteuid() != 0 or REPO.parent == Path("/"):
        sys.exit("kit: needs root and a checkout in a folder of its own")
    if args.evaluate_only:
        if args.trial or args.probe or not args.kit_commit:
            sys.exit("kit: --evaluate-only takes --kit-commit and neither --trial nor --probe")
        return evaluate_only(args.group, args.n, args.kit_commit)
    counted = not (args.trial or args.probe)
    if counted and COUNTED_LIMIT_S is None:
        sys.exit("kit: COUNTED_LIMIT_S is not set: no counted run yet")
    limit = COUNTED_LIMIT_S if counted else TRIAL_LIMIT_S
    name = f"{args.group}{args.n}" + ("-trial" if args.trial else "-probe" if args.probe else "")
    out, used = BASE / "out" / name, PRIVATE / "used"
    if out.exists() or (used.exists() and counted):
        sys.exit("kit: this container has done its run already; a run is not repeated")

    if any(BASE.glob("w*")):  # another agent's folder would be in this one's view
        sys.exit(f"kit: {BASE} holds the folder of an earlier run; a run takes a container of its own")
    BASE.mkdir(parents=True, exist_ok=True)
    PRIVATE.mkdir(parents=True, exist_ok=True)
    private = Path(tempfile.mkdtemp(prefix=name, dir=PRIVATE))
    run_dir = Path(tempfile.mkdtemp(prefix="w", dir=BASE))
    for sub in ("work", "home/.config/kicad/10.0", "config", "env"):
        (run_dir / sub).mkdir(parents=True)
    (private / "run_dir.txt").write_text(str(run_dir), encoding="utf-8")
    for table in ("sym-lib-table", "fp-lib-table"):
        shutil.copy(Path("/usr/share/kicad/template") / table, run_dir / "home/.config/kicad/10.0" / table)

    # the server at the pinned commit (it builds the project too), and the key
    export(SERVER_COMMIT, ["src", "pyproject.toml", "LICENSE", ".claude/skills", ".claude-plugin"], private / "src")
    builder = venv_with_server(private / "src", private / "venv")
    export(KEY_COMMIT, ["evals/kit_815_key"], private / "key")
    given = private / "given"
    run(builder, private / "key" / "evals" / "kit_815_key" / "build.py", given, "faulty", capture_output=True)
    for extra in [*given.glob("*.kicad_prl"), *given.glob(".boardproof")]:
        shutil.rmtree(extra) if extra.is_dir() else extra.unlink()
    shutil.copytree(given, run_dir / "work" / "project")
    server_args = install(run_dir / "env", private / "src", args.group)

    claude = shutil.which("claude")
    env = agent_env(run_dir, claude)
    lookup = subprocess.run(["env", "-i", *(f"{k}={v}" for k, v in env.items()), str(builder), "-c",
                             f"import httpx; httpx.get('{LOOKUP}', timeout=30)"], capture_output=True)
    prompt = PROBE if args.probe else (KIT / "prompt.md").read_text(encoding="utf-8")
    head = run("git", "-C", REPO, "rev-parse", "HEAD", capture_output=True, text=True)

    (private / "prompt.txt").write_text(prompt, encoding="utf-8")
    if counted:
        used.write_text(name, encoding="utf-8")
    started, clock = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), time.monotonic()
    with open(private / "prompt.txt", "rb") as sent, open(private / "transcript.jsonl", "wb") as transcript, \
            open(private / "stderr.txt", "wb") as errors:
        done = subprocess.run(command(run_dir, env, claude, server_args, args.group, limit), stdin=sent,
                              stdout=transcript, stderr=errors)
    wall = round(time.monotonic() - clock, 1)
    out.mkdir(parents=True)  # only now: the agent must not find it
    servers = digest(private / "transcript.jsonl", out / "digest.jsonl")
    if servers is None:  # the agent never started: no run has happened
        if counted:
            used.unlink()
        print((private / "stderr.txt").read_text(errors="replace")[-600:])
        sys.exit(f"kit: the agent did not start, see {out.rename(out.with_name(name + '-not-started'))}")
    meta = {"group": args.group, "n": args.n, "trial": not counted, "kit_commit": head.stdout.strip(),
            "server_commit": SERVER_COMMIT, "key_commit": KEY_COMMIT, "started": started, "wall_seconds": wall,
            "exit_code": done.returncode, "timed_out": done.returncode in (124, 137), "model": MODEL,
            "effort": EFFORT, "server_status": servers, "certificates_ok": lookup.returncode == 0, "limit_s": limit,
            "scored": False}
    if args.probe:
        meta |= figures(private / "transcript.jsonl", out / "digest.jsonl")
    else:
        meta = evaluate(run_dir, private, out, meta)
    (out / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(json.dumps(meta))
    print(f"kit: result in {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
