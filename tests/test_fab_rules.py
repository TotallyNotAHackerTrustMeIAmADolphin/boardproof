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


def test_proposal_writes_nothing_and_explains_every_rule_left_out(board: Path, tmp_path: Path) -> None:
    before = sorted(p.name for p in board.parent.iterdir())
    proposal = fab_rules.propose_fab_rules(board, "jlcpcb", output_dir=tmp_path / "rev")
    assert sorted(p.name for p in board.parent.iterdir()) == before
    assert not (tmp_path / "rev").exists()
    names = {r["rule"] for r in proposal["rules"]}
    assert "boardproof_fab_edge_clearance" in names
    left = {r["rule"]: r["reason"] for r in proposal["not_written"]}
    # The Default class clearance (0.2 mm) is above JLCPCB's 0.1 mm: a custom rule would loosen it.
    assert left["boardproof_fab_clearance"] == "board_stricter"
    assert names.isdisjoint(left)


def test_unverified_profile_values_never_become_rules() -> None:
    profile, rules = fab_rules._profile_rules("jlcpcb", None, None, None)
    targets, unverified = fab_rules.fab_targets(profile, rules)
    for row in targets:
        assert row["min_mm"] is not None
        assert not any(m in row["note"].upper() for m in ("DERIVED", "NOT STATED", "ASSUMED"))
    assert all(r["reason"] == "unverified" for r in unverified)


def test_confirm_writes_commented_rules_and_check_matches(board: Path, tmp_path: Path) -> None:
    done = _apply(board, tmp_path)
    assert done["status"] == "applied", done
    out = Path(done["output_pcb"])
    text = out.with_suffix(".kicad_dru").read_text(encoding="utf-8")
    assert text.startswith("(version 1)")
    assert "source https://jlcpcb.com/capabilities/pcb-capabilities, fetched 2026-09-04" in text
    assert not board.with_suffix(".kicad_dru").exists()  # the source stays untouched
    check = fab_rules.check_fab_rules(out, "jlcpcb")
    written = {r["rule"] for r in done["readback"]}
    assert {f["rule"]: f["status"] for f in check["rules"] if f["rule"] in written} == dict.fromkeys(written, "matches")


def test_hand_written_rules_stay_byte_for_byte(board: Path, tmp_path: Path) -> None:
    hand = '(version 1)\n# hand\n(rule "hv"\n\t(condition "A.NetClass == \'HV\'")\n\t(constraint clearance (min 0.8mm))\n)\n'
    board.with_suffix(".kicad_dru").write_text(hand, encoding="utf-8")
    done = _apply(board, tmp_path)
    assert done["status"] == "applied", done
    text = Path(done["output_pcb"]).with_suffix(".kicad_dru").read_text(encoding="utf-8")
    assert fab_rules.outside_block(text) == hand
    assert text.index(fab_rules.FAB_END) < text.index('(rule "hv"')  # hand rules come later and win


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


def test_unknown_manufacturer_is_an_error(board: Path) -> None:
    assert fab_rules.propose_fab_rules(board, "nofab")["status"] == "error"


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


def test_a_file_with_exactly_the_profile_rules_matches(board: Path) -> None:
    board.with_suffix(".kicad_dru").write_text(_profile_block(), encoding="utf-8")
    check = fab_rules.check_fab_rules(board, "jlcpcb")
    assert check["matches_profile"] is True, check
    assert check["below_fab_floor"] == []


@pytest.mark.parametrize(
    ("later", "rule"),
    [
        ('(rule "loose"\n\t(constraint hole_size (min 0.05mm))\n)\n', "boardproof_fab_via_hole"),
        ('(rule "loose"\n\t(condition "A.Type == \'Pad\'")\n\t(constraint annular_width (min 0.05mm))\n)\n', "boardproof_fab_pth_annular"),
        ('(rule "loose"\n\t(condition "A.Type == \'Via\'")\n\t(constraint via_diameter (min 0.05mm))\n)\n', "boardproof_fab_via_diameter"),
    ],
)
def test_a_later_looser_rule_is_flagged_and_never_matches(board: Path, later: str, rule: str) -> None:
    board.with_suffix(".kicad_dru").write_text(_profile_block() + later, encoding="utf-8")
    check = fab_rules.check_fab_rules(board, "jlcpcb")
    assert check["matches_profile"] is False
    assert [b["file_rule"] for b in check["below_fab_floor"]] == ["loose"]
    assert {f["rule"]: f["status"] for f in check["rules"]}[rule] != "matches"


def test_a_later_rule_with_another_condition_is_unknown(board: Path) -> None:
    later = '(rule "odd"\n\t(condition "A.NetClass == \'X\'")\n\t(constraint edge_clearance (min 0.1mm))\n)\n'
    board.with_suffix(".kicad_dru").write_text(_profile_block() + later, encoding="utf-8")
    check = fab_rules.check_fab_rules(board, "jlcpcb")
    assert {f["rule"]: f["status"] for f in check["rules"]}["boardproof_fab_edge_clearance"] == "unknown"
    assert check["matches_profile"] is False


VIA = "(condition \"A.Type == 'Via'\")"


@pytest.mark.parametrize(
    "later",
    [
        f'(rule "quiet"\n\t{VIA}\n\t(constraint hole_size (min 0.3mm))\n\t(severity ignore)\n)\n',
        f'(rule "quietmax"\n\t{VIA}\n\t(constraint hole_size (max 6mm))\n\t(severity ignore)\n)\n',
        f'(rule "warn"\n\t{VIA}\n\t(constraint hole_size (min 0.3mm))\n\t(severity warning)\n)\n',
        f'(rule "excl"\n\t{VIA}\n\t(constraint hole_size (min 0.3mm))\n\t(severity exclusion)\n)\n',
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


MAX_ONLY = f'(rule "maxonly"\n\t{VIA}\n\t(constraint hole_size (max 6mm))\n)\n'


def test_a_later_max_only_rule_keeps_the_floor(board: Path) -> None:
    """KiCad keeps the earlier min under a later max-only rule (test_kicad_keeps_or_drops_the_floor)."""
    board.with_suffix(".kicad_dru").write_text(_profile_block() + MAX_ONLY, encoding="utf-8")
    check = fab_rules.check_fab_rules(board, "jlcpcb")
    assert {f["rule"]: f["status"] for f in check["rules"]}["boardproof_fab_via_hole"] == "matches"


def test_hand_rules_before_the_block_do_not_shift_the_managed_rules(board: Path) -> None:
    before = "".join(f'(rule "early{i}"\n\t(constraint track_width (min 0.5mm))\n)\n' for i in range(3))
    text = "(version 1)\n" + before + _profile_block().split("\n", 1)[1]
    board.with_suffix(".kicad_dru").write_text(text, encoding="utf-8")
    assert fab_rules.check_fab_rules(board, "jlcpcb")["matches_profile"] is True
    later = f'(rule "loose"\n\t{VIA}\n\t(constraint hole_size (min 0.05mm))\n)\n'
    board.with_suffix(".kicad_dru").write_text(text + later, encoding="utf-8")
    check = fab_rules.check_fab_rules(board, "jlcpcb")
    assert {f["rule"]: f["status"] for f in check["rules"]}["boardproof_fab_via_hole"] == "differs"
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


@pytest.mark.parametrize(
    ("later", "fires"),
    [
        ("", True),
        (MAX_ONLY, True),
        (f'(rule "quiet"\n\t{VIA}\n\t(constraint hole_size (min 0.4mm))\n\t(severity ignore)\n)\n', False),
    ],
)
def test_kicad_keeps_or_drops_the_floor(tmp_path: Path, later: str, fires: bool) -> None:
    """Measured with kicad-cli pcb drc on the b3 fixture (one via, drill 0.3mm) under a Via
    hole_size floor of 0.4mm: the floor alone gives a drill_out_of_range error. A later max-only
    rule KEEPS it (the error names rule "maxonly" with min 0.4mm: KiCad merges min, opt and max over the matching rules,
    drc_engine.cpp applyConstraint), so its HasMin check still sees the earlier min. A later
    (severity ignore) rule leaves no error. KiCad 10.0, measured 2026-12-08."""
    from boardproof import kicad_cli

    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")
    src = Path(__file__).parent / "fixtures" / "verify_b2_b3"
    for f in src.glob("b3_short.*"):
        (tmp_path / f.name).write_bytes(f.read_bytes())
    floor = f'(rule "floor"\n\t{VIA}\n\t(constraint hole_size (min 0.4mm))\n)\n'
    (tmp_path / "b3_short.kicad_dru").write_text("(version 1)\n" + floor + later, encoding="utf-8")
    report = kicad_cli.run_drc(tmp_path / "b3_short.kicad_pcb", timeout=180)
    errors = [v for v in report.get("violations", []) if v.get("type") == "drill_out_of_range" and v.get("severity") == "error"]
    assert bool(errors) is fires, sorted({(v.get("type"), v.get("severity")) for v in report.get("violations", [])})


@pytest.mark.parametrize("comment", ["# (version 9) is only a comment", "#(version 9)", "  # (version 9)"])
def test_version_inside_a_comment_is_skipped(comment: str) -> None:
    text = comment + "\n(version 1)\n"
    out = fab_rules.with_block(text, fab_rules.FAB_BEGIN + "\n" + fab_rules.FAB_END + "\n")
    assert out.index("(version 1)") < out.index(fab_rules.FAB_BEGIN)
