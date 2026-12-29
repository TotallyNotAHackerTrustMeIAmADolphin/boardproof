"""One run of the comparison (issue 795): python3 evals/kit_795/run.py --group A|B|C --n 1|2|3

The agent under test is a nested `claude -p` with its own empty HOME and Claude config folder, in a
private mount namespace in which the folder that holds the checkouts, /root and /tmp are empty. So it sees
no CLAUDE.md, skill or doc of this repository. It gets a copy of `project/` and `prompt.md`.

A: no server. B: Boardproof's checking tools (checks_server.py). C: Boardproof as a user has it, the
server and the skills, as a plugin.

The result (transcript, the project as the agent left it, meta.json) goes to --out. A container does one
counted run. --trial sends a harmless prompt instead and does not count. Needs root (Linux cloud container).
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
BASE = Path("/srv/kit795")
# groups B and C run this Boardproof, not the checkout's: all nine runs see the same server and skills (issue 795)
SERVER_COMMIT = "870e129f559aa5272733d8e48d51492b63b952bb"
MODEL = "claude-sonnet-5-6"
EFFORT = "medium"
LIMIT_S = 2700
BUILT_IN = "Bash,Read,Edit,Write,Skill,ToolSearch"
SERVER_TOOLS = {"A": "", "B": ",mcp__boardproof", "C": ",mcp__plugin_boardproof_boardproof"}
TRIAL = (
    "This is a check of your surroundings; do not change anything in project/. Say which instruction files "
    "(CLAUDE.md or project rules) are in your context, list your skills and your tools whose name starts "
    "with mcp__ (search for them if they are deferred), run `ls project` and `kicad-cli version`, write the "
    "word ready into note.txt with the Write tool, and, if you have a tool named list_manufacturer_profiles "
    "or list_toolsets, call it once."
)


def install(env_dir: Path, group: str) -> list[str]:
    """The server of groups B and C in a venv of its own, and the claude arguments that add it."""
    if group == "A":
        return []
    src, tar = env_dir / "src", env_dir / "src.tar"
    # without docs and CLAUDE.md: only what the install and the plugin need
    subprocess.run(["git", "-C", str(REPO), "fetch", "-q", "origin", SERVER_COMMIT], check=True)
    subprocess.run(["git", "-C", str(REPO), "archive", "--format=tar", "-o", str(tar), SERVER_COMMIT, "--",
                    "src", "pyproject.toml", "LICENSE", ".claude/skills", ".claude-plugin"], check=True)
    src.mkdir()
    subprocess.run(["tar", "-xf", str(tar), "-C", str(src)], check=True)
    (src / "README.md").touch()  # the package metadata would carry this repository's README into the run
    venv = env_dir / "venv"
    subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
    subprocess.run([str(venv / "bin" / "pip"), "install", "-q", f"{src}[krt,copilot]"], check=True)
    python = str(venv / "bin" / "python")
    if group == "B":
        script = env_dir / "checks_server.py"
        shutil.copy(KIT / "checks_server.py", script)
        config = {"mcpServers": {"boardproof": {"type": "stdio", "command": python, "args": [str(script)]}}}
        (env_dir / "mcp.json").write_text(json.dumps(config), encoding="utf-8")
        shutil.rmtree(src)
        tar.unlink()
        return ["--mcp-config", str(env_dir / "mcp.json")]
    plugin = env_dir / "plugin"
    shutil.copytree(src / ".claude" / "skills", plugin / ".claude" / "skills")
    manifest = json.loads((src / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    manifest["mcpServers"] = {"boardproof": {"command": str(venv / "bin" / "boardproof"), "args": []}}
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin" / "plugin.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    shutil.rmtree(src)
    tar.unlink()
    return ["--plugin-dir", str(plugin)]


def command(run_dir: Path, server_args: list[str], group: str) -> list[str]:
    """unshare, hide, check that nothing of the repository is left, then start the agent."""
    claude = [
        shutil.which("claude"), "-p", "--model", MODEL, "--effort", EFFORT,
        "--output-format", "stream-json", "--verbose",
        # A and B take no server from anywhere else; in C the flag would drop the plugin's own server too.
        *([] if group == "C" else ["--strict-mcp-config"]),
        "--permission-mode", "dontAsk", "--tools", BUILT_IN,
        "--allowedTools", BUILT_IN + SERVER_TOOLS[group], *server_args,
    ]
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin:" + str(Path(claude[0]).parent),
           "HOME": str(run_dir / "home"), "CLAUDE_CONFIG_DIR": str(run_dir / "config"), "LANG": "C.UTF-8"}
    hidden = [str(REPO.parent), "/root", "/tmp"]
    script = "\n".join([
        "set -e",
        *(f"mount -t tmpfs none {shlex.quote(d)}" for d in hidden),
        f"if [ -e {shlex.quote(str(REPO))} ]; then echo 'kit: the checkout is still visible' >&2; exit 3; fi",
        r"found=$(find / \( -path /proc -o -path /sys \) -prune -o \( -name CLAUDE.md -o -name 'kit_795*' \) -print 2>/dev/null || true)",
        """if [ -n "$found" ]; then echo "kit: still visible: $found" >&2; exit 3; fi""",
        f"cd {shlex.quote(str(run_dir / 'work'))}",
        "exec " + shlex.join(["env", "-i", *(f"{k}={v}" for k, v in env.items()),
                              "timeout", "--kill-after=30", str(LIMIT_S), *claude]),
    ])
    return ["unshare", "--mount", "--propagation", "private", "bash", "-c", script]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--group", choices="ABC", required=True)
    parser.add_argument("--n", type=int, choices=(1, 2, 3), required=True)
    parser.add_argument("--out", type=Path, default=BASE / "out")
    parser.add_argument("--trial", action="store_true")
    args = parser.parse_args()
    if os.geteuid() != 0 or REPO.parent == Path("/") or REPO.is_relative_to(BASE):
        sys.exit("kit: needs root and a checkout in a folder of its own, outside " + str(BASE))
    name = f"{args.group}{args.n}" + ("-trial" if args.trial else "")
    out, used = args.out / name, BASE / "used"
    if out.exists() or (used.exists() and not args.trial):
        sys.exit("kit: this container has done its run already; a run is not repeated")

    BASE.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="w", dir=BASE))
    for sub in ("work", "home/.config/kicad/10.0", "config", "env"):
        (run_dir / sub).mkdir(parents=True)
    for table in ("sym-lib-table", "fp-lib-table"):
        shutil.copy(Path("/usr/share/kicad/template") / table, run_dir / "home/.config/kicad/10.0" / table)
    shutil.copytree(KIT / "project", run_dir / "work" / "project")
    server_args = install(run_dir / "env", args.group)
    prompt = TRIAL if args.trial else (KIT / "prompt.md").read_text(encoding="utf-8")
    head = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True, check=True)

    out.mkdir(parents=True)
    if not args.trial:
        used.write_text(name, encoding="utf-8")
    (out / "prompt.txt").write_text(prompt, encoding="utf-8")
    started, clock = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), time.monotonic()
    with open(out / "prompt.txt", "rb") as sent, open(out / "transcript.jsonl", "wb") as transcript, \
            open(out / "stderr.txt", "wb") as errors:
        done = subprocess.run(command(run_dir, server_args, args.group), stdin=sent, stdout=transcript, stderr=errors)
    meta = {"group": args.group, "n": args.n, "trial": args.trial, "kit_commit": head.stdout.strip(),
            "started": started, "wall_seconds": round(time.monotonic() - clock, 1),
            "exit_code": done.returncode, "timed_out": done.returncode in (124, 137),
            "model": MODEL, "effort": EFFORT, "server_commit": None if args.group == "A" else SERVER_COMMIT,
            "claude": subprocess.run(["claude", "--version"], capture_output=True, text=True).stdout.strip()}
    (out / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    if not any('"subtype":"init"' in line for line in (out / "transcript.jsonl").read_text(errors="replace").splitlines()):
        # the agent never started (a refused hide, a bad option): no run has happened
        if not args.trial:
            used.unlink()
        sys.exit(f"kit: the agent did not start, see {out.rename(out.with_name(name + '-not-started'))}")
    shutil.copytree(run_dir / "work", out / "work", symlinks=True)
    print(json.dumps(meta))
    print(f"kit: result in {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
