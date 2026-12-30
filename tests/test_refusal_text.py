"""An answer of a call that wrote never says "nothing was written" (issue 834)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from boardproof import sheet_rename
from boardproof.sheet_authoring import SheetAuthoringError, why_of

SRC = Path(__file__).parents[1] / "src" / "boardproof"


def test_a_refusal_keeps_the_sentence_and_the_note_of_a_call_that_wrote_has_only_the_cause():
    refused = SheetAuthoringError.unwritten("net_rules_unproven", "the classes cannot be read")
    assert str(refused) == "the classes cannot be read; nothing was written"
    assert sheet_rename.not_compared(refused)["net_class_note"] == "the net classes were not compared: the classes cannot be read"


@pytest.mark.parametrize("claim", ["x; nothing was written", "x. Nothing was written.", "stayed busy; nothing changed", "nothing is written"])
def test_a_text_that_still_claims_that_nothing_was_written_is_not_passed_on(claim):
    assert why_of(claim) == "the check was refused"
    assert why_of(SheetAuthoringError("some_code", claim)) == "the check was refused (some_code)"
    assert claim not in sheet_rename.not_compared(claim)["net_class_note"]


# Handlers that may put str() of a refusal into an answer that is no refusal, with the reason.
ALLOWED = {
    ("assembly_variants.py", "_resolve_dnp"): "read-only: only list_assembly_variants calls it",
    ("symbol_flag_parity.py", "_symbols"): "read-only: check_symbol_flag_parity",
    ("lib_refresh.py", "_judge"): "removes the closing sentence",
    ("sheet_editing.py", "_tree_for"): "find_root's refusal has no closing sentence; class_scope puts it through not_compared",
    ("sheet_editing.py", "set_properties"): "removes the closing sentence of the two skippable refusals",
    ("sheet_editing.py", "mutate"): "the same handler, seen from the inner function",
}


def _handlers(tree: ast.Module):
    for function in ast.walk(tree):
        if isinstance(function, ast.FunctionDef):
            for node in ast.walk(function):
                if isinstance(node, ast.ExceptHandler) and node.name and node.type and "SheetAuthoringError" in ast.unparse(node.type):
                    yield function.name, node


def _refuses(last: ast.stmt) -> bool:
    text = ast.unparse(last)
    return isinstance(last, ast.Raise) or isinstance(last, ast.Return) and any(
        word in text for word in ("'incomplete'", "'error'", "'refused'", "refusal(", "refuse(", "_incomplete(", "_refuse("))


def _whole_texts(handler: ast.ExceptHandler):
    for node in (n for statement in handler.body for n in ast.walk(statement)):
        if isinstance(node, ast.Call) and ast.unparse(node.func) in ("str", "repr") and node.args:
            value = node.args[0]
        elif isinstance(node, ast.FormattedValue):
            value = node.value
        else:
            continue
        if ast.unparse(value) == handler.name:
            yield node.lineno


def _found(source: str, name: str) -> set[tuple[str, str]]:
    return {(name, function) for function, handler in _handlers(ast.parse(source))
            if not _refuses(handler.body[-1]) and any(_whole_texts(handler))}


def test_no_answer_but_a_refusal_takes_the_whole_text_of_a_refusal():
    found = set().union(*(_found(path.read_text(encoding="utf-8"), path.name) for path in SRC.rglob("*.py")))
    assert found - set(ALLOWED) == set(), "pass the refusal itself to sheet_authoring.why_of (or sheet_rename.not_compared)"
    assert set(ALLOWED) - found == set(), "remove the entry that no longer applies"


@pytest.mark.parametrize("value", ["str(exc)", "f'no: {exc}'"])
def test_the_scan_sees_a_new_caller(value):
    source = f"def tool():\n    try:\n        pass\n    except SheetAuthoringError as exc:\n        return {{'status': 'ok', 'note': {value}}}\n"
    assert _found(source, "m.py") == {("m.py", "tool")}
