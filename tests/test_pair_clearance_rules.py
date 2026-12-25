"""Pairwise clearance rules between net classes, proposed and confirmed through board_rules (GitHub issue 131).

Real ``kicad-cli`` (10.0.7) DRC on a small board: two tracks 0.25 mm apart on the nets VCC (class Mains) and GND
(class Sense). Fixtures come from ``tests/_pair_fixture.py`` (built through the project's tools); a hand-written
rules file is made through ``dru.with_pairs`` and the write layer, never by raw text.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from boardproof import board_rules, dru, kicad_cli, write_layer
from tests import _pair_fixture as fx

HAND = (
    '(version 1)\n# hand-written, must survive\n'
    '(rule "Sense gap"\n\t(condition "A.NetClass == \'Sense\' && A.Type == \'Track\'")\n\t(constraint clearance (min 0.2mm)))\n'
)


def digest(directory: Path) -> dict[str, str]:
    return {
        str(p.relative_to(directory)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(directory.rglob("*"))
        if p.is_file()
    }


def put_rules(board: Path, text: str) -> None:
    """A hand-written rules file for a fixture: through the write layer (test fixtures never write raw KiCad text)."""
    write_layer.save_bytes(text.encode("utf-8"), board.with_suffix(".kicad_dru"), verify=lambda _p: None)


@pytest.fixture
def board(tmp_path: Path) -> Path:
    return fx.build_pair_board(tmp_path)


def probe_drc(path, **_kwargs):
    """A stand-in DRC that fires the load probe the way KiCad does once the file loaded (tests of the
    checkpoint's own logic; the real runs are the kicad-cli tests)."""
    text = Path(path).with_suffix(".kicad_dru").read_text(encoding="utf-8") if Path(path).with_suffix(".kicad_dru").exists() else ""
    loaded = dru.parse(text)[2] == []
    violations = [{"type": "track_width", "description": 'Rule "boardproof_probe_track"', "items": []}] if loaded else []
    return {**fx.EMPTY_REPORT, "violations": violations}


def apply(board: Path, tmp_path: Path, name: str = "rev", drc=None, **request) -> dict:
    proposal = board_rules.propose_board_rules(board, output_dir=tmp_path / name, **request)
    assert proposal["status"] == "proposed", proposal
    return board_rules.confirm_board_rules(board, proposal["revision_token"], parity="required", drc=drc or probe_drc)


def violations_of_pair(pcb: Path) -> list[dict]:
    return fx.pair_violations(kicad_cli.run_drc(pcb))


PAIR = [{"a": "Mains", "b": "Sense", "clearance": 0.6}]


# --- the confirm writes the rule and KiCad enforces it ---------------------------------------------


def test_confirm_writes_the_rules_file_and_kicad_reports_the_violating_pair(board: Path, tmp_path: Path) -> None:
    assert violations_of_pair(board) == []  # 0.25 mm apart, classes ask for 0.2: clean before
    before = digest(board.parent)
    result = apply(board, tmp_path, pair_clearances=PAIR, drc=kicad_cli.run_drc)
    assert result["status"] == "applied", result
    assert digest(board.parent) == before  # the source is untouched
    out = Path(result["output_pcb"])
    written = out.with_suffix(".kicad_dru").read_text(encoding="utf-8")
    assert dru.split_block(written)[2] == {("Mains", "Sense"): 0.6}
    assert result["rules_file_loaded_by_kicad"] is True
    found = violations_of_pair(out)
    assert len(found) == 1 and "boardproof pair clearance: Mains / Sense" in found[0]["description"]
    assert "0,6000" in found[0]["description"] or "0.6000" in found[0]["description"]
    assert found[0]["severity"] == "error"
    assert result["baseline_changed"] is True  # the rules file is part of the pinned baseline


# --- refusals ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("request_", "needle"),
    [
        ({"pair_clearances": [{"a": "Mains", "b": "Nope", "clearance": 0.5}]}, "not in the project"),
    ],
)
def test_bad_requests_are_refused_without_a_token(board: Path, request_, needle) -> None:
    result = board_rules.propose_board_rules(board, **request_)
    assert result["status"] == "error" and needle in result["reason"], result
    assert result.get("revision_token") is None


def test_hand_written_clearance_rule_after_the_block_is_warned_about(board: Path, tmp_path: Path) -> None:
    rev = Path(apply(board, tmp_path, "one", pair_clearances=PAIR)["output_pcb"])
    text = rev.with_suffix(".kicad_dru").read_text(encoding="utf-8")
    put_rules(rev, text + '(rule "late" (constraint clearance (min 0.3mm)))\n')
    result = board_rules.propose_board_rules(rev, pair_clearances=[{"a": "Mains", "b": "Sense", "clearance": 0.9}])
    assert result["status"] == "proposed"
    assert any("late" in w and "come after the managed block" in w for w in result["warnings"])


# --- the self-check: a malformed rule never reaches the revision --------------------------------------


def test_existing_rules_file_that_kicad_drops_fails_the_self_check_and_nothing_is_written(board: Path, tmp_path: Path) -> None:
    put_rules(board, '(version 1)\n(rule "broken" (constraint clearance (min 0.5)))\n')  # no unit: KiCad drops the file
    before = digest(board.parent)
    proposal = board_rules.propose_board_rules(board, pair_clearances=PAIR, output_dir=tmp_path / "rev")
    assert proposal["status"] == "proposed"
    result = board_rules.confirm_board_rules(board, proposal["revision_token"], parity="required", drc=kicad_cli.run_drc)
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert "without a unit" in json.dumps(result)
    assert not (tmp_path / "rev").exists() and digest(board.parent) == before
    # the token stays usable once the rules file is fixed... it does not: the source changed, so it is stale
    assert board_rules.propose_board_rules(board, pair_clearances=PAIR)["status"] == "proposed"


def test_kicad_not_loading_the_written_file_fails_the_self_check(board: Path, tmp_path: Path, monkeypatch) -> None:
    """A defect our own parser cannot see (here an unknown function KiCad rejects) is caught by the probe."""
    real = dru.pair_condition
    monkeypatch.setattr(dru, "pair_condition", lambda a, b: real(a, b).replace("A.NetClass", "A.NetKlass("))
    # the managed block no longer reads back as a canonical block: the reload comparison fires first
    proposal = board_rules.propose_board_rules(board, pair_clearances=PAIR, output_dir=tmp_path / "rev")
    result = board_rules.confirm_board_rules(board, proposal["revision_token"], parity="required", drc=kicad_cli.run_drc)
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert not (tmp_path / "rev").exists()


def test_wrong_value_on_disk_fails_the_reload_comparison(board: Path, tmp_path: Path, monkeypatch) -> None:
    real = dru.with_pairs
    monkeypatch.setattr(dru, "with_pairs", lambda text, pairs: real(text, {k: v / 2 for k, v in pairs.items()}))
    before = digest(board.parent)
    proposal = board_rules.propose_board_rules(board, pair_clearances=PAIR, output_dir=tmp_path / "rev")
    result = board_rules.confirm_board_rules(board, proposal["revision_token"], parity="required", drc=probe_drc)
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert result["mismatches"]["items"][0]["item"] == "pair Mains / Sense"
    assert not (tmp_path / "rev").exists() and digest(board.parent) == before


def test_changed_hand_written_text_fails_the_reload_comparison(board: Path, tmp_path: Path, monkeypatch) -> None:
    put_rules(board, HAND)
    real = dru.with_pairs
    monkeypatch.setattr(dru, "with_pairs", lambda text, pairs: real(text.replace("must survive", "altered"), pairs))
    proposal = board_rules.propose_board_rules(board, pair_clearances=PAIR, output_dir=tmp_path / "rev")
    result = board_rules.confirm_board_rules(board, proposal["revision_token"], parity="required", drc=probe_drc)
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert not (tmp_path / "rev").exists()


# --- review round 1 (issue 131) -------------------------------------------------------------------

def test_removing_a_pair_rule_that_raised_the_clearance_is_a_loosening_without_allow_loosen(board: Path, tmp_path: Path) -> None:
    rev = Path(apply(board, tmp_path, "one", pair_clearances=PAIR)["output_pcb"])
    result = board_rules.propose_board_rules(rev, remove_pair_clearances=[{"a": "Mains", "b": "Sense"}])
    assert result["status"] == "refused" and result["revision_token"] is None
    [loose] = [x for x in result["loosened"] if x["kind"] == "pair_clearance"]
    assert loose["before"] == 0.6 and loose["after"] == 0.2


def test_floor_is_the_larger_of_the_old_and_the_new_class_clearance(board: Path) -> None:
    raised = board_rules.propose_board_rules(
        board,
        netclasses=[{"name": "Mains", "clearance": 0.5}],
        pair_clearances=[{"a": "Mains", "b": "Sense", "clearance": 0.4}],
    )
    assert raised["status"] == "refused"  # the class is raised to 0.5 in the same request: 0.4 would relax it
    [loose] = [x for x in raised["loosened"] if x.get("kind") == "pair_clearance"]
    assert loose["before"] == 0.5
    # the class is lowered in the same request: the OLD value (0.2, Sense) still counts
    lowered = board_rules.propose_board_rules(
        board,
        netclasses=[{"name": "Sense", "clearance": 0.1}],
        pair_clearances=[{"a": "Mains", "b": "Sense", "clearance": 0.15}],
    )
    assert [x for x in lowered["loosened"] if x.get("kind") == "pair_clearance"][0]["before"] == 0.2


def test_a_probe_that_cannot_conclude_still_refuses_a_defect_the_parser_sees(board: Path, tmp_path: Path, monkeypatch) -> None:
    put_rules(board, '(version 1)\n(rule "broken" (constraint clearance (min 0.5)))\n')
    monkeypatch.setattr(dru, "load_probe", lambda *a, **k: {"loaded": None, "reason": "no target"})
    proposal = board_rules.propose_board_rules(board, pair_clearances=PAIR, output_dir=tmp_path / "rev")
    result = board_rules.confirm_board_rules(board, proposal["revision_token"], parity="required", drc=probe_drc)
    assert result["ok"] is False and result["code"] == "write_not_verified" and not (tmp_path / "rev").exists()
