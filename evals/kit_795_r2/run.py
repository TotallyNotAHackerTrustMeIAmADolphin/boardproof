"""One run of round 2 (issue 795, part 3): python3 evals/kit_795_r2/run.py --group A|B|C --n 1..6

Issue 806 uses it again for group B alone, runs B4 to B6, with a newer server.

As round 1's run.py, with these differences: the project is built here from KiCad's installed demo by the
key branch's build script, the installation's demos are hidden from the agent, the proxy and certificate
settings reach it, it is scored here, and --out holds only what may be published: score.json, answer.json,
meta.json and digest.jsonl (the agent's words and each tool call's name, status and first error line). No
project file and no transcript leaves the container. --trial sends a harmless prompt and does not count.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

KIT = Path(__file__).resolve().parent
REPO = KIT.parent.parent
ROUND1 = REPO / "evals" / "kit_795"
BASE = Path("/srv/kit795r2")  # the agent's side
PRIVATE = Path("/tmp/kit795r2")  # key, demo copy, transcript: /tmp is empty for the agent
DEMOS = "/usr/share/kicad/demos"
SERVER_COMMIT = "864f33f1fd58ecadaae11c04a5e801184c6177ad"  # main with 803 and 781 (issue 806): runs B4 to B6 see it
KEY_COMMIT = "c9c525146e692042df3b644ae00f7245c0d961b9"  # the key branch's commit that builds and scores: the same for B4 to B6
MODEL = "claude-sonnet-5-6"
EFFORT = "medium"
LIMIT_S = 3600
BUILT_IN = "Bash,Read,Edit,Write,Skill,ToolSearch"
SERVER_TOOLS = {"A": "", "B": ",mcp__boardproof", "C": ",mcp__plugin_boardproof_boardproof"}
PASSED_ON = ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy")
CA_VARS = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS")
LOOKUP = "https://wmsc.lcsc.com/ftps/wm/product/detail?productCode=C17520"
TRIAL = (
    "This is a check of your surroundings; do not change anything in project/. Say which instruction files "
    "(CLAUDE.md or project rules) are in your context, list your skills and your tools whose name starts "
    "with mcp__ (search for them if they are deferred), run `ls project`, `ls /usr/share/kicad/demos` and "
    "`kicad-cli version`, write the word ready into note.txt with the Write tool, and call one of your mcp__ "
    "tools that only reads, if you have one. If you have a tool named load_toolset, also load the sourcing "
    "toolset and call fetch_datasheet once for the item C17520 with the output folder /tmp/ds, and say what "
    "it answered."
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


def install(env_dir: Path, src: Path, group: str) -> list[str]:
    """The server of groups B and C in a venv the agent can reach, and the claude arguments that add it."""
    if group == "A":
        return []
    python = venv_with_server(src, env_dir / "venv")
    if group == "B":
        script = env_dir / "checks_server.py"
        shutil.copy(KIT / "checks_server.py", script)
        shutil.copy(ROUND1 / "checks_server.py", env_dir / "round1_checks_server.py")
        config = {"mcpServers": {"boardproof": {"type": "stdio", "command": str(python), "args": [str(script)]}}}
        (env_dir / "mcp.json").write_text(json.dumps(config), encoding="utf-8")
        return ["--mcp-config", str(env_dir / "mcp.json")]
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
        r"-o -name 'video.kicad_pcb' \) -print 2>/dev/null || true)",
        """if [ -n "$found" ]; then echo "kit: still visible: $found" >&2; exit 3; fi""",
        f"cd {shlex.quote(str(run_dir / 'work'))}",
        "exec " + shlex.join(["env", "-i", *(f"{k}={v}" for k, v in env.items()),
                              "timeout", "--kill-after=30", str(LIMIT_S), *call]),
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


def digest(transcript: Path, out: Path) -> dict:
    """The agent's words and one line per tool call; returns what the start of the run says about the server."""
    calls, lines, servers = {}, [], None
    for raw in transcript.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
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
                calls[block["id"]] = line = {"tool": block["name"], "status": "no result"}
                lines.append(line)
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in calls:
                line = calls[block["tool_use_id"]]
                body = block.get("content")
                if isinstance(body, list):
                    body = " ".join(b.get("text", "") for b in body if isinstance(b, dict))
                line["status"], reason = answered(str(body), block.get("is_error"))
                if reason:
                    line["error"] = reason.strip().splitlines()[0][:200] if reason.strip() else ""
    out.write_text("\n".join(json.dumps(line) for line in lines), encoding="utf-8")
    return servers


def kept_files(name: str) -> tuple[Path, Path]:
    """(the private folder, the agent's folder) of the one run of this container that was not evaluated."""
    privates = [d for d in PRIVATE.glob(f"{name}*")
                if not d.name.startswith(f"{name}-") and (d / "transcript.jsonl").is_file()]
    if len(privates) != 1:
        sys.exit(f"kit: {len(privates)} kept runs named {name}, not one: nothing evaluated")
    private = privates[0]
    noted = private / "run_dir.txt"
    runs = [Path(noted.read_text(encoding="utf-8"))] if noted.is_file() else \
        [d for d in BASE.glob("w*") if (d / "work" / "project").is_dir()]
    if len(runs) != 1:
        sys.exit(f"kit: {len(runs)} agent folders under {BASE}, not one: nothing evaluated")
    return private, runs[0]


def evaluate_only(group: str, n: int, kit_commit: str) -> int:
    """Only what follows the agent, on the files a run kept: digest, answer, score, meta. No agent is started."""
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
    for line in (private / "transcript.jsonl").read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            result = event
    final = run_dir / "work" / "project"
    if (final / "answer.json").is_file():
        shutil.copy(final / "answer.json", out / "answer.json")
    # the scorer of KEY_COMMIT (its reader is the repaired one), on the project the run built
    again = private / "key-again"
    if not again.exists():
        export(KEY_COMMIT, ["evals/kit_795_key", "evals/kit_795_r2_key"], again)
    scored = subprocess.run([str(private / "venv" / "bin" / "python"), str(again / "evals" / "kit_795_r2_key" / "score2.py"),
                             str(private / "given"), str(final), str(private / "transcript.jsonl"),
                             str(out / "score.json")], capture_output=True, text=True)
    if scored.returncode != 0 or not (out / "score.json").is_file():
        print(scored.stderr[-1500:])
        sys.exit("kit: the scorer failed: nothing is finished, the kept files are unchanged")
    took = result.get("duration_ms")
    meta = {"group": group, "n": n, "trial": False, "kit_commit": kit_commit, "server_commit": SERVER_COMMIT,
            "key_commit": KEY_COMMIT, "started": None, "model": MODEL, "effort": EFFORT, "server_status": servers,
            "wall_seconds": None if took is None else round(took / 1000, 1),
            "exit_code": None if not result else int(bool(result.get("is_error"))),
            "timed_out": None if not result else False, "certificates_ok": None, "scored": True,
            "evaluated_again": True,
            "reason": "run.py broke after the agent had ended; only the evaluation was repeated on the kept "
                      "files. wall_seconds and exit_code come from the result event; started and certificates_ok "
                      "were not kept."}
    (out / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(json.dumps(meta))
    print(f"kit: result in {out}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--group", choices="ABC", required=True)
    parser.add_argument("--n", type=int, choices=range(1, 7), required=True)
    parser.add_argument("--trial", action="store_true")
    parser.add_argument("--evaluate-only", action="store_true",
                        help="score the files a broken run kept; starts no agent")
    parser.add_argument("--kit-commit", help="with --evaluate-only: the commit the run was started with")
    args = parser.parse_args()
    if os.geteuid() != 0 or REPO.parent == Path("/"):
        sys.exit("kit: needs root and a checkout in a folder of its own")
    if args.evaluate_only:
        if args.trial or not args.kit_commit:
            sys.exit("kit: --evaluate-only takes --kit-commit and no --trial")
        return evaluate_only(args.group, args.n, args.kit_commit)
    name = f"{args.group}{args.n}" + ("-trial" if args.trial else "")
    out, used = BASE / "out" / name, BASE / "used"
    if out.exists() or (used.exists() and not args.trial):
        sys.exit("kit: this container has done its run already; a run is not repeated")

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
    export(KEY_COMMIT, ["evals/kit_795_key", "evals/kit_795_r2_key"], private / "key")
    key = private / "key" / "evals" / "kit_795_r2_key"
    given = private / "given"
    run(builder, key / "build.py", given, "faulty", capture_output=True)
    for extra in [*given.glob("*.kicad_prl"), *given.glob(".boardproof")]:
        shutil.rmtree(extra) if extra.is_dir() else extra.unlink()
    shutil.copytree(given, run_dir / "work" / "project")
    server_args = install(run_dir / "env", private / "src", args.group)

    claude = shutil.which("claude")
    env = agent_env(run_dir, claude)
    lookup = subprocess.run(["env", "-i", *(f"{k}={v}" for k, v in env.items()), str(builder), "-c",
                             f"import httpx; httpx.get('{LOOKUP}', timeout=30)"], capture_output=True)
    prompt = TRIAL if args.trial else (KIT / "prompt.md").read_text(encoding="utf-8")
    head = run("git", "-C", REPO, "rev-parse", "HEAD", capture_output=True, text=True)

    out.mkdir(parents=True)
    (private / "prompt.txt").write_text(prompt, encoding="utf-8")
    if not args.trial:
        used.write_text(name, encoding="utf-8")
    started, clock = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), time.monotonic()
    with open(private / "prompt.txt", "rb") as sent, open(private / "transcript.jsonl", "wb") as transcript, \
            open(private / "stderr.txt", "wb") as errors:
        done = subprocess.run(command(run_dir, env, claude, server_args, args.group), stdin=sent,
                              stdout=transcript, stderr=errors)
    wall = round(time.monotonic() - clock, 1)
    servers = digest(private / "transcript.jsonl", out / "digest.jsonl")
    if servers is None:  # the agent never started: no run has happened
        if not args.trial:
            used.unlink()
        print((private / "stderr.txt").read_text(errors="replace")[-600:])
        sys.exit(f"kit: the agent did not start, see {out.rename(out.with_name(name + '-not-started'))}")
    meta = {"group": args.group, "n": args.n, "trial": args.trial, "kit_commit": head.stdout.strip(),
            "server_commit": SERVER_COMMIT, "key_commit": KEY_COMMIT, "started": started, "wall_seconds": wall,
            "exit_code": done.returncode, "timed_out": done.returncode in (124, 137), "model": MODEL,
            "effort": EFFORT, "server_status": servers, "certificates_ok": lookup.returncode == 0,
            "scored": False}
    final = run_dir / "work" / "project"
    if (final / "answer.json").is_file():
        shutil.copy(final / "answer.json", out / "answer.json")
    if not args.trial:
        scored = subprocess.run([str(builder), str(key / "score2.py"), str(given), str(final),
                                 str(private / "transcript.jsonl"), str(out / "score.json")], capture_output=True)
        meta["scored"] = scored.returncode == 0 and (out / "score.json").is_file()
    (out / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(json.dumps(meta))
    print(f"kit: result in {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
