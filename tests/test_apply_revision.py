"""Tests for making a confirmed board revision the project's board (issue 745).

Covers ``propose_apply_revision`` / ``confirm_apply_revision`` (drift guard on both the source
project and the revision board, KiCad lock guard, write-layer parse check, reload self-check,
single-use token, ``outside_changes`` record) and the ``apply_revision`` hint returned by
``checkpoint.build_revision``.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from boardproof import apply_revision, checkpoint, gate_state, kicad_lock, outside_changes, write_layer
from tests._fixture_copy import copy_fixture

FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN_DIR = FIXTURES / "golden_attiny1616_board"
GOLDEN_NAME = "golden_attiny1616_board.kicad_pcb"


def _build(src: Path, out_dir: Path, change) -> dict:
    """A revision of ``src`` built the way the revision tools build one; ``change(pcb)`` edits the copy."""

    def write(tmp: Path) -> None:
        change(checkpoint.copy_project(src, tmp))

    built = checkpoint.build_revision(
        out_dir, source_pcb=src, write=write, verify=lambda tmp, state: {}, success="built", before_verified="x"
    )
    assert built["status"] == "built", built
    return built


def _make_board_and_revision(tmp_path: Path, change=None) -> tuple[Path, Path]:
    """Copy the golden board into ``proj`` and build a revision of it into ``rev``."""
    copy_fixture(GOLDEN_DIR, tmp_path / "proj")
    src = tmp_path / "proj" / GOLDEN_NAME
    _build(src, tmp_path / "rev", change or (lambda pcb: _tweak_board_comment(pcb, "revision from tool")))
    return src, tmp_path / "rev" / GOLDEN_NAME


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
    src, rev = _make_board_and_revision(tmp_path, change=lambda pcb: None)

    result = apply_revision.propose_apply_revision(src, rev)
    assert result["status"] == "nothing_to_do", result
    assert result["revision_token"] is None


def test_propose_refuses_invalid_paths(tmp_path: Path) -> None:
    src, rev = _make_board_and_revision(tmp_path)

    same = apply_revision.propose_apply_revision(src, src)
    assert same["status"] == "error"
    assert same["revision_token"] is None
    assert "same file" in same["reason"]

    missing = apply_revision.propose_apply_revision(src, tmp_path / "missing.kicad_pcb")
    assert missing["status"] == "error"
    assert missing["revision_token"] is None
    assert "revision board not found" in missing["reason"]
    no_board = apply_revision.propose_apply_revision(tmp_path / "missing.kicad_pcb", rev)
    assert "project board not found" in no_board["reason"]

    not_pcb = tmp_path / "note.txt"
    bad_ext = apply_revision.propose_apply_revision(src, not_pcb)
    assert bad_ext["status"] == "error"
    assert bad_ext["revision_token"] is None
    assert "revision_pcb_path must be a" in bad_ext["reason"]
    bad_src = apply_revision.propose_apply_revision(src.with_suffix(".kicad_pro"), rev)
    assert "pcb_path must be a" in bad_src["reason"]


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
    src = tmp_path / "proj" / GOLDEN_NAME
    rev_a = tmp_path / "rev_a" / GOLDEN_NAME
    _build(src, tmp_path / "rev_a", lambda pcb: _tweak_board_comment(pcb, "proposed rev A"))
    _build(src, tmp_path / "rev_b", lambda pcb: _tweak_board_comment(pcb, "unproposed rev B"))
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


# --- the pair takes only what it can prove (issue 759) --------------------------------------------


def _refused(src: Path, rev: Path, *words: str) -> None:
    before = src.read_bytes()
    result = apply_revision.propose_apply_revision(src, rev)
    assert result["status"] == "error", result
    assert result["code"] == apply_revision.NOT_APPLICABLE
    assert result["revision_token"] is None
    for word in words:
        assert word in result["reason"], result["reason"]
    assert src.read_bytes() == before


def test_a_revision_older_than_the_board_is_refused(tmp_path: Path) -> None:
    src, rev = _make_board_and_revision(tmp_path)
    _tweak_board_comment(src, "user work after the revision was built")
    _refused(src, rev, "changed since the revision was built")


def test_a_revision_that_changes_the_project_file_is_refused_and_the_reply_says_so(tmp_path: Path) -> None:
    copy_fixture(GOLDEN_DIR, tmp_path / "proj")
    src = tmp_path / "proj" / GOLDEN_NAME
    built = _build(src, tmp_path / "rev", lambda pcb: _touch_project_file(pcb, "new rules"))
    assert built["apply_revision"] != checkpoint.APPLY_REVISION_HINT
    assert "golden_attiny1616_board.kicad_pro" in built["apply_revision"]
    _refused(src, tmp_path / "rev" / GOLDEN_NAME, "also changes", "golden_attiny1616_board.kicad_pro")


def test_a_revision_that_removes_a_file_is_refused(tmp_path: Path) -> None:
    src, rev = _make_board_and_revision(tmp_path, change=lambda pcb: pcb.with_suffix(".kicad_sch").unlink())
    _refused(src, rev, "also changes", "golden_attiny1616_board.kicad_sch")


def test_a_board_of_another_project_is_refused(tmp_path: Path) -> None:
    src, rev = _make_board_and_revision(tmp_path)
    copy_fixture(GOLDEN_DIR, tmp_path / "other")
    _refused(tmp_path / "other" / GOLDEN_NAME, rev, "built from another board")
    copy_fixture(GOLDEN_DIR, tmp_path / "by_hand")
    _tweak_board_comment(tmp_path / "by_hand" / GOLDEN_NAME, "no tool built this")
    _refused(src, tmp_path / "by_hand" / GOLDEN_NAME, "holds no record")


def test_another_board_file_in_the_revision_folder_is_refused(tmp_path: Path) -> None:
    src, rev = _make_board_and_revision(tmp_path)
    second = rev.with_name("second.kicad_pcb")
    shutil.copyfile(rev, second)
    _refused(src, second, "holds no record")


def test_after_a_restart_the_record_is_gone_and_said_so(tmp_path: Path, monkeypatch) -> None:
    src, rev = _make_board_and_revision(tmp_path)
    monkeypatch.setattr(checkpoint, "_RECORDS", {})
    _refused(src, rev, "holds no record", "after a restart")


@pytest.mark.parametrize("when", ["before propose", "after propose"])
@pytest.mark.parametrize("what", ["changed", "added", "table added"])
def test_a_revision_folder_changed_since_it_was_built_is_refused(tmp_path: Path, when: str, what: str) -> None:
    src, rev = _make_board_and_revision(tmp_path)
    before = src.read_bytes()
    token = None
    if when == "after propose":
        token = apply_revision.propose_apply_revision(src, rev)["revision_token"]
    if what == "changed":
        _touch_project_file(rev, "edited in the revision")
    elif what == "table added":
        shutil.copyfile(rev.with_suffix(".kicad_pro"), rev.with_name("fp-lib-table"))
    else:
        write_layer.save_bytes(b"(version 1)", rev.with_name("added.kicad_dru"), verify=lambda _p: None)
    if token is None:
        _refused(src, rev, "revision folder changed")
        return
    result = apply_revision.confirm_apply_revision(src, token)
    assert result["ok"] is False and result["code"] == apply_revision.NOT_APPLICABLE, result
    assert "revision folder changed" in result["reason"]
    assert src.read_bytes() == before
    again = apply_revision.confirm_apply_revision(src, token)
    assert checkpoint.NO_PROPOSAL in again["reason"], again


def test_a_project_that_changed_while_the_revision_was_built_gets_no_record(tmp_path: Path) -> None:
    copy_fixture(GOLDEN_DIR, tmp_path / "proj")
    src = tmp_path / "proj" / GOLDEN_NAME

    def change(pcb: Path) -> None:
        _tweak_board_comment(pcb, "tool")
        _touch_project_file(src, "the user saved during the build")

    built = _build(src, tmp_path / "rev", change)
    assert "changed while the revision was built" in built["apply_revision"]
    assert "build the revision again" in built["apply_revision"]
    assert "revision folder" not in built["apply_revision"] and "take" not in built["apply_revision"].split()
    _refused(src, tmp_path / "rev" / GOLDEN_NAME, "holds no record")


def test_an_unreadable_file_is_never_taken_as_unchanged(tmp_path: Path, monkeypatch) -> None:
    real = checkpoint._digest
    monkeypatch.setattr(checkpoint, "_digest", lambda p: None if p.suffix == ".kicad_pro" else real(p))
    src, rev = _make_board_and_revision(tmp_path)
    _refused(src, rev, "also changes", "kicad_pro")


def test_a_symlinked_board_path_is_refused(tmp_path: Path) -> None:
    src, rev = _make_board_and_revision(tmp_path)
    link = src.with_name("linked.kicad_pcb")
    try:
        link.symlink_to(src)
    except OSError:
        pytest.skip("no symbolic links here")
    result = apply_revision.propose_apply_revision(link, rev)
    assert result["status"] == "error" and "symbolic link" in result["reason"], result
    assert link.is_symlink()


def test_a_write_that_fails_before_the_move_leaves_the_old_board(tmp_path: Path, monkeypatch) -> None:
    src, rev = _make_board_and_revision(tmp_path)
    before = src.read_bytes()
    names = sorted(p.name for p in src.parent.iterdir())
    token = apply_revision.propose_apply_revision(src, rev)["revision_token"]

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(write_layer.os, "replace", fail)
    result = apply_revision.confirm_apply_revision(src, token)
    monkeypatch.undo()
    assert result["ok"] is False and "disk full" in result["reason"], result
    assert src.read_bytes() == before
    assert sorted(p.name for p in src.parent.iterdir()) == names


@pytest.mark.parametrize("when", ["at propose", "at confirm"])
def test_a_revision_of_a_newer_file_version_is_refused(tmp_path: Path, monkeypatch, when: str) -> None:
    src, rev = _make_board_and_revision(tmp_path)
    before = src.read_bytes()
    token = apply_revision.propose_apply_revision(src, rev)["revision_token"] if when == "at confirm" else None
    monkeypatch.setitem(write_layer.NEWEST_MEASURED_VERSION, "kicad_pcb", 1)
    if token is None:
        result = apply_revision.propose_apply_revision(src, rev)
        assert result["revision_token"] is None
    else:

        def never(*args, **kwargs):
            raise AssertionError("a revision of a newer version must be refused before anything is written")

        monkeypatch.setattr(write_layer, "save", never)
        result = apply_revision.confirm_apply_revision(src, token)
    assert result["ok"] is False and result["code"] == "unsupported_file_version", result
    assert src.read_bytes() == before


def test_propose_never_calls_unreadable_boards_identical(tmp_path: Path, monkeypatch) -> None:
    """The record check reads the files first; these guards are for a file that stops being readable after it."""
    src, rev = _make_board_and_revision(tmp_path)
    monkeypatch.setattr(checkpoint, "revision_problem", lambda *a: None)
    real = gate_state._hash_file
    for unreadable, words in ((src, "project board could not be read"), (rev, "revision board could not be read")):
        monkeypatch.setattr(gate_state, "_hash_file", lambda p, u=unreadable: None if Path(p) == u else real(p))
        result = apply_revision.propose_apply_revision(src, rev)
        assert result["status"] == "error" and words in result["reason"], result
    monkeypatch.setattr(gate_state, "_hash_file", real)
    monkeypatch.setattr(checkpoint, "composite_hash", lambda p: (None, "cannot hash"))
    result = apply_revision.propose_apply_revision(src, rev)
    assert result["revision_token"] is None and "cannot hash" in result["reason"], result


@pytest.mark.parametrize("failure", ["revision unreadable", "parse check"])
def test_confirm_reports_a_failure_and_leaves_the_board(tmp_path: Path, monkeypatch, failure: str) -> None:
    src, rev = _make_board_and_revision(tmp_path)
    before = src.read_bytes()
    token = apply_revision.propose_apply_revision(src, rev)["revision_token"]
    if failure == "parse check":

        def refuse(*args, **kwargs):
            raise write_layer.WriteLayerError("parse_check_failed", "KiCad cannot load it")

        monkeypatch.setattr(write_layer, "parse_check", refuse)
    else:
        monkeypatch.setattr(apply_revision._PENDING, "claim", _claim_then_remove(rev.resolve()))
    result = apply_revision.confirm_apply_revision(src, token)
    assert result["ok"] is False, result
    assert result["code"] == ("parse_check_failed" if failure == "parse check" else "drift_detected")
    assert src.read_bytes() == before


def _claim_then_remove(rev: Path):
    real_claim = apply_revision._PENDING.claim

    def claim(*args, **kwargs):
        found = real_claim(*args, **kwargs)
        rev.unlink()
        return found

    return claim


def test_a_scratch_copy_made_during_the_build_is_not_the_baseline(tmp_path: Path) -> None:
    def change(pcb: Path) -> None:
        _touch_project_file(pcb, "new rules")
        checkpoint.copy_project(pcb, tmp_path / "scratch")

    src, rev = _make_board_and_revision(tmp_path, change=change)
    _refused(src, rev, "also changes", "golden_attiny1616_board.kicad_pro")


def test_a_file_replaced_by_a_link_is_a_change(tmp_path: Path) -> None:
    def change(pcb: Path) -> None:
        pro = pcb.with_suffix(".kicad_pro")
        elsewhere = tmp_path / "elsewhere.kicad_pro"
        shutil.copyfile(pro, elsewhere)
        pro.unlink()
        try:
            pro.symlink_to(elsewhere)
        except OSError:
            pytest.skip("no symbolic links here")

    copy_fixture(GOLDEN_DIR, tmp_path / "proj")
    src = tmp_path / "proj" / GOLDEN_NAME

    def write(tmp: Path) -> None:
        change(checkpoint.copy_project(src, tmp))

    built = checkpoint.build_revision(
        tmp_path / "rev", source_pcb=src, write=write, verify=lambda tmp, s: {}, success="built", before_verified="x"
    )
    assert built["status"] == "built", built
    _refused(src, tmp_path / "rev" / GOLDEN_NAME, "also changes", "kicad_pro")


def test_hand_advice_is_not_given_once_the_project_has_changed(tmp_path: Path) -> None:
    src, rev = _make_board_and_revision(tmp_path, change=lambda pcb: _touch_project_file(pcb, "new rules"))
    _tweak_board_comment(src, "user work after the revision was built")
    _refused(src, rev, "changed since the revision was built")
    assert "take the changed files" not in apply_revision.propose_apply_revision(src, rev)["reason"]
