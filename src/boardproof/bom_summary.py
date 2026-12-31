"""The standard answer of check_bom_against_lcsc (issue 865): short, with complete counts.

An answer within BUDGET is returned as it is. A longer one first loses the fixed rule texts, which the tool's
description states; if it then fits, every line stays. A still longer one goes to the file of ``output_detail`` (issue 792), and the
answer holds the counts, the errors, each further kind of finding once with its references, and the parts not checked
by reason. The lists keep other names than in the complete answer, so a cut list never poses as one. What does not fit
is counted where it is left out; ``findings_by_code`` counts every finding whatever is left out."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from boardproof import drc_summary, output_detail

# The client gets read_from and the like beside this, so it stays well under the 8000 of the ticket.
BUDGET = 7000
_HOW = "call again with detail=true: the complete answer, when it fits one answer or there is no file"
# Replaced by the short forms below; the fixed rule texts under data are in the tool's description.
_REPLACED = ("lines", "value_findings", "skipped", "data", "parts_not_checked", "error_references", "not_found")
_RULE_TEXTS = ("package_rules", "name_rules", "value_rules")  # fixed texts, the same in every answer
# (references kept per entry, characters of a text, entries kept of a list); None keeps all.
_STEPS = ((None, 600, None), (None, 300, None), (40, 250, None), (15, 200, 40), (8, 160, 20), (3, 120, 10), (1, 100, 5), (0, 80, 0))


def _cut(text: str, keep: int) -> str:
    return text if len(text) <= keep else text[:keep - 6] + " [cut]"


def _groups(rows: list[tuple[tuple[str, ...], str]]) -> list[tuple[tuple[str, ...], list[str]]]:
    """(key, references) in the order the keys first appear; a reference stands once under a key."""
    found: dict[tuple[str, ...], dict[str, None]] = {}
    for key, reference in rows:
        found.setdefault(key, {})[reference] = None
    return [(key, list(references)) for key, references in found.items()]


def _references(references: list[str], keep: int | None) -> dict[str, Any]:
    shown = references[:keep]
    left = len(references) - len(shown)
    return {"references": shown, **({"references_left_out": left} if left else {})}


def _entries(entries: list[dict], keep: int | None) -> list[Any]:
    left = len(entries) - len(entries[:keep])
    return [*entries[:keep], *([f"and {left} more, in the file"] if left else [])]


def _build(complete: dict, full_lists: dict, step: tuple, error_step: tuple) -> dict:
    refs, chars, keep = step
    error_refs, error_chars, error_keep = error_step
    findings = [(line["reference"], f) for line in complete["lines"] for f in line["findings"]]
    by_code: dict[str, dict[str, int]] = {}
    for _, found in findings:
        kinds = by_code.setdefault(found["severity"], {})
        kinds[found["code"]] = kinds.get(found["code"], 0) + 1

    errors = _groups([((f["code"], f["message"]), ref) for ref, f in findings if f["severity"] == "error"])
    rest = [(ref, f) for ref, f in findings if f["severity"] != "error"]
    example: dict[str, str] = {}
    for _, found in rest:
        example.setdefault(found["code"], found["message"])
    order = {"warning": 0, "info": 1}
    others = sorted(_groups([((f["severity"], f["code"]), ref) for ref, f in rest]), key=lambda g: (order.get(g[0][0], 2), g[0][1]))
    missed = _groups([((row["reason"],), row["reference"]) for row in complete.get("parts_not_checked", [])])
    not_found = complete.get("not_found", [])

    kept = {k: v for k, v in complete.items() if k not in _REPLACED}
    out: dict[str, Any] = {k: kept.pop(k) for k in ("status", "ok", "reason") if k in kept}
    if "reason" in out:
        out["reason"] = _cut(out["reason"], chars * 3)
    out.update({
        "full_lists": full_lists,
        "findings_by_code": by_code,
        "errors": _entries([{"code": code, "message": _cut(message, error_chars), **_references(who, error_refs)}
                            for (code, message), who in errors], error_keep),
        "other_findings": _entries([{"severity": severity, "code": code, "parts": len(who), "example": _cut(example[code], chars),
                                     **_references(who, refs)} for (severity, code), who in others], keep),
    })
    if missed:
        out["not_checked_by_reason"] = _entries([{"reason": _cut(reason, chars), "parts": len(who), **_references(who, refs)}
                                                 for (reason,), who in missed], keep)
        out["parts_not_checked_count"] = len(complete["parts_not_checked"])
    if not_found:
        out["not_found_count"] = len(not_found)
        out["not_found_shown"] = _references(not_found, refs)["references"]
    data = complete.get("data") or {}
    out["data"] = {k: data[k] for k in ("stage_and_package", "stock", "placed_footprint") if k in data}
    out.update({k: drc_summary._squeeze(v, keep, chars) for k, v in kept.items()})  # noqa: SLF001 - the one rule for this
    return out


def answer(complete: dict, *, project: Path, detail: bool) -> dict:
    """``complete`` if it fits (a refusal always does), else the short answer. ``detail=True`` returns ``complete`` when
    it fits one answer (output_detail.ANSWER_LIMIT) or when there is no file for it."""
    if "lines" not in complete or output_detail.size(complete) <= (output_detail.ANSWER_LIMIT if detail else BUDGET):
        return complete
    if not detail:
        data = {k: v for k, v in (complete.get("data") or {}).items() if k not in _RULE_TEXTS}
        without = {**complete, "data": {**data, "rules": "in the tool's description"}}
        if output_detail.size(without) <= BUDGET:
            return without
    full_lists = {**output_detail.keep_complete(complete, project), "how_to_see": _HOW}
    if detail:
        if "path" not in full_lists:
            return {**complete, "full_lists": {**full_lists, "note": "nothing is cut here"}}
        full_lists["why"] = f"detail=true is over {output_detail.ANSWER_LIMIT} characters, so this is the short answer"
    # Everything else gives way before an error does.
    tries = [(step, _STEPS[0]) for step in _STEPS] + [(_STEPS[-1], step) for step in _STEPS[1:]]
    for step, error_step in tries:
        short = _build(complete, full_lists, step, error_step)
        if output_detail.size(short) <= BUDGET:
            break
    return short
