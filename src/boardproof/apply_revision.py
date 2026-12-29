"""Make a confirmed board revision the project's board through the write layer (issue 745).

The revision tools (dangling copper removal, track edits, track widening, via edits, zone refill,
and the other checkpoint pairs built on ``checkpoint.build_revision``) write a new board into a
folder outside the project and leave the source untouched. Without a tool to put an accepted
revision back in place, agents copied the file back with ``cp``, skipping every guard of the
write layer.

This checkpointed pair replaces the project's board file, and only that file. It takes a revision
only with proof (``checkpoint.revision_problem``, issue 759): ``checkpoint.build_revision`` of this
server process built it from ``pcb_path``, the project's composite hash is still the one of that
moment, the files recorded in the revision folder are unchanged, no design file was added, and
besides the board nothing differs from the copy of the source. Everything else is refused
(``revision_not_applicable``), also after a server restart, because the record is in memory.

- ``propose_apply_revision(pcb_path, revision_pcb_path)`` writes nothing and returns a
  ``revision_token`` that hashes both the source project (composite hash via
  ``checkpoint.Pending``) and the revision board (``extra_files``).
- ``confirm_apply_revision(pcb_path, revision_token)`` refuses on drift in either the source
  project or the revision board (``drift_detected``, token spent), refuses while KiCad holds a
  lock on the board or its project file (``file_open_in_kicad``, token kept), reads the revision's
  bytes once, checks the proof again and the file version, and writes it over the project's board
  through ``write_layer.save`` (parse check, reload self-check comparing tag counts and the
  serialised S-expression, atomic ``os.replace`` recorded in ``outside_changes``).
"""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path
from typing import Any

from boardproof import checkpoint, gate_state, write_layer

NOT_APPLICABLE = "revision_not_applicable"
_DRIFT = "drift_detected: the project or the revision board changed since the proposal; propose again"
_KEPT = "nothing was written and the revision_token is still valid"
_PCB_SUFFIX = ".kicad_pcb"
_MAX_LISTED = 20

_clock = time.monotonic
_PENDING = checkpoint.Pending(clock=lambda: _clock())


def _same_path(a: Path, b: Path) -> bool:
    return os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve()))


def _verify_written(temp: Path, expected_root: Any, target_name: str) -> None:
    """Reload ``temp`` and require its tag counts and serialised S-expression to match ``expected_root``."""
    reloaded = write_layer.load_file(temp)
    expected_counts = write_layer.saved_tag_counts(expected_root)
    actual_counts = write_layer.saved_tag_counts(reloaded)
    mismatches: list[dict[str, Any]] = []
    for tag in sorted(expected_counts.keys() | actual_counts.keys()):
        exp = expected_counts.get(tag, 0)
        act = actual_counts.get(tag, 0)
        if exp != act:
            mismatches.append(checkpoint.mismatch(target_name, f"count({tag})", exp, act))
    if not mismatches and write_layer.serialise(reloaded) != write_layer.serialise(expected_root):
        mismatches.append(
            checkpoint.mismatch(
                target_name,
                "serialised_tree",
                "matches revision board",
                "differs from revision board after reload",
            )
        )
    if mismatches:
        raise checkpoint.NotVerified(
            "the saved board reloaded differently from the revision board; the original is untouched",
            mismatches[:_MAX_LISTED],
        )


@checkpoint.reads_before_issue
def propose_apply_revision(pcb_path: str | Path, revision_pcb_path: str | Path) -> dict[str, Any]:
    """Dry run of replacing ``pcb_path`` with ``revision_pcb_path``. Writes nothing."""
    src = Path(pcb_path)
    rev = Path(revision_pcb_path)
    no_token = {"revision_token": None}
    checkpoint.mark_file(rev.resolve())

    if src.suffix.lower() != _PCB_SUFFIX:
        return {"status": "error", **no_token, "reason": f"pcb_path must be a {_PCB_SUFFIX} file, got {src.name}"}
    if rev.suffix.lower() != _PCB_SUFFIX:
        return {
            "status": "error",
            **no_token,
            "reason": f"revision_pcb_path must be a {_PCB_SUFFIX} file, got {rev.name}",
        }
    if src.is_symlink():
        return {"status": "error", **no_token, "reason": f"pcb_path is a symbolic link, which the replace would turn into a file: {src}"}
    if not src.is_file():
        return {"status": "error", **no_token, "reason": f"project board not found: {src}"}
    if not rev.is_file():
        return {"status": "error", **no_token, "reason": f"revision board not found: {rev}"}
    if _same_path(src, rev):
        return {
            "status": "error",
            **no_token,
            "reason": "revision_pcb_path is the same file as pcb_path; nothing to replace",
        }

    if problem := checkpoint.revision_problem(rev, src):
        return {"status": "error", "ok": False, "code": NOT_APPLICABLE, **no_token, "reason": problem}

    src_sha = gate_state._hash_file(src)
    rev_sha = gate_state._hash_file(rev)
    if src_sha is None:
        return {"status": "error", **no_token, "reason": f"project board could not be read: {src}"}
    if rev_sha is None:
        return {"status": "error", **no_token, "reason": f"revision board could not be read: {rev}"}

    if src_sha == rev_sha:
        return {
            "status": "nothing_to_do",
            **no_token,
            "source_pcb": str(src),
            "revision_pcb": str(rev),
            "source_sha256": src_sha,
            "revision_sha256": rev_sha,
            "reason": "the revision board is byte-identical to the project's board",
        }

    try:
        write_layer.load_file(rev)
    except write_layer.WriteLayerError as exc:
        return {"status": "error", "ok": False, "code": exc.code, **no_token, "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001 - unreadable/invalid board file is refused cleanly
        return {"status": "error", "ok": False, **no_token, "reason": f"revision board could not be parsed: {exc}"}

    rev_resolved = rev.resolve()
    try:
        token = _PENDING.issue(
            src,
            {"rev": str(rev_resolved), "source_sha256": src_sha, "revision_sha256": rev_sha},
            extra_files=[rev_resolved],
        )
    except checkpoint.Refused as exc:
        return {"status": "error", **no_token, "reason": str(exc)}

    return {
        "status": "proposed",
        "revision_token": token,
        "source_pcb": str(src),
        "revision_pcb": str(rev_resolved),
        "source_sha256": src_sha,
        "revision_sha256": rev_sha,
        "note": (
            "Dry run: nothing was written. Call confirm_apply_revision(pcb_path, revision_token) "
            "to replace the project's board through the write layer (drift guard, KiCad lock guard, "
            "parse check, and reload self-check). This is not a routing or done claim: only verify_board produces one."
        ),
    }


def _drift_refusal() -> dict[str, Any]:
    return {"status": "error", "ok": False, "code": "drift_detected", "stale": True, "reason": _DRIFT}


def confirm_apply_revision(pcb_path: str | Path, revision_token: str) -> dict[str, Any]:
    """Replace ``pcb_path`` with the revision board named by ``revision_token`` through the write layer."""
    src = Path(pcb_path)
    with write_layer.path_lock([src]):
        entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
        if refused:
            if refused.get("reason") == _DRIFT:
                return {**refused, "ok": False, "code": "drift_detected", "stale": True}
            return refused

        rev = Path(entry["rev"])
        try:
            write_layer.check_project_writable(src)
        except write_layer.WriteLayerError as exc:
            return {**write_layer.lock_refusal_result(exc), "note": _KEPT}

        try:
            rev_bytes = rev.read_bytes()
        except OSError:
            _PENDING.spend(revision_token)
            return _drift_refusal()
        if hashlib.sha256(rev_bytes).hexdigest() != entry["revision_sha256"]:
            _PENDING.spend(revision_token)
            return _drift_refusal()
        problem = "pcb_path is a symbolic link" if src.is_symlink() else checkpoint.revision_problem(rev, src)
        if problem:
            _PENDING.spend(revision_token)
            return {"status": "error", "ok": False, "code": NOT_APPLICABLE, "reason": problem}

        try:
            expected_root = write_layer.parse_string(rev_bytes.decode("utf-8"))
            write_layer.check_file_version(expected_root, rev)
            write_layer.save(
                expected_root,
                src,
                verify=lambda temp: _verify_written(temp, expected_root, src.name),
            )
        except checkpoint.NotVerified as exc:
            return {
                "status": "error",
                "ok": False,
                "code": checkpoint.WRITE_NOT_VERIFIED,
                "reason": exc.reason,
                "mismatches": {"count": len(exc.mismatches), "items": exc.mismatches[:_MAX_LISTED]},
                "note": _KEPT,
            }
        except write_layer.WriteLayerError as exc:
            if ref := write_layer.as_lock_refusal(exc):
                return {**ref, "note": _KEPT}
            return {"status": "incomplete", "ok": False, "code": exc.code, "reason": str(exc), "note": _KEPT}
        except OSError as exc:
            return {"status": "incomplete", "ok": False, "reason": str(exc), "note": _KEPT}

        after_sha = gate_state._hash_file(src)
        _PENDING.spend(revision_token)

    return {
        "status": "applied",
        "ok": True,
        "pcb_path": str(src),
        "revision_pcb": str(rev),
        "source_sha256_before": entry["source_sha256"],
        "revision_sha256": entry["revision_sha256"],
        "board_sha256_after": after_sha,
        "verified": "reloaded from disk after save: tag counts and serialised S-expression match the revision board",
        "note": "This is not a routing or done claim: only verify_board produces one.",
    }
