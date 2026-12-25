"""replace_symbols: pads of the footprint that get no net after the swap (GitHub issue 516), with real kicad-cli.

A symbol with fewer pins than the footprint has pads was accepted without a word. Which pins exist is
read from kicad-cli's netlist before and after, which pads exist from the raw ``(pad ...)`` tokens of
the library footprint. A footprint that cannot be read is reported as unknown, never as fine.
"""

from __future__ import annotations

import os
from pathlib import Path

import shutil

import pytest

from boardproof import kicad_cli
from tests._kicad_faults import rewrite_bytes
from tests import test_replace_symbols as base
from tests.test_replace_symbols import _replace, _tools

_need_kicad_cli, sheet = base._need_kicad_cli, base.sheet  # the fixtures of the replace_symbols tests

SOIC8 = "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"
R0603 = "Resistor_SMD:R_0603_1608Metric"


def _template_table() -> Path:
    """The global table KiCad copies on its first start."""
    return kicad_cli.find_kicad_cli().parent.parent / "share" / "kicad" / "template" / "fp-lib-table"


@pytest.fixture(autouse=True)
def config_home(tmp_path, monkeypatch) -> Path:
    """A KiCad configuration of this test's own, with the global table KiCad creates on first start (its template)."""
    version = ".".join(kicad_cli._run(["version"]).stdout.split(".")[:2])
    home = tmp_path / "kicad-config"
    (home / version).mkdir(parents=True)
    shutil.copyfile(_template_table(), home / version / "fp-lib-table")
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(home))
    for name in [n for n in os.environ if n.endswith(("_FOOTPRINT_DIR", "_TEMPLATE_DIR"))]:
        monkeypatch.delenv(name)
    return home / version


def _footprint(sch, ref: str, value: str) -> None:
    out = _tools()["set_properties"](str(sch), [{"reference": ref, "set": {"Footprint": value}}])
    assert out["ok"] is True, out


def _check(result: dict, ref: str = "R1") -> dict:
    entry = next(e for e in result.get("replaced", result.get("would_replace")) if e["reference"] == ref)
    assert len(entry["pad_check"]) == 1, entry["pad_check"]
    return entry["pad_check"][0]


@pytest.mark.parametrize("dry_run", [True])
def test_pads_without_a_pin_on_the_new_symbol_are_warned_with_the_nets_they_lose(sheet, dry_run):
    _footprint(sheet, "R1", SOIC8)
    result = _replace(sheet, [{"reference": "R1", "lib_id": "parts:OnlyOne"}], allow_connectivity_change=True, dry_run=dry_run)
    assert result["ok"] is True, result
    check = _check(result)
    assert check["status"] == "pads_without_net" and check["footprint"] == SOIC8 and check["reference"] == "R1"
    assert check["pads_without_pin"] == ["2", "3", "4", "5", "6", "7", "8"]
    assert check["pads_losing_net"] == [{"pad": "2", "net": "/GNDX"}]  # pads 3 to 8 never had a net
    assert result["warnings"] == [check]


def test_the_tool_text_says_what_the_pad_check_reports():
    text = " ".join(_tools()["replace_symbols"].__doc__.split())
    for part in ("pad_check", "warnings", "pads_without_net", "pads_losing_net", "unknown", "not that the pads are fine", "not placed"):
        assert part in text, part


# --------------------------------------------------------------------------- the review of 23f9930: ok only when the library is proven


def _raw(path: Path, text: str) -> None:
    """A library table with exactly this text (no tool writes these shapes)."""
    if not path.is_file():
        shutil.copyfile(_template_table(), path)
    rewrite_bytes(path, lambda _old: text.encode("utf-8"))


def _entry(nick: str, uri: str, kind: str = "KiCad", extra: str = "") -> str:
    return f'(lib (name "{nick}") (type "{kind}") (uri "{uri}") (options "") (descr "") {extra})'


def _table_text(*entries: str) -> str:
    return "(fp_lib_table (version 7) " + " ".join(entries) + ")"
