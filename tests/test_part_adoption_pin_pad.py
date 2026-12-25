"""Adoption compares the symbol's pin numbers with the footprint's pad numbers (issue 156).

The comparison reads the raw ``(pin ...)`` and ``(pad ...)`` nodes. Real parts come from the KiCad
stock libraries next to ``kicad-cli`` (skipped when they are not installed, a failure under
``KICAD_DEMOS_REQUIRED``); the cases the stock libraries do not hold are built through the write
layer. Mutation checks of every guard are listed in the issue's Answer.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp

from boardproof import part_adoption as pa
from boardproof import write_layer
from tests import test_part_adoption as base
from tests.test_part_adoption import _part_assets, _propose, needs_cli

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture
def project(tmp_path: Path) -> Path:
    return _board(tmp_path)


def _board(tmp_path: Path) -> Path:
    from kicad_tools.schema import PCB

    board = PCB.create(width=40.0, height=30.0, title="adopt")
    path = tmp_path / "proj" / "adopt.kicad_pcb"
    path.parent.mkdir()
    write_layer.save_pcb(board, path)
    return path


# --------------------------------------------------------------------------- built cases


def _sym_with(pins: list[str]) -> SExp:
    return SExp.list(
        "symbol", write_layer.string("X"),
        SExp.list("symbol", write_layer.string("X_1_1"), *[base._pin(n) for n in pins]),
    )  # fmt: skip


def _fp_with(pads: list[tuple[str, str]]) -> SExp:
    return SExp.list(
        "footprint", write_layer.string("X"),
        *[
            SExp.list("pad", write_layer.string(n), write_layer.symbol(t), write_layer.symbol("rect"),
                      SExp.list("at", 0, 0), SExp.list("size", 1, 1))
            for n, t in pads
        ],
    )  # fmt: skip


def test_a_symbol_pin_without_a_pad_is_a_mismatch_with_name_and_alternates() -> None:
    pin = base._pin("3")
    pin.append(SExp.list("alternate", write_layer.string("RX"), write_layer.symbol("input"), write_layer.symbol("line")))
    sym = SExp.list("symbol", write_layer.string("X"), SExp.list("symbol", write_layer.string("X_1_1"), base._pin("1"), pin))
    result = pa._pin_pad_comparison(sym, _fp_with([("1", "smd")]))
    assert result["verdict"] == "mismatch"
    assert result["pins_without_pad"] == [
        {"number": "3", "name": "~", "alternates": ["RX"], "types": ["passive"], "hidden": False, "reason": "no pad of this number"}
    ]


def test_a_pin_whose_only_pad_is_a_non_plated_hole_is_a_pin_without_a_pad() -> None:
    result = pa._pin_pad_comparison(_sym_with(["1", "2"]), _fp_with([("1", "smd"), ("2", "np_thru_hole")]))
    assert result["verdict"] == "mismatch"
    assert [p["number"] for p in result["pins_without_pad"]] == ["2"]
    assert result["pins_without_pad"][0]["reason"] == "the only pad of this number is a non-plated hole"


def test_a_numbered_pad_without_a_pin_is_a_mismatch() -> None:
    result = pa._pin_pad_comparison(_sym_with(["1", "2"]), _fp_with([("1", "smd"), ("2", "smd"), ("3", "smd")]))
    assert result["verdict"] == "mismatch"
    assert result["pads_without_pin"] == [{"number": "3", "types": ["smd"], "count": 1}]


@pytest.mark.parametrize("number", ["SH", "sh", "SHIELD", "MH1", "Mount", "SHELL_2"])
def test_a_shield_or_mounting_name_is_mechanical(number: str) -> None:
    result = pa._pin_pad_comparison(_sym_with(["1"]), _fp_with([("1", "smd"), (number, "thru_hole")]))
    assert result["verdict"] == "match_with_mechanical_pads", result
    assert result["mechanical_pads"] == [
        {"number": number, "types": ["thru_hole"], "count": 1, "kind": "shield_or_mounting_pad"}
    ]


@pytest.mark.parametrize("number", ["S1", "7", "EP", "GND", "A1"])
def test_other_unmatched_pad_names_are_never_assumed_mechanical(number: str) -> None:
    result = pa._pin_pad_comparison(_sym_with(["1"]), _fp_with([("1", "smd"), (number, "smd")]))
    assert result["verdict"] == "mismatch", result
    assert [p["number"] for p in result["pads_without_pin"]] == [number]


def test_stacked_pads_and_pins_with_the_same_number_are_one_number() -> None:
    result = pa._pin_pad_comparison(_sym_with(["1", "1", "2"]), _fp_with([("1", "smd"), ("1", "smd"), ("2", "smd")]))
    assert result["verdict"] == "match", result
    assert [(m["number"], m["pads"]) for m in result["matched"]] == [("1", 2), ("2", 1)]


def test_an_unnumbered_copper_pad_is_mechanical_and_a_pin_numbered_empty_is_unmatched() -> None:
    result = pa._pin_pad_comparison(_sym_with(["1"]), _fp_with([("1", "smd"), ("", "smd")]))
    assert result["mechanical_pads"][0]["kind"] == "unnumbered_pad"
    result = pa._pin_pad_comparison(_sym_with(["1", ""]), _fp_with([("1", "smd"), ("", "smd")]))
    assert result["verdict"] == "mismatch"
    assert [p["number"] for p in result["pins_without_pad"]] == [""]


# --------------------------------------------------------------------------- propose and confirm


def _edit(path: Path, change) -> None:
    root = write_layer.load(path)
    change(root)
    path.unlink()
    write_layer.save(root, path)


def _add_pin(part: dict, number: str) -> None:
    def change(root: SExp) -> None:
        symbol = next(c for c in root.children if not c.is_atom and c.name == "symbol")
        next(c for c in symbol.children if not c.is_atom and c.name == "symbol").append(base._pin(number))

    _edit(Path(part["symbol_path"]), change)


def _add_pad(part: dict, number: str, kind: str = "smd") -> None:
    footprint = next(Path(part["footprint_dir"]).glob("*.kicad_mod"))
    _edit(
        footprint,
        lambda root: root.append(
            SExp.list("pad", write_layer.string(number), write_layer.symbol(kind), write_layer.symbol("rect"),
                      SExp.list("at", 3, 0), SExp.list("size", 1, 1))
        ),
    )  # fmt: skip


def test_a_symbol_with_an_extra_pin_blocks_the_proposal(project: Path, tmp_path: Path) -> None:
    part = _part_assets(tmp_path, "C100")
    _add_pin(part, "3")
    result = _propose(project, [part], tmp_path / "rev")
    assert result["status"] == "blocked"
    assert result["revision_token"] is None
    assert any("pins without a copper pad" in p and "3" in p for p in result["parts"][0]["problems"]), result
    assert result["parts"][0]["pin_pad_check"]["pins_without_pad"][0]["number"] == "3"


# --------------------------------------------------------------------------- tool text


def _strings(name: str) -> list[str]:
    tree = ast.parse((REPO / "src" / "boardproof" / "toolsets" / name).read_text(encoding="utf-8"))
    return [" ".join(n.value.split()) for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def _having(name: str, *needles: str) -> list[str]:
    return [s for s in _strings(name) if all(n in s for n in needles)]


def test_the_propose_description_says_what_is_compared() -> None:
    assert _having(
        "library.py",
        "Dry run of adopting a LIST of parts",
        "pin_pad_check compares the symbol's pin NUMBERS with the footprint's pad NUMBERS",
        "a symbol pin without a copper pad rejects the part",
        "pads_without_pin",
        "pin_pad_verdict",
        "mechanical_pads",
        "alternate pin names are shown",
    )


def test_the_confirm_description_names_the_pin_pad_check() -> None:
    assert _having(
        "library.py",
        "Apply a propose_adopt_parts proposal",
        "pin_pad_numbers (symbol pin numbers against footprint pad numbers",
        "a pad without a pin is status warn",
    )


def test_the_skill_tells_the_agent_to_show_the_list_before_confirming() -> None:
    skill = " ".join((REPO / ".claude" / "skills" / "kicad-sourcing" / "SKILL.md").read_text(encoding="utf-8").split())
    assert "Show the user every entry of `pin_pad_check.pads_without_pin`" in skill
    assert "before `confirm_adopt_parts`" in skill
    assert "report `pin_pad_verdict: mismatch` after it" in skill


def test_a_pad_written_without_a_number_is_unnumbered_not_number_smd() -> None:
    # issue 454 item 1: KiCad writes the number first and always quoted ("" when empty,
    # pcb_io_kicad_sexpr.cpp); a raw (pad smd rect ...) has no number, the type is not the number
    footprint = SExp.list(
        "footprint", write_layer.string("X"),
        SExp.list("pad", write_layer.string("1"), write_layer.symbol("smd"), write_layer.symbol("rect"),
                  SExp.list("at", 0, 0), SExp.list("size", 1, 1)),
        SExp.list("pad", write_layer.symbol("smd"), write_layer.symbol("rect"),
                  SExp.list("at", 2, 0), SExp.list("size", 1, 1)),
    )  # fmt: skip
    assert pa._pad_records(footprint) == [("1", "smd"), ("", "smd")]
    assert pa._pad_numbers(footprint) == ["", "1"]
    result = pa._pin_pad_comparison(_sym_with(["1"]), footprint)
    assert result["pads_without_pin"] == []
    assert result["mechanical_pads"][0]["kind"] == "unnumbered_pad"


@needs_cli
def test_confirm_note_holds_both_a_pad_without_a_pin_and_a_shield_named_pad(project: Path, tmp_path: Path) -> None:
    # issue 454 item 4: both warnings are joined into one note
    part = _part_assets(tmp_path, "C100")
    _add_pad(part, "3")
    _add_pad(part, "MP1", "smd")
    proposed = _propose(project, [part], tmp_path / "rev")
    result = pa.confirm_adopt_parts(project, proposed["revision_token"], acknowledge_pin_pad=["C100"])
    assert result["status"] == "adopted", result
    assert result["pin_pad_verdict"] == "mismatch"
    note = result["note"]
    assert note.count("PIN/PAD WARNING:") == 1, note
    assert "C100 have footprint pads with no symbol pin" in note, note
    assert "C100: MP1 are plated pads with no symbol pin" in note and "shield or mounting name only" in note, note


def test_a_pad_numbered_like_a_type_keeps_its_number() -> None:
    footprint = SExp.list(
        "footprint", write_layer.string("X"),
        SExp.list("pad", write_layer.string("smd"), write_layer.symbol("smd"), write_layer.symbol("rect"),
                  SExp.list("at", 0, 0), SExp.list("size", 1, 1)),
    )  # fmt: skip
    assert pa._pad_records(footprint) == [("smd", "smd")]


def test_a_numberless_thru_hole_pad_counts_for_the_tail_intervals() -> None:
    footprint = SExp.list(
        "footprint", write_layer.string("X"),
        SExp.list("pad", write_layer.symbol("thru_hole"), write_layer.symbol("circle"),
                  SExp.list("at", 2, 0), SExp.list("size", 1, 1)),
    )  # fmt: skip
    assert pa._tail_intervals_mm(footprint) == [(1.5, 2.5)]


# issue 454 item 2: a PIN/PAD warning needs an explicit acknowledgement at confirm


@pytest.mark.parametrize("ack", [["C999"]])
def test_confirm_without_the_acknowledgement_writes_nothing_and_keeps_the_token(
    project: Path, tmp_path: Path, ack: list[str] | None
) -> None:
    part = _part_assets(tmp_path, "C100")
    _add_pad(part, "3")
    proposed = _propose(project, [part], tmp_path / "rev")
    calls: list[int] = []

    def render(*_args: object) -> dict:
        calls.append(1)
        raise AssertionError("no revision may be built without the acknowledgement")

    result = pa.confirm_adopt_parts(project, proposed["revision_token"], render=render, acknowledge_pin_pad=ack)
    assert result["status"] == "needs_acknowledgement", result
    assert result["pin_pad_acknowledgement_required"] == ["C100"]
    assert "PIN/PAD" in result["reason"] and "acknowledge_pin_pad" in result["reason"]
    assert not (tmp_path / "rev").exists() and not calls
    again = pa.confirm_adopt_parts(project, proposed["revision_token"], render=render)
    assert again["status"] == "needs_acknowledgement", again  # the token was not spent


def test_the_confirm_description_and_skill_name_the_acknowledgement() -> None:
    assert _having("library.py", "Apply a propose_adopt_parts proposal", "acknowledge_pin_pad", "needs_acknowledgement")
    skill = " ".join((REPO / ".claude" / "skills" / "kicad-sourcing" / "SKILL.md").read_text(encoding="utf-8").split())
    assert "acknowledge_pin_pad" in skill


# --------------------------------------------------------------------------- types and hidden pins (issue 454 item 3)


def _typed_pin(number: str, kind: str, name: str, hide: str | None) -> SExp:
    """``hide``: None, "new" for ``(hide yes)``, "old" for the bare pre-2024 ``hide`` atom
    (both read by KiCad's parseSymbolPin)."""
    pin = SExp.list("pin", write_layer.symbol(kind), write_layer.symbol("line"))
    if hide == "old":
        pin.append(write_layer.symbol("hide"))
    pin.append(SExp.list("at", 0, 0, 0))
    if hide == "new":
        pin.append(SExp.list("hide", write_layer.symbol("yes")))
    pin.append(SExp.list("name", write_layer.string(name)))
    pin.append(SExp.list("number", write_layer.string(number)))
    return pin


@pytest.mark.parametrize("hide", ["new", "old"])
def test_a_hidden_power_pin_is_listed_with_its_type_and_still_needs_a_pad(hide: str) -> None:
    sym = SExp.list(
        "symbol", write_layer.string("X"),
        SExp.list("symbol", write_layer.string("X_1_1"),
                  _typed_pin("1", "input", "IN", None), _typed_pin("2", "power_in", "GND", hide)),
    )  # fmt: skip
    matched = pa._pin_pad_comparison(sym, _fp_with([("1", "smd"), ("2", "smd")]))
    assert matched["verdict"] == "match"
    assert [(m["number"], m["types"], m["hidden"]) for m in matched["matched"]] == [
        ("1", ["input"], False), ("2", ["power_in"], True)
    ]  # fmt: skip
    assert matched["hidden_power_pins"] == [{"number": "2", "name": "GND"}]
    missing = pa._pin_pad_comparison(sym, _fp_with([("1", "smd")]))
    assert missing["verdict"] == "mismatch"
    assert [(p["number"], p["types"], p["hidden"]) for p in missing["pins_without_pad"]] == [("2", ["power_in"], True)]
    assert missing["hidden_power_pins"] == [{"number": "2", "name": "GND"}]


def test_a_visible_power_pin_is_not_a_hidden_power_pin() -> None:
    sym = SExp.list("symbol", write_layer.string("X"), _typed_pin("1", "power_in", "VCC", None))
    assert pa._pin_pad_comparison(sym, _fp_with([("1", "smd")]))["hidden_power_pins"] == []


@pytest.mark.parametrize("kind", ["input", "passive"])
def test_a_hidden_pin_of_another_type_is_not_a_hidden_power_pin(kind: str) -> None:
    sym = SExp.list("symbol", write_layer.string("X"), _typed_pin("1", kind, "A", "new"))
    result = pa._pin_pad_comparison(sym, _fp_with([("1", "smd")]))
    assert result["matched"][0]["hidden"] is True
    assert result["hidden_power_pins"] == []


def test_hide_no_is_a_visible_pin() -> None:
    pin = _typed_pin("1", "power_in", "VCC", None)
    pin.append(SExp.list("hide", write_layer.symbol("no")))
    result = pa._pin_pad_comparison(SExp.list("symbol", write_layer.string("X"), pin), _fp_with([("1", "smd")]))
    assert result["matched"][0]["hidden"] is False
    assert result["hidden_power_pins"] == []


def test_a_hidden_power_pin_in_both_body_styles_is_listed_once() -> None:
    sym = SExp.list(
        "symbol", write_layer.string("X"),
        SExp.list("symbol", write_layer.string("X_1_1"), _typed_pin("2", "power_in", "GND", "new")),
        SExp.list("symbol", write_layer.string("X_1_2"), _typed_pin("2", "power_in", "GND", "new")),
    )  # fmt: skip
    assert pa._pin_pad_comparison(sym, _fp_with([("2", "smd")]))["hidden_power_pins"] == [{"number": "2", "name": "GND"}]
