"""verify_board compares the bytes of the .kicad_dru, not its text with blanks collapsed (issues 550 and 556).

The .kicad_dru texts are written under tmp_path, the one tolerated hand-written KiCad file in tests (P2).
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path

import pytest

from boardproof import drc_compare, kicad_cli
from boardproof.verify_board import pin_baseline_file, rules_digest, snapshot_rules, verify_board
from tests.test_verify_board import _FakeDrc, _report, _write_board_dir

DRU = "golden_attiny1616_board.kicad_dru"
HV = "(rule hv (constraint clearance (min 8mm)))"
MAINS = f"(version 1)\n#mains\n{HV}\n".encode()
NEUTRAL_NOTE = "rules file text changed, no rule changed"


def _pin(tmp_path: Path, data: bytes | None) -> tuple[Path, str]:
    board = _write_board_dir(tmp_path)
    _write(tmp_path, data)
    return board, pin_baseline_file(board, drc=_FakeDrc(_report()))["baseline_path"]


def _write(tmp_path: Path, data: bytes | None) -> None:
    (tmp_path / DRU).unlink(missing_ok=True)
    if data is not None:
        (tmp_path / DRU).write_bytes(data)


def _grade(board: Path, **baseline) -> dict:
    return verify_board(board, parity="required", drc=_FakeDrc(_report()), **baseline)


@pytest.mark.parametrize(
    "now",
    [
        MAINS.replace(b"#mains\n", b"#mains "),
        MAINS.replace(b"#mains\n", b"#mains\r"),
        b"\xef\xbb\xbf" + MAINS,
        MAINS.replace(b"8mm)))", b"8mm))) # trailing"),
        MAINS.replace(b"#mains", b"# ${mains"),
        MAINS.replace(b"8mm", b"9mm"),
        None,
    ],
    ids=["joined", "lone CR", "BOM", "trailing comment", "unclosed variable", "tightened", "removed"],
)
def test_an_edit_not_proven_neutral_changes_the_digest_and_never_passes(tmp_path: Path, now: bytes | None) -> None:
    board, pinned = _pin(tmp_path, MAINS)
    before = json.loads(Path(pinned).read_text(encoding="utf-8"))["dru_sha256"]
    _write(tmp_path, now)

    result = _grade(board, baseline_path=pinned)

    assert result["baseline_snapshot"]["dru_sha256"] != before
    assert result["verdict"] == "INCOMPLETE"
    assert any("rules changed since pinning: dru_sha256" in r for r in result["incomplete_reasons"])


@pytest.mark.parametrize(
    "now",
    [
        MAINS.replace(b"#mains", b"# renamed.kicad_pro (severity ignore) \" ("),
        MAINS.replace(b"#mains\n", b""),
        MAINS.replace(b"\n", b"\r\n"),
        MAINS.replace(b"#mains", "# für".encode()),
        MAINS.replace(b"(rule hv ", b"(rule  hv\t"),
    ],
    ids=["comment text", "comment removed", "CRLF", "umlaut", "blanks"],
)
def test_a_comment_only_edit_gets_the_normal_verdict_and_a_note(tmp_path: Path, now: bytes) -> None:
    board, pinned = _pin(tmp_path, MAINS)
    _write(tmp_path, now)

    result = _grade(board, baseline_path=pinned)

    assert result["verdict"] == "PASS", result["incomplete_reasons"]
    assert any(NEUTRAL_NOTE in note for note in result["notes"])
    assert result["rule_loosening"]["status"] == "none_found"


def test_the_same_bytes_pass_without_the_note(tmp_path: Path) -> None:
    board, pinned = _pin(tmp_path, MAINS)

    result = _grade(board, baseline_path=pinned)

    assert result["verdict"] == "PASS"
    assert not any(NEUTRAL_NOTE in note for note in result["notes"])


def _old_digest(data: dict) -> None:
    text = re.sub(r"\s+", " ", data["dru_text"]).strip()
    data["dru_sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.mark.parametrize("keep_raw", [True, False])
@pytest.mark.parametrize("now", [MAINS, b"(version 1) #mains " + HV.encode()], ids=["same file", "joined as collapsed"])
def test_a_baseline_with_the_collapsed_digest_is_never_a_silent_match(tmp_path: Path, keep_raw: bool, now: bytes) -> None:
    """The second file's bytes are exactly the collapsed text, so its plain sha256 equals the old digest."""
    board, pinned = _pin(tmp_path, MAINS)
    data = json.loads(Path(pinned).read_text(encoding="utf-8"))
    _old_digest(data)
    if not keep_raw:
        for key in ("dru_raw", "text_variables", "raw_digest"):
            del data[key]
    data["rules_digest"] = rules_digest(data)
    Path(pinned).write_text(json.dumps(data), encoding="utf-8")
    _write(tmp_path, now)

    result = _grade(board, baseline_path=pinned)

    assert result["verdict"] == "INCOMPLETE"
    assert any("pin again" in r for r in result["incomplete_reasons"])


def test_an_inline_pin_result_matches_the_same_bytes_only(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)
    _write(tmp_path, MAINS)
    inline = pin_baseline_file(board, drc=_FakeDrc(_report()))
    assert _grade(board, baseline=inline)["verdict"] == "PASS"

    _write(tmp_path, MAINS.replace(b"#mains", b"#other"))
    result = _grade(board, baseline=inline)

    assert result["verdict"] == "INCOMPLETE"
    assert any("baseline_path" in r for r in result["incomplete_reasons"])


def test_a_baseline_whose_raw_text_does_not_match_its_digest_never_passes(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)
    _write(tmp_path, MAINS)
    baseline = snapshot_rules(board, drc=_FakeDrc(_report()))
    baseline["dru_raw"] = baseline["dru_raw"].replace("8mm", "2mm")

    assert _grade(board, baseline=baseline)["verdict"] == "INCOMPLETE"


@pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="kicad-cli not installed")
def test_real_kicad_loses_the_violation_and_the_gate_does_not_pass(tmp_path: Path) -> None:
    board, pinned = _pin(tmp_path, MAINS)

    def clearances() -> int:
        report = kicad_cli.run_drc(board, refill_zones=False, schematic_parity=False)
        return sum(v["type"] == "clearance" for v in report["violations"])

    assert clearances() > 0
    _write(tmp_path, MAINS.replace(b"#mains", b"#other"))
    assert clearances() > 0  # a comment edit changes nothing for KiCad
    for joined in (b"#mains ", b"#mains\r"):
        _write(tmp_path, MAINS.replace(b"#mains\n", joined))
        assert clearances() == 0
        result = verify_board(board, parity="required", baseline_path=pinned)
        assert result["verdict"] != "PASS"
        assert any("rules changed since pinning: dru_sha256" in r for r in result["incomplete_reasons"])


# --- text variables ------------------------------------------------------------

VAR = MAINS.replace(b"8mm", b"${CLR}")


def _project(tmp_path: Path, variables: dict | None, pattern: str | None = None, minimum=None, **limits) -> None:
    path = tmp_path / DRU.replace(".kicad_dru", ".kicad_pro")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["text_variables"] = variables
    if pattern is not None:
        data["net_settings"]["netclass_patterns"] = [{"pattern": pattern, "netclass": "Default"}]
    if minimum is not None:
        data["board"]["design_settings"]["rules"]["min_clearance"] = minimum
    data["net_settings"]["classes"][0].update(limits)
    path.write_text(json.dumps(data), encoding="utf-8")


def _pin_with(tmp_path: Path, data: bytes | None, variables: dict, pattern: str | None = None) -> tuple[Path, str]:
    board = _write_board_dir(tmp_path)
    _write(tmp_path, data)
    _project(tmp_path, variables, pattern)
    return board, pin_baseline_file(board, drc=_FakeDrc(_report()))["baseline_path"]


@pytest.mark.parametrize("now", [{"CLR": "0.01mm", "NOTE": "x"}, {"NOTE": "x"}, None], ids=["changed", "removed", "all removed"])
def test_a_changed_variable_the_rules_file_uses_never_passes(tmp_path: Path, now: dict | None) -> None:
    board, pinned = _pin_with(tmp_path, VAR, {"CLR": "8mm", "NOTE": "x"})
    _project(tmp_path, now)

    result = _grade(board, baseline_path=pinned)

    assert result["verdict"] == "INCOMPLETE"
    assert any("CLR" in r and "text variable" in r for r in result["incomplete_reasons"])


@pytest.mark.parametrize("data", [VAR, MAINS, None], ids=["uses another", "uses none", "no rules file"])
def test_an_unrelated_variable_change_does_not_block(tmp_path: Path, data: bytes | None) -> None:
    board, pinned = _pin_with(tmp_path, data, {"CLR": "8mm", "NOTE": "x"})
    _project(tmp_path, {"CLR": "8mm", "NOTE": "y", "MORE": "z"})

    result = _grade(board, baseline_path=pinned)

    assert result["verdict"] == "PASS", result["incomplete_reasons"]


@pytest.mark.parametrize(
    "value, variables",
    [
        ("${OTHER}", {"CLR": "8mm"}),
        ("${COMMENT1}", {"COMMENT1": "8mm"}),
        ("${REVISION}", {"REVISION": "8mm"}),
        ("${CURRENT_DATE}", {"CURRENT_DATE": "8mm"}),
        ("${CLR}", {"CLR": "${COMMENT1}"}),
        ("@{4mm+4mm}", {"CLR": "8mm"}),
        ("${CLR", {"CLR": "8mm"}),
        ("${R1:VALUE}", {"R1:VALUE": "8mm"}),
        ("${CLR}", {"CLR": 8}),
    ],
)
def test_a_variable_the_project_does_not_provably_set_never_passes(tmp_path: Path, value: str, variables: dict) -> None:
    """KiCad 10.0.9 fills these from the board (title block, board properties), the date or an expression."""
    board, pinned = _pin_with(tmp_path, MAINS.replace(b"8mm", value.encode()), variables)

    result = _grade(board, baseline_path=pinned)

    assert result["verdict"] == "INCOMPLETE"
    assert any("text variable" in r for r in result["incomplete_reasons"])


@pytest.mark.parametrize("now, verdict", [({"AC": "N", "X": "1"}, "INCOMPLETE"), ({"AC": "L", "X": "2"}, "PASS")])
@pytest.mark.parametrize("data", [MAINS, None], ids=["rules file", "no rules file"])
def test_a_project_value_blocks_only_on_the_variable_it_uses(tmp_path: Path, data, now: dict, verdict: str) -> None:
    board, pinned = _pin_with(tmp_path, data, {"AC": "L", "X": "1"}, pattern="${AC}*")
    _project(tmp_path, now)

    assert _grade(board, baseline_path=pinned)["verdict"] == verdict


def test_a_project_value_whose_variable_cannot_be_named_counts_every_change(tmp_path: Path) -> None:
    board, pinned = _pin_with(tmp_path, None, {"X": "1"}, pattern="@{AC}*")
    assert _grade(board, baseline_path=pinned)["verdict"] == "PASS"
    _project(tmp_path, {"X": "2"})

    assert _grade(board, baseline_path=pinned)["verdict"] == "INCOMPLETE"


def test_a_pin_without_variables_is_refused_when_a_project_value_uses_one(tmp_path: Path) -> None:
    board, pinned = _pin_with(tmp_path, None, {"AC": "L"}, pattern="${AC}*")
    data = json.loads(Path(pinned).read_text(encoding="utf-8"))
    for key in ("dru_raw", "text_variables", "raw_digest"):
        del data[key]
    Path(pinned).write_text(json.dumps(data), encoding="utf-8")

    result = _grade(board, baseline_path=pinned)

    assert result["verdict"] == "INCOMPLETE"
    assert any("pin again" in r for r in result["incomplete_reasons"])


@pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="kicad-cli not installed")
def test_real_kicad_follows_the_variable_and_the_gate_does_not_pass(tmp_path: Path) -> None:
    board, pinned = _pin_with(tmp_path, VAR, {"CLR": "8mm"})

    def clearances() -> int:
        report = kicad_cli.run_drc(board, refill_zones=False, schematic_parity=False)
        return sum(v["type"] == "clearance" for v in report["violations"])

    assert clearances() > 0
    _project(tmp_path, {"CLR": "0.01mm"})
    assert clearances() == 0

    result = verify_board(board, parity="required", baseline_path=pinned)

    assert result["verdict"] != "PASS"
    assert any("CLR" in r for r in result["incomplete_reasons"])


@pytest.mark.parametrize("edit", ["altered", "missing"])
def test_stored_variables_that_do_not_match_their_digest_never_pass(tmp_path: Path, edit: str) -> None:
    """dru_sha256 covers the rules text only: raw_digest is what vouches for the variables."""
    board, _ = _pin_with(tmp_path, VAR, {"CLR": "8mm"})
    baseline = snapshot_rules(board, drc=_FakeDrc(_report()))
    _project(tmp_path, {"CLR": "0.01mm"})
    if edit == "altered":
        baseline["text_variables"] = {"CLR": "0.01mm"}
    else:
        del baseline["text_variables"]

    result = _grade(board, baseline=baseline)

    assert result["verdict"] == "INCOMPLETE"
    assert any("no verified raw rules text" in r for r in result["incomplete_reasons"])


@pytest.mark.parametrize("extra", [None, 5, ["x"], {"a": "b"}, True], ids=repr)
@pytest.mark.parametrize("pattern", [None, "${AC}*"], ids=["rules file", "project setting"])
def test_an_unrelated_variable_that_is_not_text_never_passes(tmp_path: Path, extra: object, pattern: str | None) -> None:
    """One value that is not text can make KiCad drop every text variable, so the rules that use one go too."""
    variables = {"CLR": "8mm", "AC": "L"}
    board, pinned = _pin_with(tmp_path, MAINS if pattern else VAR, variables, pattern)
    _project(tmp_path, {"AA": extra, **variables})

    result = _grade(board, baseline_path=pinned)

    assert result["verdict"] == "INCOMPLETE"
    assert any("text variable" in r for r in result["incomplete_reasons"])


def test_a_pin_taken_with_a_variable_that_is_not_text_never_passes(tmp_path: Path) -> None:
    board, pinned = _pin_with(tmp_path, VAR, {"AA": None, "CLR": "8mm"})

    assert _grade(board, baseline_path=pinned)["verdict"] == "INCOMPLETE"


NOT_JSON = [
    "NaN",
    "Infinity",
    "-Infinity",
    "1e999",
    "1" * 400,
    '"\\ud800"',
    '{"\\udc00": 1}',
    '"\\ud800", "x": 1',  # Python keeps the last duplicate and never shows the first
    '{"a": ["\\ud800"], "a": 1}',
    '1, "x": 1',
    '"a\\u0000b"',
    '{"a\\u0000b": 1}',
    '["\\ud800"]',
    '[{"b": "a\\u0000b"}]',
]


def _break_project(tmp_path: Path, value: str) -> None:
    """Add a key KiCad does not provably read as Python's json does (for some it loads no project settings at all)."""
    path = tmp_path / DRU.replace(".kicad_dru", ".kicad_pro")
    text = path.read_text(encoding="utf-8").rstrip()
    path.write_text(f'{text[:-1]}, "x": {value}}}', encoding="utf-8")


@pytest.mark.parametrize("value", NOT_JSON)
@pytest.mark.parametrize("data", [VAR, MAINS, None], ids=["variable", "no variable", "no rules file"])
def test_a_project_file_kicad_cannot_read_never_passes(tmp_path: Path, data: bytes | None, value: str) -> None:
    board, pinned = _pin_with(tmp_path, data, {"CLR": "8mm"})
    _break_project(tmp_path, value)

    result = _grade(board, baseline_path=pinned)

    assert result["verdict"] == "INCOMPLETE"
    assert any(".kicad_pro" in r for r in result["incomplete_reasons"])


@pytest.mark.parametrize("value", ["NaN", "1e999", "1" * 400], ids=["NaN", "float", "integer"])
def test_a_project_file_kicad_cannot_read_is_not_pinned_and_gives_no_digest(tmp_path: Path, value: str) -> None:
    board = _write_board_dir(tmp_path)
    assert drc_compare.rules_digest(board, {}) is not None
    _break_project(tmp_path, value)

    with pytest.raises(ValueError, match="kicad_pro"):
        pin_baseline_file(board, drc=_FakeDrc(_report()))
    assert drc_compare.rules_digest(board, {}) is None


@pytest.mark.parametrize("text", ["[]", "5", '{"board": 5}', "{"])
def test_a_project_file_of_another_shape_is_incomplete_not_an_exception(tmp_path: Path, text: str) -> None:
    board, pinned = _pin(tmp_path, MAINS)
    (tmp_path / DRU.replace(".kicad_dru", ".kicad_pro")).write_text(text, encoding="utf-8")

    result = _grade(board, baseline_path=pinned)

    assert result["verdict"] == "INCOMPLETE"
    assert any("project or rules file could not be read" in r for r in result["incomplete_reasons"])


def test_a_project_file_that_is_no_object_is_not_pinned(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)
    (tmp_path / DRU.replace(".kicad_dru", ".kicad_pro")).write_text("[]", encoding="utf-8")

    with pytest.raises(ValueError, match="not an object"):
        pin_baseline_file(board, drc=_FakeDrc(_report()))


@pytest.mark.parametrize("name", ["CLR\x00x", "CLR\x01", "CLR\u200b"], ids=repr)
def test_a_variable_name_with_an_unprintable_character_never_passes(tmp_path: Path, name: str) -> None:
    """KiCad reads ``CLR``, a NUL and more as another value of ``CLR``."""
    board, pinned = _pin_with(tmp_path, VAR, {"CLR": "8mm"})
    _project(tmp_path, {"CLR": "8mm", name: "0.01mm"})

    assert _grade(board, baseline_path=pinned)["verdict"] == "INCOMPLETE"


def test_a_variable_that_is_not_text_blocks_only_for_its_type_when_nothing_uses_a_variable(tmp_path: Path) -> None:
    board, pinned = _pin_with(tmp_path, MAINS, {"CLR": "8mm"})
    _project(tmp_path, {"AA": None, "CLR": "8mm"})

    result = _grade(board, baseline_path=pinned)

    assert result["verdict"] == "INCOMPLETE"  # PASS until issue 576
    [reason] = result["incomplete_reasons"]
    assert "text_variables.AA is null, not a text" in reason


@pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="kicad-cli not installed")
@pytest.mark.parametrize("edit", ["null variable", "NaN", "hidden surrogate", "NUL name"])
def test_real_kicad_drops_the_variables_and_the_gate_does_not_pass(tmp_path: Path, edit: str) -> None:
    board, pinned = _pin_with(tmp_path, VAR, {"CLR": "8mm"})
    if edit == "NaN":
        _break_project(tmp_path, "NaN")
    elif edit == "hidden surrogate":
        _break_project(tmp_path, '"\\ud800", "x": 1')
    elif edit == "NUL name":
        _project(tmp_path, {"CLR": "8mm", "CLR\x00x": "0.01mm"})
    else:
        _project(tmp_path, {"AA": None, "CLR": "8mm"})
    report = kicad_cli.run_drc(board, refill_zones=False, schematic_parity=False)
    assert not [v for v in report["violations"] if v["type"] == "clearance"]

    assert _grade(board, baseline_path=pinned)["verdict"] == "INCOMPLETE"


@pytest.mark.parametrize("limit", ["minimum", "clearance"])
def test_true_in_place_of_a_pinned_one_never_passes(tmp_path: Path, limit: str) -> None:
    """Python holds ``True == 1``; KiCad takes ``true`` for no number and drops the limit."""
    board = _write_board_dir(tmp_path)
    _project(tmp_path, {}, **{limit: 1})
    pinned = pin_baseline_file(board, drc=_FakeDrc(_report()))["baseline_path"]
    _project(tmp_path, {}, **{limit: 1.0})  # KiCad reads the same number
    assert _grade(board, baseline_path=pinned)["verdict"] == "PASS"
    _project(tmp_path, {}, **{limit: True})

    result = _grade(board, baseline_path=pinned)

    assert result["verdict"] == "INCOMPLETE"
    assert any("rules changed since pinning" in r for r in result["incomplete_reasons"])
    assert result["rule_loosening"]["status"] == "unproven"


@pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="kicad-cli not installed")
def test_real_kicad_drops_a_clearance_of_true(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)

    def clearances(value: object) -> int:
        _project(tmp_path, {}, clearance=value)
        report = kicad_cli.run_drc(board, refill_zones=False, schematic_parity=False)
        return sum(v["type"] == "clearance" for v in report["violations"])

    assert clearances(1) == clearances(1.0) > 0
    assert clearances(True) == 0


def test_a_priority_beyond_kicads_integers_spelled_as_a_float_never_passes(tmp_path: Path) -> None:
    """KiCad 10.0.9 orders two classes of one net differently for 4294967301 and 4294967301.0."""
    board = _write_board_dir(tmp_path)
    _project(tmp_path, {}, priority=4294967301)
    pinned = pin_baseline_file(board, drc=_FakeDrc(_report()))["baseline_path"]
    [reason] = _grade(board, baseline_path=pinned)["incomplete_reasons"]
    assert "a priority of 4294967301, outside 32 bits" in reason  # its only reason: KiCad wraps it to 5 (issue 615)
    _project(tmp_path, {}, priority=4294967301.0)

    result = _grade(board, baseline_path=pinned)

    assert result["verdict"] == "INCOMPLETE"
    assert "rules changed since pinning: net_settings" in result["incomplete_reasons"]
    assert result["rule_loosening"]["status"] == "unproven"


def test_a_deeply_nested_net_setting_is_incomplete_not_an_exception(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)
    _project(tmp_path, {}, extra=json.loads('{"a":' * 600 + "1" + "}" * 600))
    pinned = pin_baseline_file(board, drc=_FakeDrc(_report()))["baseline_path"]

    assert _grade(board, baseline_path=pinned)["verdict"] == "INCOMPLETE"


def test_an_unreadable_variable_that_became_a_boolean_never_passes_with_a_project_setting(tmp_path: Path) -> None:
    board, pinned = _pin_with(tmp_path, None, {"AC": "L", "AA": 1}, pattern="${AC}*")

    def reasons_beside_the_type() -> list[str]:  # the wrong type alone is INCOMPLETE since issue 576
        result = _grade(board, baseline_path=pinned)
        assert result["verdict"] == "INCOMPLETE"
        return [r for r in result["incomplete_reasons"] if "text_variables.AA is " not in r]

    assert reasons_beside_the_type() == []
    _project(tmp_path, {"AC": "L", "AA": True})

    assert reasons_beside_the_type()
