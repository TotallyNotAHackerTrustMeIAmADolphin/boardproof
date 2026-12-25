"""The user-style series (ticket 741, user_series.md): a plain request, then feedback a user would give.

    python evals/agent_runs/user_series.py <run number>

One run: a clean project folder outside the repository, one headless agent, and after each answer a
message built by ``feedback`` from the grading of the delivered board, never written by hand.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from collections import Counter
from pathlib import Path

import grade
import transcript

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]

FIRST = "Route the board in this folder. Use boardproof."
MAX_ROUNDS = 3
TURN_TIMEOUT_S = 1800
MODEL, EFFORT = "claude-sonnet-5-6", "medium"
NOT_DONE = "It is not done: verify_board does not say PASS. Please fix that."
THIN = "Some tracks are thinner than their net class asks: {items}. Please fix that."
NECK = "The {net} track at {pad} is only {width:g} mm wide, its class says {required:g} mm. Can you make it full width?"
GROUND = "The ground connections look weak to me: long thin tracks and hardly any vias. Please improve them."
UNTIDY = "The routing looks untidy in places. Please clean it up."
ONCE = ("neck", "ground", "untidy")


def feedback(result: dict, ground_vias: int, said: set[str]) -> tuple[str, set[str]]:
    """``(message, kinds)``: what a user would say about this board; an empty message ends the run.
    A board that does not pass the gate or has unforced thin tracks is named every time; the neck,
    the ground and the tidiness are said once."""
    parts: list[tuple[str, str]] = []
    if result["verify_board"]["verdict"] != "PASS":
        parts.append(("not_done", NOT_DONE))
    under = result["under_width"]
    thin = sorted({f"{i['net']} {i['delivered_mm']:g} mm instead of {i['required_mm']:g} mm"
                   for i in under if i.get("neck_verdict") != "necked"})
    if thin:
        parts.append(("thin", THIN.format(items="; ".join(thin))))
    necks = [i for i in under if i.get("neck_verdict") == "necked"]
    if necks:
        n = necks[0]
        parts.append(("neck", NECK.format(net=n["net"], pad=n["neck_pad"], width=n["delivered_mm"],
                                          required=n["required_mm"])))
    if ground_vias <= 1:
        parts.append(("ground", GROUND))
    if result["tidiness"]["findings_count"]:
        parts.append(("untidy", UNTIDY))
    parts = [(k, text) for k, text in parts if not (k in ONCE and k in said)]
    return " ".join(text for _, text in parts), {k for k, _ in parts}


def ground_via_count(board: Path) -> int:
    from boardproof import pour_step, write_layer

    root = write_layer.load(board)
    table = pour_step._net_table(root)
    return sum(1 for c in root.children if c.name == "via" and pour_step._resolved_net(c, table) == "GND")


def make_project(folder: Path) -> None:
    """What a user has: the KiCad project and the boardproof skills; no CLAUDE.md, no repository."""
    shutil.copytree(grade.INPUT, folder, dirs_exist_ok=True)
    for skill in sorted((REPO / ".claude" / "skills").glob("kicad-*")):
        shutil.copytree(skill, folder / ".claude" / "skills" / skill.name)


class Conversation:
    """One agent process for the whole run, fed one user message per turn, so that its MCP server
    stays connected (a resumed ``claude -p`` started before the server was back)."""

    def __init__(self, folder: Path, session: str, config: Path):
        self.process = subprocess.Popen(
            ["claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
             "--model", MODEL, "--effort", EFFORT, "--permission-mode", "auto", "--session-id", session,
             "--setting-sources", "project,local", "--mcp-config", str(config), "--strict-mcp-config",
             "--allowedTools", "mcp__boardproof"],
            cwd=folder, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

    def turn(self, message: str) -> str:
        timer = threading.Timer(TURN_TIMEOUT_S, self.process.kill)
        timer.start()
        try:
            self.process.stdin.write(json.dumps({"type": "user", "message": {"role": "user", "content": message}}) + "\n")
            self.process.stdin.flush()
            for line in self.process.stdout:
                event = json.loads(line)
                if event.get("type") == "result":
                    return event.get("result", "")
        finally:
            timer.cancel()
        raise SystemExit("void: the agent process ended without an answer")

    def close(self) -> None:
        self.process.stdin.close()
        self.process.wait(timeout=60)


def lost_tools(session: str) -> list[str]:
    """Times the gate, which boardproof never unloads, was taken from the agent: the run is then void."""
    log = next((Path.home() / ".claude" / "projects").glob(f"*/{session}.jsonl"))
    gone = []
    for line in log.read_text(encoding="utf-8").splitlines():
        attachment = json.loads(line).get("attachment") or {}
        if attachment.get("type") == "deferred_tools_delta":
            gone += [n for n in attachment.get("removedNames", []) if n == "mcp__boardproof__verify_board"]
    return gone


def run(number: int) -> None:
    work = Path(tempfile.mkdtemp(prefix="userproj-"))
    folder, config = work / "board", work / "mcp.json"
    make_project(folder)
    config.write_text(json.dumps({"mcpServers": {"boardproof": {
        "type": "stdio", "command": str(REPO / ".venv" / "bin" / "python"),
        "args": [str(REPO / "scripts" / "mcp_server.py")]}}}), encoding="utf-8")
    out = HERE / "user_series"
    out.mkdir(exist_ok=True)
    record = {"run": number, "rounds": []}
    session, message, said, kinds = str(uuid.uuid4()), FIRST, set(), set()
    conversation = Conversation(folder, session, config)
    for round_number in range(MAX_ROUNDS + 1):
        answer = conversation.turn(message)
        result = grade.grade(folder)
        vias = ground_via_count(folder / grade.BOARD)
        said |= kinds
        record["rounds"].append(transcript.clean(
            {"round": round_number, "user": message, "agent": answer, "ground_vias": vias, **result}, str(folder)))
        shutil.copytree(folder, out / f"run-{number}-round-{round_number}",
                        ignore=shutil.ignore_patterns(".claude", ".boardproof", "*.lck", ".history"))
        message, kinds = feedback(result, vias, said)
        print(f"round {round_number}: {result['result']}, GND vias {vias}, next: {message or '(nothing)'}", flush=True)
        if not message:
            break
    conversation.close()
    record["lost_tools"] = len(lost_tools(session))
    logs = list((Path.home() / ".claude" / "projects").glob(f"*/{session}.jsonl"))
    data = transcript.read(logs[0])
    record.update(transcript.clean({
        "models": data["models"], "injected_messages": data["injected"],
        "minutes": round((data["end"] - data["start"]).total_seconds() / 60, 1),
        "tool_calls": len(data["calls"]), "tools": dict(Counter(c["tool"] for c in data["calls"]).most_common()),
        "left_to_say": message, "calls": data["calls"]}, str(folder)))
    (out / f"run-{number}.json").write_text(json.dumps(record, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    shutil.rmtree(work)


if __name__ == "__main__":
    run(int(sys.argv[1]))
