"""Read an agent's transcript (ticket 741): enforce the limits, write the tool call log.

    python evals/agent_runs/transcript.py watch <transcript.jsonl> <workdir> <snapshot>
    python evals/agent_runs/transcript.py extract <transcript.jsonl> <workdir> --out <log.json>
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

MAX_MINUTES = 60
MAX_CALLS = 150
REPO = Path(__file__).resolve().parents[2]


def read(transcript: Path) -> dict:
    """Tool calls (in order, each id once), first and last time, models and the last text."""
    calls, seen, times, models, last_text = [], set(), [], Counter(), ""
    start, injected = None, []
    for line in Path(transcript).read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue  # a line still being written
        if entry.get("timestamp"):
            times.append(datetime.fromisoformat(entry["timestamp"].replace("Z", "+00:00")))
        message = entry.get("message")
        attachment = entry.get("attachment")
        if isinstance(attachment, dict) and attachment.get("type") == "queued_command":
            injected.append(attachment.get("prompt"))  # a message of the parent chat, replayed to the agent
        # The clock starts at the task, not at a replayed message that carries an older time.
        if start is None and entry.get("type") == "user" and isinstance(message, dict) \
                and isinstance(message.get("content"), str) and entry.get("timestamp"):
            start = times[-1]
        if entry.get("type") != "assistant" or not isinstance(message, dict):
            continue
        models[message.get("model")] += 1
        for block in message.get("content") or []:
            if block.get("type") == "tool_use" and block.get("id") not in seen:
                seen.add(block.get("id"))
                calls.append({"tool": block.get("name"), "input": block.get("input")})
            elif block.get("type") == "text" and block.get("text", "").strip():
                last_text = block["text"]
    return {"calls": calls, "injected": injected, "start": start, "end": times[-1] if times else None,
            "models": sorted(m for m in models if m), "last_text": last_text}


def clean(value, workdir: str):
    """No machine path in a committed log."""
    text = json.dumps(value, ensure_ascii=False)
    for old, new in ((workdir, "<workdir>"), (str(REPO), "<repo>"), (str(Path.home()), "<home>")):
        text = text.replace(old, new)
    return json.loads(text)


def watch(transcript: Path, workdir: Path, snapshot: Path) -> str:
    while True:
        data = read(transcript)
        minutes = (datetime.now(UTC) - data["start"]).total_seconds() / 60 if data["start"] else 0.0
        calls = len(data["calls"])
        # The 150th call may run; the folder is copied when the 151st appears or the time is up.
        if calls > MAX_CALLS or minutes >= MAX_MINUTES:
            shutil.copytree(workdir, snapshot, ignore=shutil.ignore_patterns("*.lck"))
            return f"LIMIT reached: {calls} tool calls, {minutes:.1f} minutes; folder copied"
        time.sleep(10)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["watch", "extract"])
    parser.add_argument("transcript", type=Path)
    parser.add_argument("workdir", type=Path)
    parser.add_argument("snapshot", type=Path, nargs="?")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    if args.command == "watch":
        print(watch(args.transcript, args.workdir, args.snapshot))
        return 0
    data = read(args.transcript)
    log = clean({
        "models": data["models"],
        "minutes": round((data["end"] - data["start"]).total_seconds() / 60, 1) if data["start"] else None,
        "tool_calls": len(data["calls"]),
        "tools": dict(Counter(c["tool"] for c in data["calls"]).most_common()),
        "final_message": data["last_text"],
        "injected_messages": data["injected"],
        "calls": data["calls"],
    }, str(args.workdir))
    args.out.write_text(json.dumps(log, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({k: log[k] for k in ("models", "minutes", "tool_calls", "tools")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
