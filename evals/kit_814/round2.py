"""The bar of round 2 (issue 814): python round2.py <out folder of a run> x 4

The four runs of group B, against group B of the eight counted runs (kit 6e2edfa5, server 11c88557): the mean cost
at least a quarter below theirs, and no more failed checks than there (there were none). Refused: anything but the
runs B1 to B4 of one kit and server, on their start project and versions, checked. A run without a cost figure
leaves the cost part undecided.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

# group B of the counted runs: cost in USD, failed checks, tool calls
OLD_COSTS = (1.3626489999999998, 2.089636900000001, 1.4812785999999996, 1.1411451000000001)
OLD_MEAN = sum(OLD_COSTS) / len(OLD_COSTS)  # 1.5187
OLD_FAILED = 0
OLD_CALLS = 62.5
SAME = ("kit_commit", "server_commit", "model", "effort", "limit_s", "given_sha256", "claude_version", "kicad_version")


def bar(runs: list[tuple[dict, dict]]) -> dict:
    """`runs`: (meta.json, check.json) of each run."""
    metas = [meta for meta, _ in runs]
    if sorted((meta["group"], meta["n"]) for meta in metas) != [("B", n) for n in range(1, 5)]:
        raise ValueError("not the runs B1 to B4")
    if any(meta["trial"] or not meta.get("checked") for meta in metas):
        raise ValueError("a trial or an unchecked run does not count")
    for key in SAME:
        if len({meta[key] for meta in metas}) != 1:
            raise ValueError(f"the runs differ in {key}")
    failed = sum(len(check["mistakes"]) for _, check in runs)
    costs = [meta.get("cost_usd") for meta in metas]
    mean = None if any(c is None for c in costs) else sum(costs) / 4
    cheaper = None if mean is None else mean <= 0.75 * OLD_MEAN
    held = "not decided: a run has no cost figure" if cheaper is None else cheaper and failed <= OLD_FAILED
    if failed > OLD_FAILED:
        held = False
    return {"bar_held": held, "mean_cost_usd": mean, "old_mean_cost_usd": round(OLD_MEAN, 4),
            "at_most": round(0.75 * OLD_MEAN, 4), "failed_checks": failed, "old_failed_checks": OLD_FAILED,
            "mean_calls": sum(sum(meta["calls"].values()) for meta in metas) / 4, "old_mean_calls": OLD_CALLS,
            "costs": costs, "timed_out": [meta["n"] for meta in metas if meta.get("timed_out")],
            "flagged": [meta["n"] for meta in metas if meta.get("flagged")]}


def read(folder: Path) -> tuple[dict, dict]:
    return (json.loads((folder / "meta.json").read_text(encoding="utf-8")),
            json.loads((folder / "check.json").read_text(encoding="utf-8")))


if __name__ == "__main__":
    print(json.dumps(bar([read(Path(p)) for p in sys.argv[1:]]), indent=2))
