"""compare_custom_rules: the rule-by-rule diff of two states of a .kicad_dru (GitHub issue 357).

The .kicad_dru texts here are written under tmp_path, the one tolerated hand-written KiCad file in tests (P2).
"""

from __future__ import annotations

import shutil
import subprocess

import pytest

from boardproof import dru_diff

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


def _changes(result, rule):
    return [c for c in result["changes"] if c["rule"] == rule]


def test_a_lowered_mains_selv_distance_is_loosened_and_an_unchanged_rule_is_not_listed():
    r = dru_diff.diff_rules(OLD, NEW)
    assert r["status"] == "findings"
    mains = _changes(r, "mains_selv")
    assert {c["constraint"] for c in mains} == {"clearance", "creepage"}
    for c in mains:
        assert c["loosened"] is True
        assert c["old"]["min_mm"] == 8.0 and c["new"]["min_mm"] == 2.5
    width = _changes(r, "signal_width")
    assert len(width) == 1 and width[0]["loosened"] is False
    assert _changes(r, "untouched") == []
    assert r["summary"]["loosened"] == 2
    assert r["loosened_rules"] == ["mains_selv"]


@pytest.mark.parametrize(
    "new, change",
    [
        (OLD.replace("(constraint creepage (min 8.0mm))", ""), "constraint_removed"),
        (OLD.replace("'SELV'", "'LV'"), "condition_changed"),
        (OLD.replace('(rule "untouched"\n  (condition "A.hasNetclass(\'USB\')")\n  (constraint clearance (min 0.3mm)))\n', ""), "rule_removed"),
        (OLD + '(rule "late" (constraint clearance (min 0.1mm)))\n', "rule_added"),
        (OLD.replace("(min 0.3mm)", "(min 0.3mm) (max 1mm)"), "value_changed"),
        (OLD.replace('(constraint clearance (min 0.3mm)))', '(constraint clearance (min 0.3mm)) (severity ignore))'), "severity_changed"),
        (OLD.replace("(constraint track_width (min 0.2mm) (opt 0.25mm))", "(constraint track_width (min 0.2mm) (opt 0.25mm)) (layer F.Cu)"), "layer_changed"),
        (OLD.replace("(constraint creepage (min 8.0mm))", "(constraint creepage (min 8.0mm) (within_diff_pairs))"), "rule_text_changed"),
    ],
)
def test_every_kind_of_change_that_can_loosen_is_flagged(new, change):
    r = dru_diff.diff_rules(OLD, new)
    hits = [c for c in r["changes"] if c["change"] == change]
    assert hits, r["changes"]
    if change != "value_changed":  # adding a max is a tightening
        assert all(c["loosened"] for c in hits)


def test_a_higher_max_and_a_dropped_min_are_loosened():
    old = '(version 1)\n(rule "r" (constraint length (min 5mm) (max 10mm)))\n'
    r = dru_diff.diff_rules(old, old.replace("(max 10mm)", "(max 20mm)"))
    assert r["changes"][0]["loosened"] is True
    r = dru_diff.diff_rules(old, old.replace("(min 5mm) ", ""))
    assert r["changes"][0]["loosened"] is True
    r = dru_diff.diff_rules(old, old.replace("(min 5mm)", "(min 6mm)"))
    assert r["changes"][0]["loosened"] is False


def test_a_reorder_is_loosened_because_the_last_matching_rule_wins():
    a = '(version 1)\n(rule "a" (constraint clearance (min 1mm)))\n(rule "b" (constraint clearance (min 2mm)))\n'
    b = '(version 1)\n(rule "b" (constraint clearance (min 2mm)))\n(rule "a" (constraint clearance (min 1mm)))\n'
    r = dru_diff.diff_rules(a, b)
    assert r["changes"] and all(c["change"] == "order_changed" and c["loosened"] for c in r["changes"])


def test_same_rules_whitespace_and_comments_aside_is_none_found():
    r = dru_diff.diff_rules(OLD, OLD.replace("\n  ", "\n      "))
    assert r["status"] == "none_found" and r["changes"] == [] and r["summary"]["coverage_complete"] is True


def test_an_unparsed_state_is_incomplete_never_none_found():
    r = dru_diff.diff_rules(OLD, OLD + "(rule \"broken\" (constraint clearance (min 1mm))")
    assert r["status"] == "incomplete" and r["incomplete_reasons"]
    r = dru_diff.diff_rules(OLD, OLD.replace("(min 0.3mm)", "(min 0.3)"))  # unitless: KiCad drops the file
    assert r["status"] == "incomplete"
    r = dru_diff.diff_rules(OLD, OLD.replace("(min 0.3mm)", "(min fast)"))
    assert r["status"] != "none_found"


def test_lists_are_capped_at_fifty_unless_detail():
    old = "(version 1)\n" + "".join(f'(rule "r{i}" (constraint clearance (min 1mm)))\n' for i in range(60))
    new = old.replace("(min 1mm)", "(min 0.5mm)")
    r = dru_diff.diff_rules(old, new)
    assert r["summary"]["changes"] == 60 and len(r["changes"]) == 50 and r["changes_truncated"] is True
    assert len(dru_diff.diff_rules(old, new, detail=True)["changes"]) == 60


def test_file_against_file(tmp_path):
    (tmp_path / "old.kicad_dru").write_text(OLD, encoding="utf-8")
    (tmp_path / "b.kicad_dru").write_text(NEW, encoding="utf-8")
    r = dru_diff.compare_custom_rules(str(tmp_path / "b.kicad_dru"), other_dru_path=str(tmp_path / "old.kicad_dru"))
    assert r["loosened_rules"] == ["mains_selv"]
    assert dru_diff.compare_custom_rules(str(tmp_path / "nope.kicad_dru"), other_dru_path=str(tmp_path / "old.kicad_dru"))["status"] == "error"
    assert dru_diff.compare_custom_rules(str(tmp_path / "b.kicad_dru"))["status"] == "error"


@pytest.fixture
def isolated_git(tmp_path, monkeypatch):
    """The user's git config (hooks, signing, templates) never reaches the test repository."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)


def _git(cwd, *args):
    subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=cwd, check=True, capture_output=True)


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_file_against_a_git_revision(tmp_path, isolated_git):
    repo = tmp_path / "repo"
    (repo / "hw").mkdir(parents=True)
    _git(repo, "init", "-q")
    dru = repo / "hw" / "b.kicad_dru"
    dru.write_text(OLD, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "x")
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
