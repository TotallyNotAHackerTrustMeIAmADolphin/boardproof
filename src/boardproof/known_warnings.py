"""The warnings a board had when its rules were pinned, and which of the gate's warnings are new since then (issue 642).

``pin_rule_baseline`` stores them in the baseline file, ``verify_board`` lists the new ones first. What is new is decided by
``drc_compare.compare_drc_results``, finding by finding; there is no comparison here. Nothing here is a verdict input, and what
could not be compared is said, never read as "no new warnings".
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Collection
from typing import Any

from boardproof import drc_compare
from boardproof.drc_limits import list_limit

KEY = "known_warnings"  # in the baseline file; outside rules_digest, with a digest of its own
OTHER_WAY = "compare_drc_results (verification toolset) compares two pcb_run_drc results, which is no verify_board verdict"
_SHARED = "two items of the board share a uuid this warning names, so it cannot be told whether it was there at the pin"
_UNREADABLE = "its type, words or items could not be read, so it cannot be told whether it was there at the pin"


def _digest(state: dict) -> str:
    told = {k: v for k, v in state.items() if k != "digest"}
    return hashlib.sha256(json.dumps(told, sort_keys=True).encode("utf-8")).hexdigest()


def _on_shared_uuid(told: dict) -> bool:
    return bool(told.get("reported", {}).get("shared_uuid"))


def _stored(entry: Any) -> dict:
    """What the comparison reads of a finding, and nothing else; unreadable items stay unreadable."""
    items = entry.get("items")
    readable = isinstance(items, list) and all(isinstance(i, dict) for i in items)
    return {**{k: entry.get(k) for k in ("type", "severity", "description")},
            "items": [{k: i.get(k) for k in ("description", "pos")} for i in items] if readable else None}


def pinned(warnings: list[dict], cut: Collection[str], load: Callable[[], Any], run: dict) -> dict:
    """The state for the baseline file. ``cut``: the kinds whose list KiCad cut; ``load`` gives the parsed board; ``run``: what
    decides which warnings a run can show (``parity``: ``proven``, ``unproven`` or ``no_schematic``; ``kicad_version``)."""
    told = drc_compare.told_apart(warnings, load()) if warnings else []
    state = {"status": "complete", "count": len(told), "cut": sorted(cut), "on_shared_uuid": sum(map(_on_shared_uuid, told)), "run": run,
             "entries": [_stored(e) for e in told]}
    return {**state, "digest": _digest(state)}


def not_read(why: str) -> dict:
    return {"status": "not_read", "reason": why}


def without_entries(state: dict) -> dict:
    """For the answer of ``pin_rule_baseline``: the count, not the list."""
    return {k: v for k, v in state.items() if k not in ("entries", "digest")}


def not_compared(why: str) -> dict:
    return {"status": "not_compared", "new": None, "known": None, "reasons": [why],
            "statement": f"No warning was compared with an earlier state ({why}), so nothing is said about new ones; {OTHER_WAY}."}


def _unusable(baseline: dict) -> str | None:
    state = baseline.get(KEY)
    if state is None:
        return "the baseline holds no warnings: it was pinned before they were stored, or is a rules dict; pin again before the next change"
    if not isinstance(state, dict):
        return "the baseline's warnings are malformed; pin again before the next change"
    if state.get("status") == "not_read":
        return f"the warnings could not be read at the pin: {state.get('reason')}"
    if "entries" not in state:
        return "the inline result of pin_rule_baseline holds only the number of warnings; pass baseline_path"
    if state.get("digest") != _digest(state) or state.get("status") != "complete":
        return "the baseline's warnings were edited: they no longer match their digest; pin again before the next change"
    return None


def compare(baseline: dict, warnings: list[dict], cut: Collection[str], load: Callable[[], Any], *,
            changed: Collection[str], unproven: bool, run: dict) -> tuple[dict[int, str | None], dict]:
    """``(new, summary)``: per index of a new warning the reason why it only counts as new, or None. ``changed``: the pinned rule
    settings that differ now; ``unproven``: the rules are not proven to be the pinned ones; ``run``: as in ``pinned``."""
    if why := _unusable(baseline):
        return {}, not_compared(why)
    state = baseline[KEY]
    told = [{**e, "index": n} for n, e in enumerate(drc_compare.told_apart(warnings, load()))] if warnings else []
    compared = drc_compare.compare_graded(state["entries"], told, same_rules=not changed)
    new = {}
    for entry in compared["new"]:
        new[entry["index"]] = _SHARED if _on_shared_uuid(entry) else _UNREADABLE if drc_compare._key("violations", entry) is None else None
    reasons = list(compared["incomplete_reasons"])
    if unproven and not changed:
        reasons.append("the rules are not proven to be the pinned ones (incomplete_reasons)")
    reasons += _run_doubts(state["run"], run)
    if state["on_shared_uuid"]:
        reasons.append(f"{state['on_shared_uuid']} warning(s) at the pin named a uuid that two items shared, so one that is still there counts as new")
    if untold := sum(why is not None for why in new.values()):
        reasons.append(f"{untold} warning(s) only count as new, because it cannot be told (new_because: a shared uuid, or not readable)")
    for when, kinds in (("at the pin", state["cut"]), ("now", cut)):
        reasons += [f"KiCad cut its list of {kind} {when} (at {list_limit(kind)})" for kind in sorted(kinds)]
    return new, {"status": "partly_compared" if reasons else "compared", "new": len(new), "known": len(warnings) - len(new),
                 "reasons": reasons, "statement": _statement(len(new), len(warnings), reasons)}


def _run_doubts(then: dict, now: dict) -> list[str]:
    """Why the two runs may not show the same warnings. Parity is compared only when it is proven on both sides or neither has a
    schematic: kicad-cli skips a schematic it cannot read without a word."""
    doubts = []
    unproven = [when for when, run in (("at the pin", then), ("now", now)) if run["parity"] not in ("proven", "no_schematic")]
    if unproven:
        doubts.append(f"it is not proven that KiCad compared the whole schematic (schematic parity) {' and '.join(unproven)}, so warnings of that check may be missing there")
    elif then["parity"] != now["parity"]:
        doubts.append(f"a schematic was compared (schematic parity) only {'now' if now['parity'] == 'proven' else 'at the pin'}, so warnings of that check are on one side only")
    if not then["kicad_version"] or not now["kicad_version"]:
        doubts.append("the KiCad version of the pin or of this run is not known: checks and words can differ")
    elif then["kicad_version"] != now["kicad_version"]:
        doubts.append(f"the pin was made with KiCad {then['kicad_version']}, this run with {now['kicad_version']}: checks and words can differ")
    return doubts


def _statement(new: int, total: int, reasons: list[str]) -> str:
    if not reasons:
        return f"{new} of {total} warning(s) are new since the pin." if total else "KiCad reports no warnings."
    return (f"{new} of {total} warning(s) are not among those of the pin, but the comparison is incomplete, so a listed one may be old "
            f"and a new one may be missing: {'; '.join(reasons)}.")
