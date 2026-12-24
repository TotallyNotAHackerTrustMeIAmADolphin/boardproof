"""The clearance coverage report (src/boardproof/clearance_coverage.py; GitHub issue 131).

What KiCad 10.0.7 does, measured with ``kicad-cli pcb drc`` (docs/ARCHITECTURE.md "Pair clearance rules"), and what
the report must say about it: every net pair with the rule that applies, the last matching rule winning, a rule
replacing the class clearance, and a rules file KiCad drops (one defect) never claimed to apply.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import board_rules, clearance_coverage, kicad_cli, raw_geometry, write_layer
from tests._table import pick
from tests import _pair_fixture as fx
from tests.test_pair_clearance_rules import HAND, probe_drc, put_rules
from tests._fixture_copy import copy_fixture

pytestmark = pytest.mark.usefixtures("empty_kicad_config")  # issue 623


@pytest.fixture
def board(tmp_path: Path) -> Path:
    return fx.build_pair_board(tmp_path)


def coverage(board: Path, **kw) -> dict:
    kw.setdefault("check_loading", False)
    kw.setdefault("limit", clearance_coverage.MAX_LIMIT)
    return clearance_coverage.report_clearance_coverage(board, **kw)


def pair(report: dict, a: str, b: str) -> dict:
    [item] = [i for i in report["net_pairs"]["items"] if {i["a"], i["b"]} == {a, b}]
    return item


def test_a_confirmed_pair_rule_is_reported_and_agrees_with_kicad(board: Path, tmp_path: Path) -> None:
    proposal = board_rules.propose_board_rules(
        board, pair_clearances=[{"a": "Mains", "b": "Sense", "clearance": 0.6}], output_dir=tmp_path / "rev"
    )
    done = board_rules.confirm_board_rules(board, proposal["revision_token"], parity="required", drc=kicad_cli.run_drc)
    out = Path(done["output_pcb"])
    report = coverage(out, check_loading=True)
    assert report["rules_file_loaded_by_kicad"] is True and report["status"] == "complete"
    item = pair(report, "VCC", "GND")
    assert item["source"] == "rule" and item["rule"] == "boardproof pair clearance: Mains / Sense"
    assert item["clearance_mm"] == 0.6 and item["managed_by_boardproof"] is True and item["checked"] is True
    # KiCad reports exactly this pair, naming the same rule and value
    [violation] = fx.pair_violations(kicad_cli.run_drc(out))
    assert item["rule"] in violation["description"]
    # pairs the rule does not name keep their class value
    assert pair(report, "VCC", "+3V3" if False else "Net-(D1-K)")["source"] in {"netclass", "board_minimum"}
    [rule] = report["rules"]
    assert rule["managed_by_boardproof"] is True and rule["constraints"] == [{"kind": "clearance", "min_mm": 0.6}]


def test_rule_with_unmodelled_condition_is_never_guessed(board: Path) -> None:
    put_rules(
        board,
        '(version 1)\n(rule "tracks only" (condition "A.NetClass == \'Mains\' && A.Type == \'Track\'") (constraint clearance (min 0.9mm)))\n',
    )
    report = coverage(board)
    item = pair(report, "VCC", "GND")
    assert item["source"] == "netclass" and item["may_be_overridden_by"] == ["tracks only"]
    assert report["status"] == "partial" and any("tracks only" in r for r in report["partial_reasons"])
    assert "may_be_overridden_by" not in pair(report, "GND", "Net-(D1-K)")  # the rule cannot touch this pair


def test_kicad_itself_decides_whether_the_file_loads(board: Path) -> None:
    put_rules(  # no defect a parser sees: the constraint name is unknown to KiCad
        board,
        '(version 1)\n(rule "typo" (condition "A.NetClass == \'Mains\'") (constraint clearence (min 0.9mm)))\n'
        '(rule "real" (condition "A.NetClass == \'Mains\' && B.NetClass == \'Sense\'") (constraint clearance (min 0.9mm)))\n',
    )
    report = coverage(board, check_loading=True)
    assert report["rules_file_loaded_by_kicad"] is False and report["rules_ignored_by_kicad"] is True
    assert pair(report, "VCC", "GND")["source"] == "netclass"
    put_rules(board, HAND)
    assert coverage(board, check_loading=True)["rules_file_loaded_by_kicad"] is True


def test_the_report_never_writes(board: Path) -> None:
    import hashlib

    def tree() -> dict:
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in board.parent.iterdir() if p.is_file()}

    put_rules(board, HAND)
    before = tree()
    clearance_coverage.report_clearance_coverage(board, check_loading=True, drc=probe_drc, limit=5)
    assert tree() == before
    assert write_layer  # imported for the put_rules fixture path


# --- review round 1 (issue 131) -------------------------------------------------------------------


def _board_with(tmp_path: Path, *nodes: str, strip_nets: bool = False, no_parse_check: bool = False) -> Path:
    """A copy of the golden board (older format) with extra S-expression nodes appended through the write
    layer, or with every (net ...) node removed."""
    from kicad_tools.schema import PCB
    from kicad_tools.sexp import parse_string

    copy_fixture(fx.GOLDEN_DIR, tmp_path / "proj")
    pcb = tmp_path / "proj" / fx.GOLDEN_NAME
    board = PCB.load(pcb)

    def strip(node) -> None:
        node.children[:] = [c for c in node.children if c.is_atom or c.name != "net"]
        for c in node.children:
            if not c.is_atom:
                strip(c)

    if strip_nets:
        strip(board._sexp)
    for text in nodes:
        board._sexp.append(parse_string(text))
    if no_parse_check:  # KiCad itself refuses some malformed nodes; the reader must refuse them too
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(write_layer, "parse_check", lambda *_a, **_k: [])
            write_layer.save_pcb(board, pcb)
    else:
        write_layer.save_pcb(board, pcb)
    return pcb


_SEG = '(segment (start 130 88) (end 140 88) (width 0.25) (layer "F.Cu") {net} (uuid "66666666-0000-4000-8000-000000000000"))'
BAD_NET_FORMS = {
    "three values": _SEG.format(net="(net 1 2 3)"),
    "undeclared number": _SEG.format(net="(net 99)"),
    "duplicate declaration": '(net 1 "DUP")',
}


def test_a_board_without_any_net_node_is_an_error_never_complete(tmp_path: Path) -> None:
    pcb = _board_with(tmp_path, strip_nets=True)
    assert board_rules._board_net_names(pcb) == set()
    report = coverage(pcb)
    assert report["status"] == "error" and "no nets" in report["reason"]
    assert "net_pairs" not in report


@pytest.mark.parametrize("form", pick(sorted(BAD_NET_FORMS), 1))
def test_an_unknown_net_form_is_refused_never_guessed(tmp_path: Path, form: str) -> None:
    pcb = _board_with(tmp_path, BAD_NET_FORMS[form], no_parse_check=True)
    with pytest.raises(raw_geometry.RawGeometryError):
        board_rules._board_net_names(pcb)
    report = coverage(pcb)
    assert report["status"] == "error" and "net_pairs" not in report, report
    proposal = board_rules.propose_board_rules(pcb, netclasses=[{"name": "X", "clearance": 0.2, "nets": ["VCC"]}],
                                               output_dir=tmp_path / "rev")
    assert proposal["status"] == "error", proposal


def test_a_backslash_in_a_net_name_is_read_as_the_shared_parser_reads_it() -> None:
    """Pinned, not endorsed: in a quoted string, two backslashes read as one backslash, backslash-n as a
    newline, and a backslash before any other character is dropped. The parser is not changed here."""
    from kicad_tools.sexp import parse_string

    def read(text: str) -> str:
        return raw_geometry.net_name(parse_string("(segment (net " + text + "))"))

    bs = chr(92)
    assert read('"A' + bs + bs + 'B"') == "A" + bs + "B"
    assert read('"A' + bs + 'nB"') == "A" + chr(10) + "B"
    assert read('"A' + bs + 'B"') == "AB"
