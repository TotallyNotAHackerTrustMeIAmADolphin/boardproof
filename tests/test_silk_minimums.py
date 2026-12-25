"""Tests for silkscreen text minimums (src/boardproof/silk_minimums.py).

Contract: build ticket 20.
Seams: ``scan_silk_texts``, ``propose_silkscreen_minimums`` and
``confirm_silkscreen_minimums``. Fixtures are the golden board plus nodes added
through ``kicad_tools`` (never hand-typed files); expected values are literals
worked out by hand from the fixture numbers, not recomputed by the code under test.

KiCad facts used (measured with kicad-cli 2026-10-11): ``(size H W)`` -- the FIRST
value is what ``text_height`` compares; the effective stroke is clamped to a quarter
of the narrower dimension, so a 0.5 mm wide text with ``(thickness 0.15)`` is graded
at 0.125 mm.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from boardproof import silk_minimums as sm
from boardproof import write_layer
from tests import _kicad_faults as faults
from tests._fixture_copy import copy_fixture

FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN_DIR = FIXTURES / "golden_attiny1616_board"
GOLDEN_NAME = "golden_attiny1616_board.kicad_pcb"

# test-local rule file: the one tolerated .kicad_dru, mirrors the board minimums
_DRU = (
    "(version 1)\n"
    '(rule "Silkscreen text" (layer "*SilkS") '
    "(condition \"A.Type == 'Text' || A.Type == 'Text Box'\") "
    "(constraint text_thickness (min 0.15mm)) (constraint text_height (min 1mm)))\n"
)

# (text, layer, height, width, thickness, x, mirror)
_BOARD_TEXTS = [
    ("SMALL-TOP", "F.SilkS", 0.8, 0.8, 0.10, 10, False),
    ("SMALL-BACK", "B.SilkS", 0.6, 0.9, 0.12, 20, True),
    ("FINE", "F.SilkS", 1.0, 1.0, 0.15, 30, False),
    ("THIN-ONLY", "F.SilkS", 1.2, 1.2, 0.10, 40, False),
    ("NARROW", "F.SilkS", 1.0, 0.5, 0.15, 50, False),
    ("COPPER-SMALL", "F.Cu", 0.5, 0.5, 0.05, 60, False),
    ("FAB-SMALL", "F.Fab", 0.5, 0.5, 0.05, 70, False),
    # height-only violation: effective stroke min(0.15, 0.9/4) = 0.15 is fine
    ("HEIGHT-ONLY", "F.SilkS", 0.9, 1.6, 0.15, 80, False),
    # H < W clamp direction: height and clamped stroke (0.5/4 = 0.125) both fail
    ("WIDE-LOW", "F.SilkS", 0.5, 1.5, 0.15, 90, False),
]


def _text_uuid(index: int) -> str:
    return f"00000000-0000-4000-8000-0000000000{index:02d}"


def _build(dest: Path, with_dru: bool = False) -> Path:
    from kicad_tools.schema import PCB
    from kicad_tools.sexp import SExp

    copy_fixture(GOLDEN_DIR, dest)
    pcb = dest / GOLDEN_NAME
    board = PCB.load(pcb)
    for i, (text, layer, h, w, t, x, mirror) in enumerate(_BOARD_TEXTS):
        node = SExp.list("gr_text", text)
        node.append(SExp.list("at", x, 20, 0))
        node.append(SExp.list("layer", layer))
        node.append(SExp.list("uuid", _text_uuid(i)))
        eff = SExp.list("effects", SExp.list("font", SExp.list("size", h, w), SExp.list("thickness", t)))
        if mirror:
            eff.append(SExp.list("justify", "left", "mirror"))
        node.append(eff)
        board._sexp.append(node)
    # footprint C1: Reference (visible, silk) made small; the hidden KiLib property
    # on silk made small too; Value is on F.Fab and must stay as it is.
    c1 = next(
        n for n in board._sexp.children
        if n.name == "footprint" and any(
            p.name == "property" and p.values[:2] == ["Reference", "C1"] for p in n.children
        )
    )
    for prop in (p for p in c1.children if p.name == "property"):
        font = prop.find("effects").find("font")
        if prop.values[0] == "Reference":
            font.find("size").set_value(0, 0.7)
            font.find("size").set_value(1, 0.7)
            font.find("thickness").set_value(0, 0.1)
        elif prop.values[0] == "KiLib_Generator":
            font.find("size").set_value(0, 0.5)
            font.find("size").set_value(1, 0.5)
            font.find("thickness").set_value(0, 0.05)
        elif prop.values[0] == "Value":
            font.find("size").set_value(0, 0.5)
            font.find("size").set_value(1, 0.5)
    write_layer.save_pcb(board, pcb)
    if with_dru:
        (dest / GOLDEN_NAME.replace(".kicad_pcb", ".kicad_dru")).write_text(_DRU, encoding="utf-8")
    return pcb


@pytest.fixture
def board(tmp_path: Path) -> Path:
    return _build(tmp_path / "proj")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree_hash(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): _sha(p) for p in sorted(root.rglob("*")) if p.is_file()}


def _apply(board: Path, tmp_path: Path, name: str = "rev", **kw) -> dict:
    proposal = sm.propose_silkscreen_minimums(board, tmp_path / name, **kw)
    assert proposal["status"] == "proposed", proposal
    return sm.confirm_silkscreen_minimums(board, proposal["revision_token"])


def _by_text(records: list[dict], text: str) -> dict:
    return next(r for r in records if r["text"] == text)


def _sizes(pcb: Path) -> dict[tuple[str, str], tuple]:
    """(owner or '', text) -> (height, width, thickness|None, layer) from the raw file."""
    return {(r["owner"] or "", r["text"]): (r["height"], r["width"], r["thickness"], r["layer"])
            for r in sm.scan_silk_texts(pcb)}


def test_every_text_below_minimums_is_raised_and_listed_others_untouched(board: Path, tmp_path: Path) -> None:
    before = _sizes(board)
    result = _apply(board, tmp_path)
    assert result["status"] == "applied"
    after = _sizes(Path(result["output_pcb"]))
    changed = {(c["owner"] or "", c["text"]) for c in result["changed"]}

    # literals worked by hand (see module docstring for the clamp rule)
    assert after[("", "SMALL-TOP")][:3] == (1.0, 1.0, 0.15)  # 0.8 * 1.25
    assert after[("", "SMALL-BACK")][:3] == (1.0, 1.5, 0.15)  # aspect 0.6:0.9 kept
    assert after[("", "THIN-ONLY")][:3] == (1.2, 1.2, 0.15)  # only stroke raised
    assert after[("", "NARROW")][:3] == (1.2, 0.6, 0.15)  # 1.0:0.5 kept, stroke clamp cleared
    assert after[("C1", "C1")][:3] == (1.0, 1.0, 0.15)  # Reference property, 0.7 -> 1.0 (x1.428571)
    assert after[("", "HEIGHT-ONLY")][:3] == (1.0, 1.77778, 0.15)  # x1.111111, 6 significant digits as kicad_tools writes
    assert after[("", "WIDE-LOW")][:3] == (1.0, 3.0, 0.15)  # x2, H<W
    assert after[("", "FINE")] == before[("", "FINE")] and ("", "FINE") not in changed

    for key in after:
        if key not in changed:
            assert after[key] == before[key]
    assert ("", "SMALL-TOP") in changed and ("", "THIN-ONLY") in changed

    entry = _by_text(result["changed"], "SMALL-TOP")
    assert entry["before"] == {"height": 0.8, "width": 0.8, "thickness": 0.1}
    assert entry["after"] == {"height": 1.0, "width": 1.0, "thickness": 0.15}
    assert entry["layer"] == "F.SilkS"


def test_dry_run_writes_nothing_and_source_is_untouched(board: Path, tmp_path: Path) -> None:
    root = board.parent
    snapshot = _tree_hash(root)
    siblings = sorted(p.name for p in tmp_path.iterdir())
    proposal = sm.propose_silkscreen_minimums(board, tmp_path / "rev")
    assert proposal["status"] == "proposed"
    assert _tree_hash(root) == snapshot
    assert sorted(p.name for p in tmp_path.iterdir()) == siblings
    assert {c["text"] for c in proposal["changes"]} >= {"SMALL-TOP", "SMALL-BACK", "THIN-ONLY", "NARROW"}
    sm.confirm_silkscreen_minimums(board, proposal["revision_token"])
    assert _tree_hash(root) == snapshot  # source untouched even after confirm
    assert (tmp_path / "rev" / GOLDEN_NAME).is_file()


# --- checkpoint ------------------------------------------------------------------


def test_corrupting_writer_is_caught_by_reload_verification(board: Path, tmp_path: Path, monkeypatch) -> None:
    original = write_layer.save_pcb

    def corrupt(pcb, path=None):  # simulate a writer that also drops a layer assignment
        for n in pcb._sexp.children:
            if n.name == "gr_text" and n.values and n.values[0] == "SMALL-TOP":
                n.find("layer").set_value(0, "F.Fab")
        return original(pcb, path)

    proposal = sm.propose_silkscreen_minimums(board, tmp_path / "rev")
    monkeypatch.setattr(write_layer, "save_pcb", corrupt)
    result = sm.confirm_silkscreen_minimums(board, proposal["revision_token"])
    assert result["status"] == "error" and "CRITICAL" in result["reason"]
    assert not (tmp_path / "rev").exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["proj"]


def test_declared_minimums_are_honoured_and_validated(board: Path, tmp_path: Path) -> None:
    result = _apply(board, tmp_path, min_height_mm=1.5, min_thickness_mm=0.2)
    after = _sizes(result["output_pcb"])
    assert after[("", "FINE")][0] >= 1.5 and after[("", "FINE")][2] >= 0.2
    for bad in (0, -1, float("nan")):
        assert sm.propose_silkscreen_minimums(board, tmp_path / "x", min_height_mm=bad)["status"] == "error"


# --- real kicad-cli ----------------------------------------------------------------


def test_real_kicad_cli_no_text_violation_after_and_violations_before(tmp_path: Path) -> None:
    from boardproof.kicad_cli import run_drc

    pcb = _build(tmp_path / "proj", with_dru=True)

    names = {_text_uuid(i): t[0] for i, t in enumerate(_BOARD_TEXTS)}

    def text_violations(path: Path) -> set[tuple[str, str]]:
        # By uuid, not by description: KiCad 10.0.9 puts the text in single quotes, not double ones
        # (issue 583). An item that is no board text counts under its description.
        return {
            (v["type"], names.get(item["uuid"], item["description"]))
            for v in run_drc(path)["violations"] if v["type"] in ("text_height", "text_thickness")
            for item in v["items"]
        }

    before = text_violations(pcb)
    assert ("text_height", "SMALL-TOP") in before
    assert ("text_thickness", "THIN-ONLY") in before  # height fine, stroke 0.10, no clamp
    assert ("text_thickness", "NARROW") in before  # H > W clamp
    assert ("text_height", "HEIGHT-ONLY") in before  # distinct: stroke is fine
    assert ("text_thickness", "HEIGHT-ONLY") not in before
    assert ("text_height", "WIDE-LOW") in before and ("text_thickness", "WIDE-LOW") in before  # H < W clamp
    assert ("text_height", "THIN-ONLY") not in before and ("text_height", "FINE") not in before

    result = _apply(pcb, tmp_path)
    assert result["status"] == "applied"
    out = Path(result["output_pcb"])
    assert (out.parent / GOLDEN_NAME.replace(".kicad_pcb", ".kicad_dru")).is_file()
    assert text_violations(out) == set()


# --- nodes the tool cannot safely resize, boxes, anchors, scale, cache ---------------


def test_footprint_level_unknown_silk_text_node_is_listed_unhandled(tmp_path: Path) -> None:
    from kicad_tools.schema import PCB
    from kicad_tools.sexp import parse_string

    pcb = _build(tmp_path / "proj")
    b = PCB.load(pcb)
    fp = next(n for n in b._sexp.children if n.name == "footprint")
    fp.append(
        parse_string('(fp_mystery "MYSTERY" (layer "B.SilkS") (effects (font (size 0.4 0.4) (thickness 0.1))))')
    )
    # An unknown token on purpose, so KiCad cannot load this board and the write layer's
    # parse check would refuse it: written with the layer's serialiser, unchecked.
    faults.write_unchecked(b._sexp, pcb)
    proposal = sm.propose_silkscreen_minimums(pcb, tmp_path / "rev")
    assert [u["kind"] for u in proposal["unhandled"]] == ["fp_mystery"]


def test_reused_private_names_exist_in_input_prep() -> None:
    from boardproof import input_prep

    assert all(hasattr(input_prep, n) for n in sm._REUSED_NAMES)


def test_only_unhandled_sub_minimum_text_is_not_nothing_to_do(tmp_path: Path) -> None:
    from kicad_tools.schema import PCB
    from kicad_tools.sexp import parse_string

    dest = tmp_path / "proj"
    copy_fixture(GOLDEN_DIR, dest)
    pcb = dest / GOLDEN_NAME
    b = PCB.load(pcb)
    b._sexp.append(parse_string(
        '(gr_text "NO-THICK" (at 130 20 0) (layer "F.SilkS") (uuid "eeeeeeee-0000-4000-8000-000000000009") '
        "(effects (font (size 0.5 0.5))))"
    ))
    write_layer.save_pcb(b, pcb)
    proposal = sm.propose_silkscreen_minimums(pcb, tmp_path / "rev")
    assert proposal["status"] == "unhandled_only"
    assert proposal["revision_token"] is None and proposal["changes"] == []
    assert [u["text"] for u in proposal["unhandled"]] == ["NO-THICK"]
    assert "remain" in proposal["note"]
