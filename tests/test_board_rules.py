"""Tests for the board-rules setter (src/boardproof/board_rules.py).

Contract: build ticket 18. Both places
KiCad reads rules live in the ``.kicad_pro`` JSON (``board.design_settings.rules``
for the constraints, ``net_settings`` for net classes and their assignments); the
``.kicad_pcb`` setup block holds neither. Fixtures are built through ``kicad_tools``
from the golden board; the real-DRC tests run ``kicad-cli`` and look at the actual
clearance figure in its report.
"""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

import pytest

from boardproof import write_layer
from boardproof import board_rules
from boardproof.kicad_cli import run_drc
from tests._fixture_copy import copy_fixture

pytestmark = pytest.mark.usefixtures("empty_kicad_config")  # issue 623

FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN_DIR = FIXTURES / "golden_attiny1616_board"
GOLDEN_NAME = "golden_attiny1616_board.kicad_pcb"

# Two parallel 0.25 mm tracks in free space of the golden board (outline 123.5..173.5 x 85..125),
# on nets 2 (Net-(D1-K)) and 3 (Net-(J2-Pin_2)): centre distance 0.50 -> copper gap 0.25 mm.
_TRACKS = [((130.0, 88.0), (140.0, 88.0), 2), ((130.0, 88.5), (140.0, 88.5), 3)]

_EMPTY = {"violations": [], "unconnected_items": [], "schematic_parity": [], "ignored_checks": []}


def _read_pro(pcb: Path) -> dict:
    return json.loads(pcb.with_suffix(".kicad_pro").read_text(encoding="utf-8"))


def _write_pro(pcb: Path, data: dict) -> None:
    from boardproof import write_layer

    write_layer.save_project(data, pcb.with_suffix(".kicad_pro"))


def _build(dest: Path, *, tracks: bool = True, constraints: dict | None = None) -> Path:
    from kicad_tools.schema import PCB
    from kicad_tools.sexp import SExp

    copy_fixture(GOLDEN_DIR, dest)
    pcb_path = dest / GOLDEN_NAME
    if tracks:
        board = PCB.load(pcb_path)
        for i, (start, end, net) in enumerate(_TRACKS):
            seg = SExp.list("segment")
            seg.append(SExp.list("start", *start))
            seg.append(SExp.list("end", *end))
            seg.append(SExp.list("width", 0.25))
            seg.append(SExp.list("layer", "F.Cu"))
            seg.append(SExp.list("net", net))
            seg.append(SExp.list("uuid", f"44444444-0000-4000-8000-00000000000{i}"))
            board._sexp.append(seg)
        write_layer.save_pcb(board, pcb_path)
    data = _read_pro(pcb_path)
    data["x_custom_unrelated"] = {"keep": [1, 2, {"deep": True}], "note": "must survive"}
    if constraints:
        data["board"]["design_settings"]["rules"].update(constraints)
    _write_pro(pcb_path, data)
    return pcb_path


@pytest.fixture
def board(tmp_path: Path) -> Path:
    return _build(tmp_path / "proj")


def _fake_drc(calls: list | None = None):
    def run(path, **_kwargs):
        if calls is not None:
            calls.append(Path(path))
        return _EMPTY

    return run


def _apply(board: Path, tmp_path: Path, name: str = "rules_rev", drc=None, **spec) -> dict:
    proposal = board_rules.propose_board_rules(board, output_dir=tmp_path / name, **spec)
    assert proposal["status"] == "proposed", proposal
    return board_rules.confirm_board_rules(
        board, proposal["revision_token"], parity="required", drc=drc or _fake_drc()
    )


def _clearance_violations(report: dict) -> list[dict]:
    return [v for v in report["violations"] if v["type"] == "clearance"]


# --- the two places KiCad reads rules --------------------------------------------


def test_no_op_roundtrip_of_a_real_project_is_semantically_identical(tmp_path: Path) -> None:
    """The writer itself must not change anything it was not asked to change."""
    for name, src in {
        "golden": GOLDEN_DIR / "golden_attiny1616_board.kicad_pro",
        "rung1": Path(__file__).parent.parent / "evals" / "rung1" / "project" / "rung1_usbc_attiny1616.kicad_pro",
    }.items():
        out = tmp_path / f"{name}.kicad_pro"
        shutil.copyfile(src, out)
        board_rules._write_project(out, board_rules._read_project(out))
        assert json.loads(out.read_text(encoding="utf-8")) == json.loads(src.read_text(encoding="utf-8"))


# --- checkpoint: dry run, token, source untouched ---------------------------------


def test_nothing_to_do_when_values_already_match(board: Path, tmp_path: Path) -> None:
    current = _read_pro(board)["board"]["design_settings"]["rules"]["min_track_width"]
    proposal = board_rules.propose_board_rules(board, min_track_width=current, output_dir=tmp_path / "rev")
    assert proposal["status"] == "nothing_to_do"
    assert proposal["revision_token"] is None


def test_missing_project_file_is_an_error(board: Path, tmp_path: Path) -> None:
    board.with_suffix(".kicad_pro").unlink()
    proposal = board_rules.propose_board_rules(board, min_clearance=0.3, output_dir=tmp_path / "rev")
    assert proposal["status"] == "error"


# --- failure paths ----------------------------------------------------------------


def _stray(tmp_path: Path) -> list[str]:
    return sorted(p.name for p in tmp_path.iterdir() if p.name != "proj")


def test_readback_mismatch_is_a_critical_failure_and_leaves_nothing(board: Path, tmp_path: Path, monkeypatch) -> None:
    out = tmp_path / "rev"
    proposal = board_rules.propose_board_rules(board, min_clearance=0.3, output_dir=out)
    real_write = board_rules._write_project

    def corrupting(path, data):
        data = copy.deepcopy(data)
        data["board"]["design_settings"]["rules"]["min_clearance"] = 0.0  # a writer that loses the value
        real_write(path, data)

    monkeypatch.setattr(board_rules, "_write_project", corrupting)
    failed = board_rules.confirm_board_rules(
        board, proposal["revision_token"], parity="required", drc=_fake_drc()
    )
    assert failed["status"] == "error"
    assert "CRITICAL" in failed["reason"]
    assert not out.exists()
    assert _stray(tmp_path) == []


def test_kicad_cli_missing_after_write_reports_incomplete_with_the_revision(board: Path, tmp_path: Path) -> None:
    from boardproof.kicad_cli import KicadCliError

    def missing(path, **_k):
        raise KicadCliError("kicad-cli not found")

    result = _apply(board, tmp_path, min_clearance=0.3, drc=missing)
    assert result["status"] == "incomplete"
    assert Path(result["output_pcb"]).is_file()
    assert "readback" in result


# --- real kicad-cli ---------------------------------------------------------------


def _drc(pcb: Path) -> dict:
    return run_drc(pcb, refill_zones=False, schematic_parity=False)


def _between_tracks(report: dict) -> list[dict]:
    """Clearance violations between exactly the two test segments, by uuid (the report
    text is localised, so descriptions are never matched by words)."""
    mine = {f"44444444-0000-4000-8000-00000000000{i}" for i in range(2)}
    return [
        v
        for v in _clearance_violations(report)
        if {item.get("uuid") for item in v.get("items", [])} == mine
    ]


# --- review round: custom rules, defaults, validation, coherence, priority ----------

RUNG1_PCB = Path(__file__).parent.parent / "evals" / "rung1" / "project" / "rung1_usbc_attiny1616.kicad_pcb"


def _add_dru(pcb: Path, text: str) -> Path:
    dru = pcb.with_suffix(".kicad_dru")
    dru.write_text(text, encoding="utf-8")  # scratch fixture in a tmp dir, never a real project file
    return dru


_DRU = """(version 1)
(rule "big_clearance"
  (constraint clearance (min 0.5))
  (condition "A.NetClass == 'Power'"))
(rule "fat_tracks"
  (constraint track_width (min 0.4)))
(rule "silk"
  (constraint silk_clearance (min 0.2)))
"""


@pytest.mark.parametrize(
    "bad", [True]
)
def test_non_finite_or_absurd_numbers_never_reach_the_file(board: Path, tmp_path: Path, bad) -> None:
    for spec in (
        {"min_clearance": bad},
        {"netclasses": [{"name": "X", "clearance": bad}]},
        {"netclasses": [{"name": "X", "via_drill": bad}]},
    ):
        proposal = board_rules.propose_board_rules(board, output_dir=tmp_path / "rev", **spec)
        assert proposal["status"] == "error", (bad, spec, proposal)
        assert proposal.get("revision_token") is None
    assert not (tmp_path / "rev").exists()


def test_unintended_change_anywhere_in_net_settings_fails_the_readback(
    board: Path, tmp_path: Path, monkeypatch
) -> None:
    out = tmp_path / "rev"
    proposal = board_rules.propose_board_rules(
        board, netclasses=[{"name": "Power", "clearance": 0.3, "nets": ["VCC"]}], output_dir=out
    )
    real_write = board_rules._write_project

    def corrupting(path, data):
        data = copy.deepcopy(data)
        default = next(c for c in data["net_settings"]["classes"] if c["name"] == "Default")
        default["clearance"] = 0.01  # inside /net_settings, unrelated to the request
        real_write(path, data)

    monkeypatch.setattr(board_rules, "_write_project", corrupting)
    failed = board_rules.confirm_board_rules(
        board, proposal["revision_token"], parity="required", drc=_fake_drc()
    )
    assert failed["status"] == "error"
    assert "CRITICAL" in failed["reason"]
    assert not out.exists()


def test_unrelated_top_level_change_also_fails(board: Path, tmp_path: Path, monkeypatch) -> None:
    out = tmp_path / "rev"
    proposal = board_rules.propose_board_rules(board, min_clearance=0.3, output_dir=out)
    real_write = board_rules._write_project

    def corrupting(path, data):
        data = copy.deepcopy(data)
        data["x_custom_unrelated"]["note"] = "tampered"
        real_write(path, data)

    monkeypatch.setattr(board_rules, "_write_project", corrupting)
    failed = board_rules.confirm_board_rules(
        board, proposal["revision_token"], parity="required", drc=_fake_drc()
    )
    assert failed["status"] == "error"
    assert not out.exists()


_FINE = [{"name": "Fine", "track_width": 0.1, "clearance": 0.05}]


def test_class_values_below_the_global_minimums_are_refused(tmp_path: Path) -> None:
    proposal = board_rules.propose_board_rules(
        RUNG1_PCB, min_track_width=0.3, netclasses=_FINE, output_dir=tmp_path / "o"
    )
    assert proposal["status"] == "refused"
    assert proposal["revision_token"] is None
    assert {
        "class": "Fine", "key": "track_width", "value": 0.1, "limit_key": "min_track_width", "limit": 0.3,
    } in proposal["incoherent"]
    allowed = board_rules.propose_board_rules(
        RUNG1_PCB, min_track_width=0.3, netclasses=_FINE, allow_incoherent=True, output_dir=tmp_path / "o"
    )
    assert allowed["status"] == "proposed"
    assert allowed["incoherent"]  # still listed


def test_via_and_hole_incoherence_is_refused_and_clearance_is_flagged_moot(tmp_path: Path) -> None:
    proposal = board_rules.propose_board_rules(
        RUNG1_PCB,
        via_diameter=0.6,
        min_clearance=0.15,
        netclasses=[{"name": "V", "via_diameter": 0.55, "via_drill": 0.2, "clearance": 0.1}],
        output_dir=tmp_path / "o",
    )
    assert proposal["status"] == "refused"
    keys = {(i["class"], i["key"]) for i in proposal["incoherent"]}
    assert ("V", "via_diameter") in keys
    assert ("V", "via_drill") in keys  # below the 0.3 default board hole minimum
    assert ("V", "clearance") not in keys  # moot, not refused
    moot = proposal["moot"][0]
    assert (moot["class"], moot["key"], moot["value"], moot["limit"]) == ("V", "clearance", 0.1, 0.15)


def test_save_project_byte_shape_against_a_kicad_written_file(tmp_path: Path) -> None:
    source = GOLDEN_DIR / "golden_attiny1616_board.kicad_pro"
    expected = source.read_bytes().decode("utf-8").replace("\r\n", "\n")
    out = tmp_path / "rt.kicad_pro"
    board_rules._write_project(out, board_rules._read_project(source))
    text = out.read_bytes().decode("utf-8").replace("\r\n", "\n")
    assert expected.endswith("\n") and not text.endswith("\n")  # the documented difference
    assert text == expected.rstrip("\n")  # everything else identical
    board_rules._write_project(out, {"label": "Qté"})
    assert "\\u00e9" in out.read_text(encoding="utf-8")  # non-ASCII is escaped by the writer


def test_token_goes_stale_when_custom_rules_or_a_lib_table_changes(board: Path, tmp_path: Path) -> None:
    _add_dru(board, _DRU)
    proposal = board_rules.propose_board_rules(board, min_clearance=0.3, output_dir=tmp_path / "rev")
    _add_dru(board, _DRU + '(rule "later" (constraint clearance (min 0.9)))\n')
    result = board_rules.confirm_board_rules(
        board, proposal["revision_token"], parity="required", drc=_fake_drc()
    )
    assert result["status"] == "error"
    assert not (tmp_path / "rev").exists()

    lib = board.parent / "fp-lib-table"
    lib.write_text("(fp_lib_table\n)\n", encoding="utf-8")  # scratch fixture in a tmp dir
    again = board_rules.propose_board_rules(board, min_clearance=0.3, output_dir=tmp_path / "rev")
    lib.write_text("(fp_lib_table\n  (lib (name x))\n)\n", encoding="utf-8")
    stale = board_rules.confirm_board_rules(
        board, again["revision_token"], parity="required", drc=_fake_drc()
    )
    assert stale["status"] == "error"


# --- delta review ------------------------------------------------------------------


def _tie_board(board: Path, names: tuple[str, str], classes_order: str, patterns: str, legacy=None) -> dict:
    """Write two equal-priority classes (first name 0.35 mm / second 0.15 mm) matching one net."""
    data = _read_pro(board)
    base = next(c for c in data["net_settings"]["classes"] if c["name"] == "Default")
    wide = {**base, "name": names[0], "priority": 1, "clearance": 0.35}
    narrow = {**base, "name": names[1], "priority": 1, "clearance": 0.15}
    by_letter = {"W": wide, "N": narrow}
    data["net_settings"]["classes"] = [base] + [by_letter[c] for c in classes_order]
    data["net_settings"]["netclass_patterns"] = [
        {"netclass": by_letter[c]["name"], "pattern": "Net-(D1-K)"} for c in patterns
    ]
    data["net_settings"]["netclass_assignments"] = legacy
    _write_pro(board, data)
    return data


@pytest.mark.parametrize(
    "names, classes_order, patterns, legacy_letter",
    [
        (("A_Wide", "Z_Narrow"), "WN", "N", "W"),
    ],
)
def test_equal_priority_tie_goes_to_the_smaller_class_name_like_kicad(
    board: Path, names, classes_order, patterns, legacy_letter
) -> None:
    legacy = None
    if legacy_letter:
        legacy = {"Net-(D1-K)": names[0] if legacy_letter == "W" else names[1]}
    data = _tie_board(board, names, classes_order, patterns, legacy)
    real_winner = names[0] if _between_tracks(_drc(board)) else names[1]  # a violation means 0.35 applied
    assert board_rules._effective_class(data, "Net-(D1-K)") == real_winner
    assert real_winner == min(names)


def test_tokenizer_cases_from_the_review(tmp_path: Path) -> None:
    cases = {
        "plain_multiline": (
            '(version 1)\n(rule "a"\n  (constraint\n    clearance\n    (min 0.5)))\n',
            [("a", "clearance")],
        ),
        "comment_with_open_paren": (
            '(version 1)\n# note (see issue\n(rule "a" (constraint clearance (min 0.5)))\n',
            [("a", "clearance")],
        ),
        "commented_out_rule": ('(version 1)\n# (rule "old" (constraint clearance (min 0.5)))\n', []),
        "quoted_name_with_space": (
            '(version 1)\n(rule "wide gap" (constraint clearance (min 0.5)))\n',
            [("wide gap", "clearance")],
        ),
        "paren_inside_condition": (
            '(version 1)\n(rule "a" (condition "A.Name == \'x)\'") (constraint clearance (min 0.5)))\n'
            '(rule "b" (constraint track_width (min 0.3)))\n',
            [("a", "clearance"), ("b", "track_width")],
        ),
        "paren_inside_name": (
            '(version 1)\n(rule "a(b" (constraint track_width (min 0.5)))\n'
            '(rule "c" (constraint clearance (min 0.5)))\n',
            [("a(b", "track_width"), ("c", "clearance")],
        ),
        "escaped_quote": (
            '(version 1)\n(rule "q\\"x" (constraint clearance (min 0.5)))\n',
            [('q"x', "clearance")],
        ),
        "uppercase": ('(version 1)\n(RULE "a" (constraint CLEARANCE (min 0.5)))\n', [("a", "clearance")]),
        "unmapped_types": (
            '(version 1)\n(rule "a" (constraint hole_clearance (min 0.5)))\n'
            '(rule "b" (constraint edge_clearance (min 0.5)))\n',
            [],
        ),
        "two_constraints": (
            '(version 1)\n(rule "a" (constraint clearance (min 0.5)) (constraint track_width (min 0.3)))\n',
            [("a", "clearance"), ("a", "track_width")],
        ),
        "no_space_after_rule": ('(version 1)\n(rule"a"(constraint clearance (min 0.5)))\n', [("a", "clearance")]),
        "crlf": ('(version 1)\r\n(rule "a"\r\n(constraint clearance (min 0.5)))\r\n', [("a", "clearance")]),
        "unterminated": ('(version 1)\n(rule "a" (constraint clearance (min 0.5)', [("a", "clearance")]),
    }
    for name, (text, expected) in cases.items():
        directory = tmp_path / name
        directory.mkdir()
        pcb = directory / "b.kicad_pcb"
        pcb.write_text("", encoding="utf-8")
        (directory / "b.kicad_dru").write_bytes(text.encode("utf-8"))
        file_name, rules = board_rules._custom_rules(pcb)
        assert file_name == "b.kicad_dru"
        assert [(r["rule"], r["constraint"]) for r in rules] == expected, name


def test_cli_version_is_recorded_and_unverified_defaults_are_flagged(
    board: Path, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(board_rules, "_cli_version", lambda: "10.0.5")
    ok = board_rules.propose_board_rules(board, min_clearance=0.3, output_dir=tmp_path / "rev")
    assert ok["kicad_cli_version"] == "10.0.5"
    assert ok["defaults_unverified"] is False
    monkeypatch.setattr(board_rules, "_cli_version", lambda: "9.0.7")
    other = board_rules.propose_board_rules(board, min_clearance=0.3, output_dir=tmp_path / "rev")
    assert other["kicad_cli_version"] == "9.0.7"
    assert other["defaults_unverified"] is True
    assert any("9.0.7" in w for w in other["warnings"])
    monkeypatch.setattr(board_rules, "_cli_version", lambda: None)
    none = board_rules.propose_board_rules(board, min_clearance=0.3, output_dir=tmp_path / "rev")
    assert none["kicad_cli_version"] is None and none["defaults_unverified"] is True


def test_preexisting_incoherence_is_reported_but_not_refused(tmp_path: Path) -> None:
    board = _build(tmp_path / "proj", constraints={"min_track_width": 0.3})  # Default 0.25: already incoherent
    proposal = board_rules.propose_board_rules(board, min_clearance=0.3, output_dir=tmp_path / "rev")
    assert proposal["status"] == "proposed"
    assert proposal["incoherent"] == []
    assert any(i["class"] == "Default" and i["key"] == "track_width" for i in proposal["incoherent_existing"])
