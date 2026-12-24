"""Build ticket 58: the first official batch is chosen by index position, never by date.

``index.jsonl`` is append-only, so line order is the order of events. A clock that steps
back (NTP, VM resume, manual change) between two batches must not let a later passing batch
take the reported slot from an earlier failing one (the anti-cherry-pick rule). An orphan
(manifest, no index line) has no position; when its manifest date is not strictly later
than the first indexed official batch's, it cannot be ordered against it, and the orphan,
a crashed fail, is reported.

Also the two refusal-order gaps build ticket 56's review left open: refusals are numbered
by their position in the whole shared index, and cut at the REPORTED batch's first line.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from boardproof import rung_runner

from test_rung_runner import make_run, project  # noqa: F401

T = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)
DIRTY = lambda: {"commit": "abc", "dirty": True}  # noqa: E731
REFUSE = lambda board: "filled pour"  # noqa: E731


def _kinds(runs):
    return [(json.loads(x)["backend"], json.loads(x)["kind"])
            for x in (runs / "index.jsonl").read_text().splitlines()]


class _Kill(BaseException):
    pass


def _restamp(run_dir, created_utc):
    """Rewrite an orphan's manifest stamp (a JSON test fixture under tmp_path)."""
    manifest = Path(run_dir) / "manifest.json"
    data = json.loads(manifest.read_text())
    data["created_utc"] = created_utc
    manifest.chmod(0o666)
    manifest.write_text(json.dumps(data))


def _orphan(project, tmp_path, monkeypatch, runs, when, **kw):  # noqa: F811
    """A batch killed between its manifest freeze and its started line: an orphan."""
    real_append = rung_runner._append_line

    def append_or_kill(path, value):
        if value.get("kind") == "started":
            raise _Kill
        real_append(path, value)

    before = set((runs / "2" / "krt").glob("*/manifest.json"))
    monkeypatch.setattr(rung_runner, "_append_line", append_or_kill)
    with pytest.raises(_Kill):
        make_run(project, tmp_path, runs_root=runs, now=lambda: when, **kw)
    monkeypatch.setattr(rung_runner, "_append_line", real_append)
    (manifest,) = set((runs / "2" / "krt").glob("*/manifest.json")) - before
    return str(manifest.parent)


# --- orphans: no index line, ordered only when strictly later ------------------------------------


def test_an_unofficial_orphan_never_takes_the_slot(project, tmp_path, monkeypatch):  # noqa: F811
    runs = tmp_path / "runs"
    first, _ = make_run(project, tmp_path, runs_root=runs, now=lambda: T)
    _orphan(project, tmp_path, monkeypatch, runs, T - timedelta(minutes=5), repo_state=DIRTY)
    result = rung_runner.rung_result(runs, 2, "krt")
    assert result["reported"]["run_dir"] == first["run_dir"]
    assert result["reported_chosen_by"] == "index_position"
    assert len(result["unofficial_batches"]) == 1 and result["unofficial_batches"][0]["orphan"] is True


# --- fix round 1 (review of a08353b) ---------------------------------------------------------------


def test_an_unreadable_anchor_date_reports_the_orphan_and_says_why(project, tmp_path, monkeypatch):  # noqa: F811
    # The first indexed official batch's own stamp has no time zone: no orphan can be
    # ordered against it, so the orphan (stamped one minute later) is reported.
    runs = tmp_path / "runs"
    first, _ = make_run(project, tmp_path, runs_root=runs, now=lambda: T.replace(tzinfo=None))
    assert first["unofficial"] is False
    orphan = _orphan(project, tmp_path, monkeypatch, runs, T + timedelta(minutes=1))
    result = rung_runner.rung_result(runs, 2, "krt")
    assert result["reported"]["run_dir"] == orphan
    assert result["reported_chosen_by"] == "anchor_unreadable"
    assert "first indexed official batch's date is unreadable" in result["summary"]
    assert "not strictly later" not in result["summary"]


def test_an_unreadable_anchor_without_orphans_changes_nothing(project, tmp_path):  # noqa: F811
    runs = tmp_path / "runs"
    first, _ = make_run(project, tmp_path, runs_root=runs, now=lambda: T.replace(tzinfo=None))
    result = rung_runner.rung_result(runs, 2, "krt")
    assert result["reported"]["run_dir"] == first["run_dir"]
    assert result["reported_chosen_by"] == "index_position"


# --- fix round 2 (delta review of a233cf5): unreadable stamps on the refusal side -------------------


def test_a_refusal_with_an_unreadable_stamp_counts_before_an_orphan(project, tmp_path, monkeypatch):  # noqa: F811
    # Orphans only: refusals are ordered by date. A refusal whose own stamp has no time zone
    # cannot be ordered against the orphan, so it is shown as before, not hidden.
    runs = tmp_path / "runs"
    _orphan(project, tmp_path, monkeypatch, runs, T)
    make_run(project, tmp_path, runs_root=runs, preflight=REFUSE,
             now=lambda: (T + timedelta(minutes=1)).replace(tzinfo=None))
    result = rung_runner.rung_result(runs, 2, "krt")
    assert result["refusals_ordered_by"] == "date_orphan_fallback"
    assert result["refusals_before_first_scored_batch"] == 1


def test_an_unreadable_refusal_after_the_displaced_batch_counts_before_the_orphan(
        project, tmp_path, monkeypatch):  # noqa: F811
    # The orphan displaces an indexed official batch; the refusal comes after that batch's
    # line (not before it by position) and its stamp is unreadable: counted by the date half.
    runs = tmp_path / "runs"
    make_run(project, tmp_path, runs_root=runs, now=lambda: T)
    orphan = _orphan(project, tmp_path, monkeypatch, runs, T)
    make_run(project, tmp_path, runs_root=runs, preflight=REFUSE,
             now=lambda: (T + timedelta(minutes=1)).replace(tzinfo=None))
    assert [k for _, k in _kinds(runs)] == ["started", "batch", "refused"]
    result = rung_runner.rung_result(runs, 2, "krt")
    assert result["reported"]["run_dir"] == orphan
    assert result["refusals_ordered_by"] == "index_position_or_date_orphan"
    assert result["refusals_before_first_scored_batch"] == 1


def test_an_orphan_with_an_unreadable_stamp_counts_every_refusal_before_it(
        project, tmp_path, monkeypatch):  # noqa: F811
    # Orphans only, and the orphan's own stamp is unreadable: no refusal can be ordered
    # after it, so the (later stamped) refusal is shown as before.
    runs = tmp_path / "runs"
    orphan = _orphan(project, tmp_path, monkeypatch, runs, T)
    _restamp(orphan, "not a date")
    make_run(project, tmp_path, runs_root=runs, preflight=REFUSE, now=lambda: T + timedelta(minutes=1))
    result = rung_runner.rung_result(runs, 2, "krt")
    assert result["reported"]["run_dir"] == orphan
    assert result["refusals_ordered_by"] == "date_orphan_fallback"
    assert result["refusals_before_first_scored_batch"] == 1
