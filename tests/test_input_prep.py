"""Tests for input preparation (src/boardproof/input_prep.py).

Contract: build ticket 2.
Seams: ``check_router_text_moves``, ``propose_input_preparation`` and
``confirm_input_preparation``. Fixtures are built through ``kicad_tools`` nodes
from the golden board, never hand-typed files; expectations are literals from
the fixture build, not recomputed by the code under test.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from boardproof import input_prep, verify_board
from boardproof import write_layer
from boardproof.kicad_cli import run_drc
from tests._fixture_copy import copy_fixture
from boardproof import checkpoint
from tests import _kicad_faults as faults
from boardproof import verify_board as gate

FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN_DIR = FIXTURES / "golden_attiny1616_board"
GOLDEN_NAME = "golden_attiny1616_board.kicad_pcb"

# (text, layer, x, y) added to the golden board; one on silkscreen must stay put.
_ADDED = [
    ("TOP-COPPER-NOTE", "F.Cu", 20.0, 20.0),
    ("BOTTOM-COPPER-NOTE", "B.Cu", 25.0, 25.0),
    ("ALREADY-SILK", "F.SilkS", 30.0, 30.0),
]

_FONT = "(effects (font (size 1 1) (thickness 0.15)))"


def _build_fixture(dest: Path, extra_nodes: tuple[str, ...] = (), routed: bool = False) -> Path:
    """Copy the golden project and add nodes through kicad_tools (SExp / parse_sexp)."""
    from kicad_tools.schema import PCB
    from kicad_tools.sexp import SExp, parse_string

    copy_fixture(GOLDEN_DIR, dest)
    pcb_path = dest / GOLDEN_NAME
    board = PCB.load(pcb_path)
    for index, (text, layer, x, y) in enumerate(_ADDED):
        node = SExp.list("gr_text", text)
        node.append(SExp.list("at", x, y, 0))
        node.append(SExp.list("layer", layer))
        node.append(SExp.list("uuid", f"00000000-0000-4000-8000-0000000000{index:02d}"))
        node.append(SExp.list("effects", SExp.list("font", SExp.list("size", 1, 1), SExp.list("thickness", 0.15))))
        board._sexp.append(node)
    for text in extra_nodes:
        board._sexp.append(parse_string(text))
    if routed:
        for i in range(3):
            seg = SExp.list("segment")
            seg.append(SExp.list("start", 10 + i, 10))
            seg.append(SExp.list("end", 12 + i, 10))
            seg.append(SExp.list("width", 0.25))
            seg.append(SExp.list("layer", "F.Cu"))
            seg.append(SExp.list("net", 1))
            seg.append(SExp.list("uuid", f"11111111-0000-4000-8000-00000000000{i}"))
            board._sexp.append(seg)
        via = SExp.list("via")
        via.append(SExp.list("at", 15, 15))
        via.append(SExp.list("size", 0.8))
        via.append(SExp.list("drill", 0.4))
        via.append(SExp.list("layers", "F.Cu", "B.Cu"))
        via.append(SExp.list("net", 1))
        via.append(SExp.list("uuid", "22222222-0000-4000-8000-000000000000"))
        board._sexp.append(via)
        zone = SExp.list("zone")
        zone.append(SExp.list("net", 1))
        zone.append(SExp.list("net_name", "GND"))
        zone.append(SExp.list("layer", "B.Cu"))
        zone.append(SExp.list("uuid", "33333333-0000-4000-8000-000000000000"))
        board._sexp.append(zone)
    write_layer.save_pcb(board, pcb_path)
    return pcb_path


@pytest.fixture
def board(tmp_path: Path) -> Path:
    return _build_fixture(tmp_path / "proj")


_EMPTY = {"violations": [], "unconnected_items": [], "schematic_parity": [], "ignored_checks": []}


def _fake_drc(report: dict | None = None, calls: list | None = None):
    def run(path, **_kwargs):
        # The gate must be grading the PREPARED content, not the original.
        assert input_prep.copper_texts(path) == []
        if calls is not None:
            calls.append(Path(path))
        return report or _EMPTY

    return run


def _prepare(board: Path, tmp_path: Path, drc=None, name: str = "prepared") -> dict:
    proposal = input_prep.propose_input_preparation(board, tmp_path / name)
    assert proposal["status"] == "proposed"
    return input_prep.confirm_input_preparation(
        board, proposal["revision_token"], parity="required", drc=drc or _fake_drc()
    )


def _patch_save(monkeypatch, mutate) -> None:
    """Make the write layer's save_pcb apply ``mutate(sexp)`` to the tree first (simulates a corrupting writer)."""
    original = write_layer.save_pcb

    def save(pcb, path=None):
        mutate(pcb._sexp)
        return original(pcb, path)

    monkeypatch.setattr(write_layer, "save_pcb", save)


def _stray(tmp_path: Path) -> list[str]:
    return sorted(p.name for p in tmp_path.iterdir() if p.name != "proj")


def test_original_untouched_and_prepared_is_new_revision(board: Path, tmp_path: Path) -> None:
    before = hashlib.sha256(board.read_bytes()).hexdigest()
    result = _prepare(board, tmp_path)
    assert hashlib.sha256(board.read_bytes()).hexdigest() == before
    assert Path(result["output_pcb"]).resolve() != board.resolve()
    assert Path(result["output_pcb"]).parent.joinpath("golden_attiny1616_board.kicad_pro").is_file()


def test_dry_run_writes_nothing(board: Path, tmp_path: Path) -> None:
    out = tmp_path / "prepared"
    proposal = input_prep.propose_input_preparation(board, out)
    assert proposal["status"] == "proposed"
    assert len(proposal["moves"]) == 2
    assert not out.exists()


def test_source_drift_after_proposal_is_rejected(board: Path, tmp_path: Path) -> None:
    drifted = input_prep.propose_input_preparation(board, tmp_path / "p2")
    faults.drift(board)
    result = input_prep.confirm_input_preparation(
        board, drifted["revision_token"], parity="required", drc=_fake_drc()
    )
    assert result["status"] == "error"
    assert not (tmp_path / "p2").exists()


def test_token_expires_by_injected_clock(board: Path, tmp_path: Path, monkeypatch) -> None:
    now = [1_000_000.0]
    monkeypatch.setattr(input_prep, "_clock", lambda: now[0])
    proposal = input_prep.propose_input_preparation(board, tmp_path / "p")
    now[0] += checkpoint.TTL_SECONDS + 1
    result = input_prep.confirm_input_preparation(
        board, proposal["revision_token"], parity="required", drc=_fake_drc()
    )
    assert result["status"] == "error"
    assert not (tmp_path / "p").exists()


def test_confirm_with_a_different_pcb_path_is_refused_and_token_survives(board: Path, tmp_path: Path) -> None:
    other = _build_fixture(tmp_path / "other")
    proposal = input_prep.propose_input_preparation(board, tmp_path / "p")
    wrong = input_prep.confirm_input_preparation(
        other, proposal["revision_token"], parity="required", drc=_fake_drc()
    )
    assert wrong["status"] == "error"
    assert not (tmp_path / "p").exists()
    right = input_prep.confirm_input_preparation(
        board, proposal["revision_token"], parity="required", drc=_fake_drc()
    )
    assert right["status"] == "prepared"


def test_output_dir_inside_source_tree_is_refused(board: Path) -> None:
    proposal = input_prep.propose_input_preparation(board, board.parent / "sub" / "prepared")
    assert proposal["status"] == "error"
    assert "inside" in proposal["reason"]
    assert not (board.parent / "sub").exists()


def test_non_empty_output_dir_is_refused_at_propose(board: Path, tmp_path: Path) -> None:
    out = tmp_path / "taken"
    out.mkdir()
    (out / "something.txt").write_text("x")
    proposal = input_prep.propose_input_preparation(board, out)
    assert proposal["status"] == "error"
    assert "not empty" in proposal["reason"]


def test_failed_save_leaves_no_half_built_revision_and_token_stays_usable(
    board: Path, tmp_path: Path, monkeypatch
) -> None:
    out = tmp_path / "prepared"
    proposal = input_prep.propose_input_preparation(board, out)
    with monkeypatch.context() as patch:

        def boom(pcb, path=None):
            raise OSError("disk full")

        patch.setattr(write_layer, "save_pcb", boom)
        failed = input_prep.confirm_input_preparation(
            board, proposal["revision_token"], parity="required", drc=_fake_drc()
        )
    assert failed["status"] == "incomplete"
    assert not out.exists()
    assert _stray(tmp_path) == []
    retry = input_prep.confirm_input_preparation(
        board, proposal["revision_token"], parity="required", drc=_fake_drc()
    )
    assert retry["status"] == "prepared"


# --- failure cleanup (M1) --------------------------------------------------------


def test_copper_remaining_after_reload_is_caught_and_cleaned(board: Path, tmp_path: Path, monkeypatch) -> None:
    def revert_one(sexp) -> None:  # a writer that leaves one text on copper
        for n in sexp.children:
            if n.name == "gr_text" and str(n.values[0]) == "TOP-COPPER-NOTE":
                n.find("layer").set_value(0, "F.Cu")

    _patch_save(monkeypatch, revert_one)
    result = _prepare(board, tmp_path)
    assert result["status"] == "error"
    assert "remain" in result["reason"]
    assert _stray(tmp_path) == []


def test_node_count_change_is_caught(board: Path, tmp_path: Path, monkeypatch) -> None:
    def drop_text(sexp) -> None:
        victim = [n for n in sexp.children if n.name == "gr_text" and str(n.values[0]) == "ALREADY-SILK"][0]
        sexp.remove(victim)

    _patch_save(monkeypatch, drop_text)
    result = _prepare(board, tmp_path)
    assert result["status"] == "error"
    assert "counts" in result["reason"]
    assert _stray(tmp_path) == []


def test_wrong_layer_after_reload_is_caught(board: Path, tmp_path: Path, monkeypatch) -> None:
    def wrong_layer(sexp) -> None:
        for n in sexp.children:
            if n.name == "gr_text" and str(n.values[0]) == "TOP-COPPER-NOTE":
                n.find("layer").set_value(0, "F.Fab")

    _patch_save(monkeypatch, wrong_layer)
    result = _prepare(board, tmp_path)
    assert result["status"] == "error"
    assert "layer" in result["reason"]
    assert _stray(tmp_path) == []


def test_wrong_layer_is_caught_even_when_uuids_are_duplicated(tmp_path: Path, monkeypatch) -> None:
    dup = "00000000-0000-4000-8000-0000000000aa"
    board = _build_fixture(
        tmp_path / "proj",
        (
            f'(gr_text "DUP-F" (at 40 40 0) (layer "F.Cu") (uuid "{dup}") {_FONT})',
            f'(gr_text "DUP-B" (at 41 40 0) (layer "B.Cu") (uuid "{dup}") {_FONT})',
        ),
    )

    def swap(sexp) -> None:  # DUP-B lands on the front silkscreen: right uuid, wrong layer
        for n in sexp.children:
            if n.name == "gr_text" and str(n.values[0]) == "DUP-B":
                n.find("layer").set_value(0, "F.SilkS")

    _patch_save(monkeypatch, swap)
    result = _prepare(board, tmp_path)
    assert result["status"] == "error"


# --- unhandled copper items (L1/L2) -----------------------------------------------


def test_only_unhandled_items_is_nothing_to_do_but_not_clean(tmp_path: Path) -> None:
    board = _build_fixture(
        tmp_path / "proj",
        (f'(gr_text "INNER" (at 40 40 0) (layer "In2.Cu") (uuid "00000000-0000-4000-8000-0000000000b3") {_FONT})',),
    )
    first = _prepare(board, tmp_path)  # moves the two outer-layer texts first
    again = input_prep.propose_input_preparation(first["output_pcb"], tmp_path / "second")
    assert again["status"] == "nothing_to_do"
    assert [u["text"] for u in again["unhandled"]] == ["INNER"]


def test_oversized_project_is_refused_without_leftovers(board: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(gate, "_MAX_COPY_BYTES", 1)
    proposal = input_prep.propose_input_preparation(board, tmp_path / "prepared")
    result = input_prep.confirm_input_preparation(
        board, proposal["revision_token"], parity="required", drc=_fake_drc()
    )
    assert result["status"] in ("error", "incomplete")
    assert "too large" in result["reason"]
    assert _stray(tmp_path) == []


# --- real kicad-cli ---------------------------------------------------------------


def test_real_kicad_cli_floor_and_pinned_baseline(board: Path, tmp_path: Path) -> None:
    """Real kicad-cli: the golden board is unrouted, so its floor is its unconnected items."""
    result = _prepare(board, tmp_path, drc=run_drc)
    assert result["input_floor"]["unconnected_nets"] > 0
    regraded = verify_board.verify_board(result["output_pcb"], parity="required", baseline=result["baseline"])
    assert not any("rules changed" in r for r in regraded["incomplete_reasons"])


# --- round 2 ----------------------------------------------------------------------


def test_gate_failure_after_rename_reports_incomplete_with_the_revision(board: Path, tmp_path: Path) -> None:
    from boardproof.kicad_cli import KicadCliError

    def missing_cli(path, **_kwargs):
        raise KicadCliError("kicad-cli not found")

    result = _prepare(board, tmp_path, drc=missing_cli)
    assert result["status"] == "incomplete"
    assert Path(result["output_pcb"]).is_file()
    assert input_prep.check_router_text_moves(result["output_pcb"])["ok"] is True
    assert "kicad-cli" in result["reason"]
    assert [m["text"] for m in result["moved"]]  # the moves are still reported


def test_unhandled_drift_during_preparation_is_caught(tmp_path: Path, monkeypatch) -> None:
    board = _build_fixture(
        tmp_path / "proj",
        (
            '(gr_text_box "BOX" (start 45 40) (end 55 45) (layer "F.Cu") '
            '(uuid "00000000-0000-4000-8000-0000000000b5"))',
        ),
    )

    def move_box(sexp) -> None:  # a writer that relocates the unhandled text box
        for n in sexp.children:
            if n.name == "gr_text_box":
                n.find("layer").set_value(0, "B.Cu")

    _patch_save(monkeypatch, move_box)
    result = _prepare(board, tmp_path)
    assert result["status"] == "error"
    assert "unhandled" in result["reason"]
    assert _stray(tmp_path) == []


def test_created_parent_directories_are_removed_on_failure(board: Path, tmp_path: Path, monkeypatch) -> None:
    out = tmp_path / "deep" / "er" / "prepared"
    proposal = input_prep.propose_input_preparation(board, out)

    def boom(pcb, path=None):
        raise OSError("disk full")

    monkeypatch.setattr(write_layer, "save_pcb", boom)
    result = input_prep.confirm_input_preparation(
        board, proposal["revision_token"], parity="required", drc=_fake_drc()
    )
    assert result["status"] == "incomplete"
    assert not (tmp_path / "deep").exists()
