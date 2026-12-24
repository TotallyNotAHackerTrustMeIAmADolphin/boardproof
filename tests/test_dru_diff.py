"""compare_custom_rules: the rule-by-rule diff of two states of a .kicad_dru (GitHub issue 357).

The .kicad_dru texts here are written under tmp_path, the one tolerated hand-written KiCad file in tests (P2).
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from boardproof import dru_diff, kicad_cli
from tests._table import pick
from tests import _pair_fixture as fx
from tests._hermetic_git import apply_hermetic_env, run_git

# The downstream case: a mains-to-SELV rule lowered from 8.0 to 2.5 mm (clearance and creepage) next to an
# intended change of another rule.
OLD = """(version 1)
(rule "mains_selv"
  (condition "A.hasNetclass('MAINS') && B.hasNetclass('SELV')")
  (constraint clearance (min 8.0mm))
  (constraint creepage (min 8.0mm)))
(rule "signal_width"
  (constraint track_width (min 0.2mm) (opt 0.25mm)))
(rule "untouched"
  (condition "A.hasNetclass('USB')")
  (constraint clearance (min 0.3mm)))
"""
NEW = OLD.replace("(min 8.0mm)", "(min 2.5mm)").replace("(min 0.2mm) (opt 0.25mm)", "(min 0.25mm) (opt 0.3mm)")


def test_a_higher_max_is_loosened_and_a_dropped_min_is_unknown():
    old = '(version 1)\n(rule "r" (constraint length (min 5mm) (max 10mm)))\n'
    r = dru_diff.diff_rules(old, old.replace("(max 10mm)", "(max 20mm)"))
    assert r["changes"][0]["loosened"] is True
    r = dru_diff.diff_rules(old, old.replace("(min 5mm) ", ""))
    assert r["changes"][0]["loosened"] is None  # KiCad falls back to the class or board value: either way (issue 571)
    r = dru_diff.diff_rules(old, old.replace("(min 5mm)", "(min 6mm)"))
    assert r["changes"][0]["loosened"] is False


def test_a_reorder_is_unknown_because_the_last_matching_rule_wins():
    a = '(version 1)\n(rule "a" (constraint clearance (min 1mm)))\n(rule "b" (constraint clearance (min 2mm)))\n'
    b = '(version 1)\n(rule "b" (constraint clearance (min 2mm)))\n(rule "a" (constraint clearance (min 1mm)))\n'
    r = dru_diff.diff_rules(a, b)
    assert r["changes"] and all(c["change"] == "order_changed" and c["loosened"] is None for c in r["changes"])


def test_an_unparsed_state_is_incomplete_never_none_found():
    r = dru_diff.diff_rules(OLD, OLD + "(rule \"broken\" (constraint clearance (min 1mm))")
    assert r["status"] == "incomplete" and r["incomplete_reasons"]
    r = dru_diff.diff_rules(OLD, OLD.replace("(min 0.3mm)", "(min 0.3)"))  # unitless: KiCad drops the file
    assert r["status"] == "incomplete"
    r = dru_diff.diff_rules(OLD, OLD.replace("(min 0.3mm)", "(min fast)"))
    assert r["status"] != "none_found"


@pytest.fixture
def isolated_git(monkeypatch):
    """The user's git config (hooks, signing, templates) never reaches the test or the tool's own git call."""
    apply_hermetic_env(monkeypatch, identity=True)


def _git(cwd, *args):
    run_git(*args, cwd=cwd)


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_file_against_a_git_revision(tmp_path, isolated_git):
    repo = tmp_path / "repo"
    (repo / "hw").mkdir(parents=True)
    _git(repo, "init", "-q")
    dru = repo / "hw" / "b.kicad_dru"
    dru.write_text(OLD, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "x")
    dru.write_text(NEW, encoding="utf-8")
    r = dru_diff.compare_custom_rules(str(dru), git_revision="HEAD")
    assert r["loosened_rules"] == ["mains_selv"] and r["old_source"] == "HEAD:hw/b.kicad_dru"
    for bad in ("--output=x", "HEAD~1..HEAD", "HEAD...main", "^HEAD"):
        assert dru_diff.compare_custom_rules(str(dru), git_revision=bad)["status"] == "error", bad
    r = dru_diff.compare_custom_rules(str(dru), git_revision="nosuchrev")
    assert r["status"] == "incomplete"
    outside = tmp_path / "out.kicad_dru"
    outside.write_text(OLD, encoding="utf-8")
    assert dru_diff.compare_custom_rules(str(outside), git_revision="HEAD")["status"] == "error"


# --- the direction of a change (issue 571) ----------------------------------------------------------


def _clear(value: str, name: str = "r") -> str:
    return f'(rule "{name}" (constraint clearance {value}))\n'


LOOSE, TIGHT, NO_MIN = _clear("(min 0.1mm)"), _clear("(min 0.5mm)"), _clear("(max 1mm)")
# (old rules, new rules, the class clearances at which KiCad finds more and fewer violations afterwards)
EITHER_WAY = {
    "rule_removed": ((LOOSE, "", 0.8), (TIGHT, "", 0.2)),
    "rule_added": (("", TIGHT, 0.2), ("", LOOSE, 0.8)),
    "order_changed": ((TIGHT + _clear("(min 0.1mm)", "q"), _clear("(min 0.1mm)", "q") + TIGHT, 0.2),
                      (_clear("(min 0.1mm)", "q") + TIGHT, TIGHT + _clear("(min 0.1mm)", "q"), 0.2)),
    "value_changed": ((LOOSE, _clear("(max 1mm)"), 0.8), (NO_MIN, _clear("(min 0.1mm) (max 1mm)"), 0.8)),
}


@pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="kicad-cli not installed")
@pytest.mark.parametrize("change", pick(list(EITHER_WAY), 3))
def test_kicad_shows_both_directions_of_a_change_called_unknown(tmp_path: Path, monkeypatch, change: str) -> None:
    (tmp_path / "config").mkdir()
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path / "config"))
    board = fx.build_pair_board(tmp_path, classes=False)
    project = board.with_suffix(".kicad_pro")

    def violations(rules: str, class_mm: float) -> int:
        data = json.loads(project.read_text(encoding="utf-8"))
        for item in data["net_settings"]["classes"]:
            item["clearance"] = class_mm
        project.write_text(json.dumps(data), encoding="utf-8")
        board.with_suffix(".kicad_dru").write_text("(version 1)\n" + rules, encoding="utf-8")
        return len(fx.pair_violations(kicad_cli.run_drc(board)))

    (old, new, tightens_at), (old2, new2, loosens_at) = EITHER_WAY[change]
    assert violations(old, tightens_at) < violations(new, tightens_at)
    assert violations(old2, loosens_at) > violations(new2, loosens_at)
    for before, after in ((old, new), (old2, new2)):
        found = dru_diff.diff_rules("(version 1)\n" + before, "(version 1)\n" + after)["changes"]
        assert found and all(c["change"] == change and c["loosened"] is None for c in found), found


@pytest.mark.parametrize(
    "old, new, loosened",
    [
        ("(constraint skew (min 1mm))", "(constraint skew (min 0.5mm))", None),
    ],
)
def test_the_direction_is_what_the_values_prove(old, new, loosened) -> None:
    [change] = dru_diff.diff_rules(f'(version 1)\n(rule "r" {old})\n', f'(version 1)\n(rule "r" {new})\n')["changes"]
    assert change["loosened"] is loosened


def test_a_lower_value_and_a_lower_severity_are_loosened_together() -> None:
    old, new = (f'(version 1)\n(rule "r" (severity {s}) (constraint track_width (min {mm}mm)))\n' for s, mm in (("error", 1), ("ignore", 0.5)))
    assert [c["loosened"] for c in dru_diff.diff_rules(old, new)["changes"]] == [True, True]


@pytest.mark.parametrize(
    "old, new",
    [
        ("(severity ignore) (constraint clearance (min 5mm))", "(severity error) (constraint clearance (min 1mm))"),
    ],
)
def test_no_direction_is_claimed_beside_another_change_of_the_rule(old, new) -> None:
    changes = dru_diff.diff_rules(f'(version 1)\n(rule "r" {old})\n', f'(version 1)\n(rule "r" {new})\n')["changes"]
    assert len(changes) >= 2 and all(c["loosened"] is None for c in changes), changes


def test_a_changed_expression_is_never_nothing() -> None:
    old = '(version 1)\n(rule "r" (constraint clearance (min 5mm + 1mm)))\n'
    assert dru_diff.diff_rules(old, old)["status"] == "incomplete"
    r = dru_diff.diff_rules(old, old.replace("+ 1mm", "- 4mm"))
    assert r["status"] == "incomplete" and [c["loosened"] for c in r["changes"]] == [None]


def test_no_direction_is_claimed_for_a_name_used_twice() -> None:
    """Removing the first of two rules of one name pairs the wrong ones: the last one, which wins, did not change."""
    first, last = _clear("(min 8mm)"), _clear("(min 2mm)")
    r = dru_diff.diff_rules("(version 1)\n" + first + last, "(version 1)\n" + last)
    assert r["changes"] and all(c["loosened"] is None for c in r["changes"])


@pytest.mark.parametrize("side", ["old"])
def test_a_lone_cr_in_a_file_is_not_read_as_a_line_end(tmp_path, side) -> None:
    for name in ("old", "new"):
        end = b"\r" if name == side else b"\n"
        (tmp_path / f"{name}.kicad_dru").write_bytes(b"(version 1)\n# note" + end + b'(rule "r" (constraint clearance (min 1mm)))\n')
    r = dru_diff.compare_custom_rules(str(tmp_path / "new.kicad_dru"), other_dru_path=str(tmp_path / "old.kicad_dru"))
    assert r["status"] == "incomplete" and all(reason.startswith(side) for reason in r["incomplete_reasons"])
