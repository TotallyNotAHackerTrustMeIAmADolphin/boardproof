"""Tests for making a confirmed board revision the project's board (issue 745).

Covers ``propose_apply_revision`` / ``confirm_apply_revision`` (drift guard on both the source
project and the revision board, KiCad lock guard, write-layer parse check, reload self-check,
single-use token, ``outside_changes`` record) and the ``apply_revision`` hint returned by
``checkpoint.build_revision``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from boardproof import apply_revision, checkpoint, gate_state, kicad_lock, outside_changes, write_layer
from tests._fixture_copy import copy_fixture

FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN_DIR = FIXTURES / "golden_attiny1616_board"
GOLDEN_NAME = "golden_attiny1616_board.kicad_pcb"


def _make_board_and_revision(tmp_path: Path) -> tuple[Path, Path]:
    """Copy the golden board into ``proj`` and a modified revision into ``rev``."""
    copy_fixture(GOLDEN_DIR, tmp_path / "proj")
    copy_fixture(GOLDEN_DIR, tmp_path / "rev")
    src = tmp_path / "proj" / GOLDEN_NAME
    rev = tmp_path / "rev" / GOLDEN_NAME
    _tweak_board_comment(rev, "revision from tool")
    return src, rev


def _tweak_board_comment(pcb: Path, comment: str) -> None:
    """Make a valid, minimal S-expression edit on ``pcb`` through the write layer."""
    from boardproof import title_block

    root = write_layer.load_file(pcb)
    title_block.apply_fields(root, {"title": comment}, None)
    write_layer.save(root, pcb)


def _touch_project_file(pcb: Path, tag: str) -> None:
    pro = pcb.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    data["x_test_drift"] = tag
    write_layer.save_project(data, pro)


def test_propose_is_dry_run_and_confirm_replaces_board_via_write_layer(tmp_path: Path, monkeypatch) -> None:
    record_dir = tmp_path / "records"
    monkeypatch.setenv(outside_changes.ENV_VAR, str(record_dir))
    src, rev = _make_board_and_revision(tmp_path)
    before_bytes = src.read_bytes()
    rev_serialised = write_layer.serialise(write_layer.load_file(rev))

    from boardproof.server import build_server

    server = build_server()
    propose_tool = server._tool_manager.get_tool("propose_apply_revision")
    confirm_tool = server._tool_manager.get_tool("confirm_apply_revision")
    assert propose_tool is not None and confirm_tool is not None

    proposal = propose_tool.fn(pcb_path=str(src), revision_pcb_path=str(rev))
    assert proposal["status"] == "proposed"
    assert isinstance(proposal["revision_token"], str) and proposal["revision_token"]
    assert src.read_bytes() == before_bytes  # dry run wrote nothing

    token = proposal["revision_token"]
    applied = confirm_tool.fn(pcb_path=str(src), revision_token=token)
    assert applied["status"] == "applied"
    assert applied["ok"] is True
    assert "gate" in applied
    assert applied["pcb_path"] == str(src)
    assert applied["revision_pcb"] == str(rev.resolve())
    assert applied["board_sha256_after"] == gate_state._hash_file(src)
    assert write_layer.serialise(write_layer.load_file(src)) == rev_serialised
    assert outside_changes.compare(src)[0] == outside_changes.SAME

    # Token is single-use.
    again = confirm_tool.fn(pcb_path=str(src), revision_token=token)
    assert again["status"] == "error"
    assert checkpoint.NO_PROPOSAL in again["reason"]


def test_propose_returns_nothing_to_do_for_identical_board(tmp_path: Path) -> None:
    copy_fixture(GOLDEN_DIR, tmp_path / "proj")
    copy_fixture(GOLDEN_DIR, tmp_path / "rev")
    src = tmp_path / "proj" / GOLDEN_NAME
    rev = tmp_path / "rev" / GOLDEN_NAME

    result = apply_revision.propose_apply_revision(src, rev)
    assert result["status"] == "nothing_to_do"
    assert result["revision_token"] is None


def test_propose_refuses_invalid_paths(tmp_path: Path) -> None:
    src, rev = _make_board_and_revision(tmp_path)

    same = apply_revision.propose_apply_revision(src, src)
    assert same["status"] == "error"
    assert same["revision_token"] is None

    missing = apply_revision.propose_apply_revision(src, tmp_path / "missing.kicad_pcb")
    assert missing["status"] == "error"
    assert missing["revision_token"] is None

    not_pcb = tmp_path / "note.txt"
    bad_ext = apply_revision.propose_apply_revision(src, not_pcb)
    assert bad_ext["status"] == "error"
    assert bad_ext["revision_token"] is None


def test_confirm_refuses_drift_in_source_project(tmp_path: Path) -> None:
    src, rev = _make_board_and_revision(tmp_path)
    proposal = apply_revision.propose_apply_revision(src, rev)
    token = proposal["revision_token"]

    _touch_project_file(src, "edited after propose")
    before_bytes = src.read_bytes()

    refused = apply_revision.confirm_apply_revision(src, token)
    assert refused["status"] == "error"
    assert refused["ok"] is False
    assert refused["code"] == "drift_detected"
    assert refused["stale"] is True
    assert src.read_bytes() == before_bytes

    # Drift spends the token.
    second = apply_revision.confirm_apply_revision(src, token)
    assert second["status"] == "error"
    assert checkpoint.NO_PROPOSAL in second["reason"]


def test_confirm_refuses_drift_in_revision_board(tmp_path: Path) -> None:
    src, rev = _make_board_and_revision(tmp_path)
    before_bytes = src.read_bytes()
    proposal = apply_revision.propose_apply_revision(src, rev)
    token = proposal["revision_token"]

    _tweak_board_comment(rev, "changed after propose")

    refused = apply_revision.confirm_apply_revision(src, token)
    assert refused["status"] == "error"
    assert refused["ok"] is False
    assert refused["code"] == "drift_detected"
    assert refused["stale"] is True
    assert src.read_bytes() == before_bytes


@pytest.mark.parametrize("suffix", [".kicad_pcb", ".kicad_pro"])
def test_confirm_refuses_when_kicad_lock_exists_and_keeps_token(tmp_path: Path, suffix: str) -> None:
    src, rev = _make_board_and_revision(tmp_path)
    before_bytes = src.read_bytes()
    proposal = apply_revision.propose_apply_revision(src, rev)
    token = proposal["revision_token"]

    guarded = src if suffix == ".kicad_pcb" else src.with_suffix(".kicad_pro")
    lock = kicad_lock.lock_file_for(guarded)
    lock.write_text(json.dumps({"hostname": "other-host", "username": "other-user"}), encoding="utf-8")
    try:
        refused = apply_revision.confirm_apply_revision(src, token)
        assert refused["ok"] is False
        assert refused["code"] == kicad_lock.CODE
        assert str(lock) in refused["reason"]
        assert src.read_bytes() == before_bytes
    finally:
        lock.unlink()

    # Token was kept: once the lock is gone, confirm succeeds.
    applied = apply_revision.confirm_apply_revision(src, token)
    assert applied["status"] == "applied"
    assert applied["ok"] is True


def test_confirm_self_check_catches_corrupted_write(tmp_path: Path, monkeypatch) -> None:
    src, rev = _make_board_and_revision(tmp_path)
    before_bytes = src.read_bytes()
    proposal = apply_revision.propose_apply_revision(src, rev)
    token = proposal["revision_token"]

    real_load = write_layer.load_file
    real_save = write_layer.save

    def corrupt_temp_then_verify(root, path, *, verify=None, **kwargs):
        def bad_verify(temp: Path) -> None:
            # Mutate the temp file so the reload disagrees with the intended revision.
            from boardproof import title_block

            corrupt = real_load(temp)
            title_block.apply_fields(corrupt, {"title": "CORRUPTED"}, None)
            monkeypatch.setattr(write_layer, "load_file", lambda _p: corrupt)
            try:
                assert verify is not None
                verify(temp)
            finally:
                monkeypatch.setattr(write_layer, "load_file", real_load)

        return real_save(root, path, verify=bad_verify, **kwargs)

    monkeypatch.setattr(write_layer, "save", corrupt_temp_then_verify)
    result = apply_revision.confirm_apply_revision(src, token)
    assert result["status"] == "error"
    assert result["ok"] is False
    assert result["code"] == checkpoint.WRITE_NOT_VERIFIED
    assert result["mismatches"]["count"] >= 1
    assert src.read_bytes() == before_bytes
    # No stray temp file left behind.
    assert not [p for p in src.parent.iterdir() if p.name.endswith(".tmp")]


def test_confirm_refuses_mismatched_pcb_path(tmp_path: Path) -> None:
    src, rev = _make_board_and_revision(tmp_path)
    copy_fixture(GOLDEN_DIR, tmp_path / "other")
    other = tmp_path / "other" / GOLDEN_NAME
    proposal = apply_revision.propose_apply_revision(src, rev)
    token = proposal["revision_token"]

    refused = apply_revision.confirm_apply_revision(other, token)
    assert refused["status"] == "error"
    assert refused["reason"] == checkpoint.PATH_MISMATCH


def test_build_revision_names_apply_revision_step(tmp_path: Path) -> None:
    copy_fixture(GOLDEN_DIR, tmp_path / "proj")
    src = tmp_path / "proj" / GOLDEN_NAME
    out = tmp_path / "out"

    result = checkpoint.build_revision(
        out,
        source_pcb=src,
        write=lambda tmp: checkpoint.copy_project(src, tmp),
        verify=lambda tmp, board: {"output_pcb": str(out / src.name)},
        success="done",
        before_verified="failed",
    )
    assert result["status"] == "done"
    assert "propose_apply_revision" in result["apply_revision"]
    assert "confirm_apply_revision" in result["apply_revision"]


def test_mcp_server_registers_apply_revision_tools_always_loaded() -> None:
    from boardproof.server import build_server

    server = build_server()
    tools = server._tool_manager.list_tools()
    names = {t.name for t in tools}
    assert "propose_apply_revision" in names
    assert "confirm_apply_revision" in names
    confirm_tool = next(t for t in tools if t.name == "confirm_apply_revision")
    assert write_layer.LOCK_SENTENCE in confirm_tool.description


def test_confirm_uses_resolved_revision_path_after_chdir(tmp_path: Path, monkeypatch) -> None:
    copy_fixture(GOLDEN_DIR, tmp_path / "proj")
    copy_fixture(GOLDEN_DIR, tmp_path / "rev_a")
    copy_fixture(GOLDEN_DIR, tmp_path / "rev_b")
    src = tmp_path / "proj" / GOLDEN_NAME
    rev_a = tmp_path / "rev_a" / GOLDEN_NAME
    rev_b = tmp_path / "rev_b" / GOLDEN_NAME
    _tweak_board_comment(rev_a, "proposed rev A")
    _tweak_board_comment(rev_b, "unproposed rev B")
    expected_serialised = write_layer.serialise(write_layer.load_file(rev_a))

    monkeypatch.chdir(tmp_path / "rev_a")
    proposal = apply_revision.propose_apply_revision(src, GOLDEN_NAME)
    assert proposal["status"] == "proposed"
    token = proposal["revision_token"]

    monkeypatch.chdir(tmp_path / "rev_b")
    applied = apply_revision.confirm_apply_revision(src, token)
    assert applied["status"] == "applied"
    assert applied["ok"] is True
    assert write_layer.serialise(write_layer.load_file(src)) == expected_serialised


def test_confirm_refuses_deleted_revision_board(tmp_path: Path) -> None:
    src, rev = _make_board_and_revision(tmp_path)
    before_bytes = src.read_bytes()
    proposal = apply_revision.propose_apply_revision(src, rev)
    token = proposal["revision_token"]

    rev.unlink()
    refused = apply_revision.confirm_apply_revision(src, token)
    assert refused["status"] == "error"
    assert refused["ok"] is False
    assert refused["code"] == "drift_detected"
    assert refused["stale"] is True
    assert src.read_bytes() == before_bytes

    second = apply_revision.confirm_apply_revision(src, token)
    assert second["status"] == "error"
    assert checkpoint.NO_PROPOSAL in second["reason"]


def test_confirm_refuses_rev_swapped_between_claim_and_read(tmp_path: Path, monkeypatch) -> None:
    src, rev = _make_board_and_revision(tmp_path)
    before_bytes = src.read_bytes()
    proposal = apply_revision.propose_apply_revision(src, rev)
    token = proposal["revision_token"]

    real_claim = apply_revision._PENDING.claim
    swapped = False

    def swap_after_claim(*args, **kwargs):
        nonlocal swapped
        entry, refused = real_claim(*args, **kwargs)
        if refused is None and not swapped:
            swapped = True
            _tweak_board_comment(rev, "SWAPPED BETWEEN CLAIM AND READ")
        return entry, refused

    monkeypatch.setattr(apply_revision._PENDING, "claim", swap_after_claim)
    refused = apply_revision.confirm_apply_revision(src, token)
    assert refused["status"] == "error"
    assert refused["ok"] is False
    assert refused["code"] == "drift_detected"
    assert refused["stale"] is True
    assert src.read_bytes() == before_bytes

    second = apply_revision.confirm_apply_revision(src, token)
    assert second["status"] == "error"
    assert checkpoint.NO_PROPOSAL in second["reason"]
