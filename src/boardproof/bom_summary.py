"""The standard answer of check_bom_against_lcsc (issue 865): short, with complete counts.

An answer within BUDGET is returned as it is. A longer one first loses the fixed rule texts, which the tool's
description states; if it then fits, every line stays. A still longer one goes to the file of ``output_detail``
(issue 792), and no text of the short answer is ever cut. Always there, whole: every field that is no list of lines,
findings_by_code, one row per kind of finding and per reason why a part was not checked. Then, each item only whole
and only while it fits: the references of the error kinds, the errors, the references of the other kinds and one
example message each, the references of the parts not checked. What does not fit is counted under left_out, which
says how to get it. What is always there may be over LIMIT by itself; the answer then says so."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from boardproof import output_detail

# BUDGET leaves room under LIMIT, the ticket's figure, for what the client gets beside this (read_from and the like).
BUDGET = 7000
LIMIT = 8000
_HOW = "call again with detail=true: the complete answer, when it fits one answer or there is no file"
# Replaced by the short forms below.
_REPLACED = ("lines", "value_findings", "skipped", "data", "parts_not_checked", "error_references", "not_found")
_RULE_TEXTS = ("package_rules", "name_rules", "value_rules")  # fixed texts, the same in every answer
_SEVERITIES = ("error", "warning", "info")


def _groups(rows: list[tuple[tuple[str, ...], str]]) -> list[tuple[tuple[str, ...], list[str]]]:
    """(key, references) in the order the keys first appear; a reference stands once under a key."""
    found: dict[tuple[str, ...], dict[str, None]] = {}
    for key, reference in rows:
        found.setdefault(key, {})[reference] = None
    return [(key, list(references)) for key, references in found.items()]


def _without_rule_texts(complete: dict) -> dict:
    data = {k: v for k, v in (complete.get("data") or {}).items() if k not in _RULE_TEXTS}
    return {**data, "rules": "in the tool's description"}


class _Filled:
    """The answer while it is filled: an item is added whole, and taken back when the answer would be over BUDGET."""

    def __init__(self, answer: dict) -> None:
        self.answer = answer

    def add(self, apply: Callable[[], None], undo: Callable[[], None]) -> bool:
        apply()
        if output_detail.size(self.answer) <= BUDGET:
            return True
        undo()
        return False

    def references(self, rows: list[tuple[dict, list[str]]]) -> None:
        """One reference of each row in turn, so that no kind takes the room of the others."""
        at = 0
        while rows:
            still = []
            for row, references in rows:
                def apply(row: dict = row, value: str = references[at]) -> None:
                    row.setdefault("references", []).append(value)
                    self._count(row, -1)

                def undo(row: dict = row) -> None:
                    row["references"].pop()
                    if not row["references"]:
                        del row["references"]
                    self._count(row, 1)

                if self.add(apply, undo) and at + 1 < len(references):
                    still.append((row, references))
            rows, at = still, at + 1

    def _count(self, row: dict, by: int) -> None:
        row["references_left_out"] = row.get("references_left_out", 0) + by
        self.answer["left_out"]["references"] += by
        if not row["references_left_out"]:
            del row["references_left_out"]


def _short(complete: dict, full_lists: dict) -> dict:
    findings = [(line["reference"], f) for line in complete["lines"] for f in line["findings"]]
    by_code: dict[str, dict[str, int]] = {}
    for _, found in findings:
        kinds = by_code.setdefault(found["severity"], {})
        kinds[found["code"]] = kinds.get(found["code"], 0) + 1
    example: dict[str, str] = {}
    for _, found in findings:
        example.setdefault(found["code"], found["message"])
    order = {severity: n for n, severity in enumerate(_SEVERITIES)}
    kinds_of = sorted(_groups([((f["severity"], f["code"]), ref) for ref, f in findings]),
                      key=lambda g: (order.get(g[0][0], len(order)), g[0][1]))
    errors = _groups([((f["code"], f["message"]), ref) for ref, f in findings if f["severity"] == "error"])
    missed = _groups([((row["reason"],), row["reference"]) for row in complete.get("parts_not_checked", [])])

    kinds = [({"severity": severity, "code": code, "parts": len(who), "references_left_out": len(who)}, who)
             for (severity, code), who in kinds_of]
    not_checked = [({"reason": reason, "parts": len(who), "references_left_out": len(who)}, who) for (reason,), who in missed]
    how = (f"the complete answer is in the file {full_lists['path']}" if "path" in full_lists else
           "no file could be written: call again with detail=true for the whole answer")
    kept = {k: v for k, v in complete.items() if k not in _REPLACED}
    out: dict[str, Any] = {k: kept.pop(k) for k in ("status", "ok", "reason") if k in kept}
    out.update({"full_lists": full_lists, "findings_by_code": by_code, "finding_kinds": [row for row, _ in kinds], "errors": []})
    if missed:
        out["not_checked_by_reason"] = [row for row, _ in not_checked]
        out["parts_not_checked_count"] = len(complete["parts_not_checked"])
    if complete.get("not_found"):
        out["not_found_count"] = len(complete["not_found"])
    out["left_out"] = {"errors": len(errors), "references": sum(len(who) for _, who in [*kinds, *not_checked]), "how_to_get": how}
    out["data"] = _without_rule_texts(complete)
    out.update(kept)

    filled = _Filled(out)
    error_kinds = [(row, who) for row, who in kinds if row["severity"] == "error"]
    filled.references(error_kinds)
    for (code, message), who in errors:
        def apply(code: str = code, message: str = message, who: list[str] = who) -> None:
            out["errors"].append({"code": code, "message": message, "references": who})
            out["left_out"]["errors"] -= 1

        def undo() -> None:
            out["errors"].pop()
            out["left_out"]["errors"] += 1

        filled.add(apply, undo)
    others = [(row, who) for row, who in kinds if row["severity"] != "error"]
    filled.references(others)
    for row, _ in others:
        filled.add(lambda row=row: row.update(example=example[row["code"]]), lambda row=row: row.pop("example"))
    filled.references(not_checked)

    if not out["left_out"]["errors"] and not out["left_out"]["references"]:
        del out["left_out"]
    if output_detail.size(out) > LIMIT:
        full_lists["over_size_limit"] = (f"what is always given (statuses, reasons, sheet problems, counts and kinds) is over "
                                         f"{LIMIT} characters by itself and is not cut")
    return out


def answer(complete: dict, *, project: Path, detail: bool) -> dict:
    """``complete`` if it fits (a refusal always does), else the short answer. ``detail=True`` returns ``complete`` when
    it fits one answer (output_detail.ANSWER_LIMIT) or when there is no file for it."""
    if "lines" not in complete or output_detail.size(complete) <= (output_detail.ANSWER_LIMIT if detail else BUDGET):
        return complete
    if not detail:
        without = {**complete, "data": _without_rule_texts(complete)}
        if output_detail.size(without) <= BUDGET:
            return without
    full_lists = {**output_detail.keep_complete(complete, project), "how_to_see": _HOW}
    if detail:
        if "path" not in full_lists:
            return {**complete, "full_lists": {**full_lists, "note": "nothing is cut here"}}
        full_lists["why"] = f"detail=true is over {output_detail.ANSWER_LIMIT} characters, so this is the short answer"
    return _short(complete, full_lists)
