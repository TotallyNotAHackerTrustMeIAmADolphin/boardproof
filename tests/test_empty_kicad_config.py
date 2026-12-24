"""``empty_kicad_config`` is asked for by name, never set for the whole suite (issue 623): some runs
must see the installed library tables, as a user's machine has them."""

from __future__ import annotations

import ast
import os
from pathlib import Path

import pytest

NAME = "empty_kicad_config"


def test_a_test_that_does_not_ask_does_not_get_the_empty_configuration(request):
    assert NAME not in request.fixturenames, f"{NAME} is set for the whole suite"
    assert not Path(os.environ.get("KICAD_CONFIG_HOME", "")).name.startswith("empty-kicad-config")


def test_only_the_fixture_in_conftest_touches_the_kicad_configuration():
    tree = ast.parse((Path(__file__).parent / "conftest.py").read_text(encoding="utf-8"))
    fixture = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == NAME)
    assert [ast.unparse(d) for d in fixture.decorator_list] == ["pytest.fixture"], f"{NAME} must not be autouse"
    inside = set(ast.walk(fixture))
    docstrings = {n.value for n in ast.walk(tree) if isinstance(n, ast.Expr)}
    stray = [n.lineno for n in ast.walk(tree)
             if isinstance(n, ast.Constant) and isinstance(n.value, str) and n not in inside and n not in docstrings
             and ("KICAD_CONFIG_HOME" in n.value or n.value == NAME)]
    assert not stray, f"conftest.py lines {stray} set or request the empty configuration outside the fixture"


def test_an_unmarked_test_that_asks_gets_an_empty_folder(empty_kicad_config):
    assert os.environ["KICAD_CONFIG_HOME"] == str(empty_kicad_config)
    assert list(empty_kicad_config.iterdir()) == []


@pytest.mark.installed_library_tables
def test_a_marked_test_keeps_the_machines_configuration(request):
    before = os.environ.get("KICAD_CONFIG_HOME")
    assert request.getfixturevalue(NAME) is None
    assert os.environ.get("KICAD_CONFIG_HOME") == before
