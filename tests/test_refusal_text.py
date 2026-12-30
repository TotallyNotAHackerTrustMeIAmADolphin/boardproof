"""An answer of a call that wrote never says "nothing was written" (issue 834)."""

from __future__ import annotations

import ast
import types
from pathlib import Path

import pytest

from boardproof import board_rules, sheet_rename, symbol_libs, write_layer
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


def _bad_extends() -> None:
    symbol_libs.parent_of(write_layer.parse_string('(symbol "A" (extends "B" "C"))'))


def _linked() -> None:
    raise write_layer.LinkedFileError("a.kicad_pcb")


@pytest.mark.parametrize(("refused", "kept"), [(_bad_extends, "extends token"), (_linked, "is a symbolic link")])
def test_a_refusal_that_reaches_an_answer_keeps_its_reason(refused, kept):
    with pytest.raises((SheetAuthoringError, write_layer.WriteLayerError)) as raised:
        refused()
    assert str(raised.value).endswith("nothing was written")
    assert kept in why_of(raised.value) and "nothing was written" not in why_of(raised.value)


def test_the_refusal_of_a_project_file_keeps_its_reason(tmp_path, monkeypatch):
    write_layer.save_project({}, tmp_path / "a.kicad_pro")

    def unreadable(_path):
        raise ValueError("stand-in")

    monkeypatch.setattr(board_rules, "_read_project", unreadable)
    with pytest.raises(SheetAuthoringError) as raised:
        sheet_rename._project_data(types.SimpleNamespace(root=tmp_path / "a.kicad_sch"))
    assert "cannot be read as JSON" in why_of(raised.value) and "nothing was written" not in why_of(raised.value)


# Handlers that may put str() of a refusal into an answer that is no refusal, with the reason.
ALLOWED = {
    ("assembly_variants.py", "_resolve_dnp"): "read-only: only list_assembly_variants calls it",
    ("symbol_flag_parity.py", "_symbols"): "read-only: check_symbol_flag_parity",
    ("sheet_editing.py", "_tree_for"): "find_root's refusal has no closing sentence; class_scope puts it through not_compared",
}


def _handlers(tree: ast.Module, name: str):
    for function in ast.walk(tree):
        if isinstance(function, ast.FunctionDef):
            for node in ast.walk(function):
                if isinstance(node, ast.ExceptHandler) and node.name and node.type:
                    caught = ast.unparse(node.type)
                    if "SheetAuthoringError" in caught or "symbol_derive._Refused" in caught or (name == "symbol_derive.py" and "_Refused" in caught):
                        yield function.name, node


def _refuses(statement: ast.stmt) -> bool:
    text = ast.unparse(statement)
    return isinstance(statement, ast.Raise) or isinstance(statement, ast.Return) and any(
        word in text for word in ("'incomplete'", "'error'", "'refused'", "refusal(", "refuse(", "_incomplete(", "_refuse("))


def _takes_whole_text(node: ast.AST, caught: str) -> bool:
    """str(), repr(), format(), % and an f-string of the refusal, and its args."""
    values: list[ast.AST] = []
    if isinstance(node, ast.Call) and ast.unparse(node.func).rsplit(".", 1)[-1] in ("str", "repr", "format"):
        values = list(node.args)
    elif isinstance(node, ast.FormattedValue):
        values = [node.value]
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        values = node.right.elts if isinstance(node.right, ast.Tuple) else [node.right]
    elif isinstance(node, ast.Attribute) and node.attr == "args":
        values = [node.value]
    return any(ast.unparse(value) == caught for value in values)


def _found(source: str, name: str) -> set[tuple[str, str]]:
    """(file, function) of every handler that takes the whole text outside a ``raise`` and a returned refusal, judged statement
    by statement. Not seen: a second name for the exception (``e = exc``), ``exc.__str__()``, ``map(str, [exc])``, a name built
    from strings, ``getattr``, a helper that gets the exception and calls ``str`` itself, and a handler that catches a base
    class such as ``Exception``."""
    out = set()
    for function, handler in _handlers(ast.parse(source), name):
        statements = [n for top in handler.body for n in ast.walk(top) if isinstance(n, ast.stmt)]
        for statement in statements:
            own = [statement]  # the statement's nodes without the statements nested in it
            while own:
                node = own.pop()
                if _takes_whole_text(node, handler.name) and not _refuses(statement):
                    out.add((name, function))
                own += [child for child in ast.iter_child_nodes(node) if not isinstance(child, ast.stmt)]
    return out


def test_no_answer_but_a_refusal_takes_the_whole_text_of_a_refusal():
    found = set().union(*(_found(path.read_text(encoding="utf-8"), path.name) for path in SRC.rglob("*.py")))
    assert found - set(ALLOWED) == set(), "pass the refusal itself to sheet_authoring.why_of (or sheet_rename.not_compared)"
    assert set(ALLOWED) - found == set(), "remove the entry that no longer applies"


@pytest.mark.parametrize("body", [
    "return {'status': 'ok', 'note': str(exc)}",
    "return {'status': 'ok', 'note': f'no: {exc}'}",
    "return {'status': 'ok', 'note': 'no: %s' % exc}",
    "return {'status': 'ok', 'note': exc.args[0]}",
    "return None, {'note': f'({exc})'}\n        return refusal(exc), {}",
    "if x:\n            return {'status': 'ok', 'note': str(exc)}\n        raise",
])
def test_the_scan_sees_a_new_caller(body):
    source = f"def tool():\n    try:\n        pass\n    except SheetAuthoringError as exc:\n        {body}\n"
    assert _found(source, "m.py") == {("m.py", "tool")}
