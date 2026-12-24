"""propose_fab_rules / confirm_fab_rules / check_fab_rules (GitHub issue 73).

Rules files under tmp_path are written through the tool or, for a hand-written case, as the one
tolerated test-local .kicad_dru (CLAUDE.md P2)."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import fab_rules
from tests import _pair_fixture as fx

PROBE_FIRED = {**fx.EMPTY_REPORT, "violations": [{"description": "boardproof_probe_track"}]}


def loaded_drc(path, **_kwargs):
    return PROBE_FIRED


@pytest.fixture
def board(tmp_path: Path) -> Path:
    return fx.build_pair_board(tmp_path, tracks=True, classes=False)


def _apply(board: Path, tmp_path: Path, drc=loaded_drc) -> dict:
    proposal = fab_rules.propose_fab_rules(board, "jlcpcb", output_dir=tmp_path / "rev")
    assert proposal["status"] == "proposed", proposal
    return fab_rules.confirm_fab_rules(board, proposal["revision_token"], drc=drc)


def test_unverified_profile_values_never_become_rules() -> None:
    profile, rules = fab_rules._profile_rules("jlcpcb", None, None, None)
    targets, unverified = fab_rules.fab_targets(profile, rules)
    for row in targets:
        assert row["min_mm"] is not None
        assert not any(m in row["note"].upper() for m in ("DERIVED", "NOT STATED", "ASSUMED"))
    assert all(r["reason"] == "unverified" for r in unverified)


def test_corrupted_write_is_not_verified_and_leaves_nothing(board: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(fab_rules, "_managed_rows", lambda _text: [])
    done = _apply(board, tmp_path)
    assert done.get("code") == "write_not_verified", done
    assert not (tmp_path / "rev").exists()


def test_changed_hand_text_is_not_verified(board: Path, tmp_path: Path, monkeypatch) -> None:
    real = fab_rules.outside_block
    monkeypatch.setattr(fab_rules, "outside_block", lambda t: real(t) + ("x" if fab_rules.FAB_BEGIN in t else ""))
    assert _apply(board, tmp_path).get("code") == "write_not_verified"


def test_kicad_not_loading_the_file_is_not_verified(board: Path, tmp_path: Path) -> None:
    done = _apply(board, tmp_path, drc=fx.fake_drc)  # probe rules never fire on a board with tracks
    assert done.get("code") == "write_not_verified", done


def test_check_flags_missing_rules_and_rules_below_the_fab_floor(board: Path) -> None:
    board.with_suffix(".kicad_dru").write_text(
        '(version 1)\n(rule "thin"\n\t(constraint track_width (min 0.05mm))\n)\n', encoding="utf-8"
    )
    check = fab_rules.check_fab_rules(board, "jlcpcb")
    assert check["matches_profile"] is False
    assert {"file_rule": "thin", "constraint": "track_width"}.items() <= check["below_fab_floor"][0].items()
    statuses = {f["rule"]: f["status"] for f in check["rules"]}
    assert statuses["boardproof_fab_track_width"] == "differs"
    assert statuses["boardproof_fab_edge_clearance"] == "missing"


def test_check_without_a_rules_file_is_incomplete(board: Path) -> None:
    assert fab_rules.check_fab_rules(board, "jlcpcb")["status"] == "incomplete"


def _profile_block() -> str:
    profile, rules = fab_rules._profile_rules("jlcpcb", None, None, None)
    targets, _ = fab_rules.fab_targets(profile, rules)
    return fab_rules.with_block(None, fab_rules.render_block(targets, "all"))


def test_crlf_hand_file_keeps_its_bytes_outside_the_block(board: Path, tmp_path: Path) -> None:
    hand = b"(version 1)\r\n# hand\r\n(rule \"hv\"\r\n\t(constraint clearance (min 0.8mm))\r\n)\r\n"
    board.with_suffix(".kicad_dru").write_bytes(hand)
    done = _apply(board, tmp_path)
    assert done["status"] == "applied", done
    raw = Path(done["output_pcb"]).with_suffix(".kicad_dru").read_bytes().decode("utf-8")
    assert fab_rules.outside_block(raw).encode("utf-8") == hand
    assert "\r\n" + fab_rules.FAB_END + "\r\n" in raw


@pytest.mark.parametrize(
    ("later", "rule"),
    [
        ('(rule "loose"\n\t(constraint hole_size (min 0.05mm))\n)\n', "boardproof_fab_via_hole"),
    ],
)
def test_a_later_looser_rule_is_flagged_and_never_matches(board: Path, later: str, rule: str) -> None:
    board.with_suffix(".kicad_dru").write_text(_profile_block() + later, encoding="utf-8")
    check = fab_rules.check_fab_rules(board, "jlcpcb")
    assert check["matches_profile"] is False
    assert [b["file_rule"] for b in check["below_fab_floor"]] == ["loose"]
    assert {f["rule"]: f["status"] for f in check["rules"]}[rule] != "matches"


VIA = "(condition \"A.Type == 'Via'\")"


@pytest.mark.parametrize(
    "later",
    [
        f'(rule "quietmax"\n\t{VIA}\n\t(constraint hole_size (max 6mm))\n\t(severity ignore)\n)\n',
    ],
)
def test_a_later_rule_not_proven_to_enforce_the_floor_is_unknown(board: Path, later: str) -> None:
    """A later rule's severity replaces error, so the floor is no longer an error
    (test_kicad_keeps_or_drops_the_floor measures (severity ignore) with kicad-cli)."""
    board.with_suffix(".kicad_dru").write_text(_profile_block() + later, encoding="utf-8")
    check = fab_rules.check_fab_rules(board, "jlcpcb")
    found = {f["rule"]: f for f in check["rules"]}["boardproof_fab_via_hole"]
    assert found["status"] == "unknown", found
    assert check["matches_profile"] is False


def test_a_hand_rule_named_like_a_managed_rule_never_matches(board: Path) -> None:
    later = f'(rule "boardproof_fab_via_hole"\n\t{VIA}\n\t(constraint hole_size (min 0.05mm))\n)\n'
    board.with_suffix(".kicad_dru").write_text(_profile_block() + later, encoding="utf-8")
    check = fab_rules.check_fab_rules(board, "jlcpcb")
    assert {f["rule"]: f["status"] for f in check["rules"]}["boardproof_fab_via_hole"] == "differs"
    assert check["matches_profile"] is False
    other = '(rule "boardproof_fab_via_hole"\n\t(condition "A.NetClass == \'X\'")\n\t(constraint hole_size (min 0.05mm))\n)\n'
    board.with_suffix(".kicad_dru").write_text(_profile_block() + other, encoding="utf-8")
    check = fab_rules.check_fab_rules(board, "jlcpcb")
    assert {f["rule"]: f["status"] for f in check["rules"]}["boardproof_fab_via_hole"] == "unknown"


@pytest.mark.parametrize("comment", ["  # (version 9)"])
def test_version_inside_a_comment_is_skipped(comment: str) -> None:
    text = comment + "\n(version 1)\n"
    out = fab_rules.with_block(text, fab_rules.FAB_BEGIN + "\n" + fab_rules.FAB_END + "\n")
    assert out.index("(version 1)") < out.index(fab_rules.FAB_BEGIN)
