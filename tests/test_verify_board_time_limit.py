"""Issue 362: a bounded caller-set per-run time limit, echoed, that the refill follows too."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import kicad_cli
from boardproof import verify_board as gate
from tests._fixture_copy import copy_fixture
from tests._skill_texts import whole

OBSTACLE = Path(__file__).parent / "fixtures" / "zone_obstacle"
_CLEAN = {"violations": [], "unconnected_items": [], "schematic_parity": [], "ignored_checks": []}


@pytest.mark.parametrize(
    ("requested", "used", "noted"),
    [(None, 900, False), (900, 900, False), (2000, 2000, False), (3600, 3600, False),
     (10, 900, True), (5000, 3600, True), (float("nan"), 900, True)],
)
def test_the_limit_is_bounded_and_a_clamp_is_noted(requested, used, noted) -> None:
    limit, note = gate.time_limit(requested)
    assert limit == used
    assert (note is not None) == noted


def _board(tmp_path: Path) -> Path:
    copy_fixture(OBSTACLE, tmp_path / "board")
    return next((tmp_path / "board").glob("*.kicad_pcb"))


def test_every_kicad_cli_run_and_the_refill_get_the_callers_limit(tmp_path: Path, monkeypatch) -> None:
    seen: list[tuple[str, float | None]] = []

    def fake_report(subcommand, input_path, *, extra_args=(), timeout=None, **_kw):
        seen.append(("refill" if "--save-board" in extra_args else "drc", timeout))
        return dict(_CLEAN)

    monkeypatch.setattr(kicad_cli, "_run_report", fake_report)
    result = gate.verify_board(_board(tmp_path), parity="not_applicable", parity_reason="fixture",
                               time_limit_s=5000)
    assert {kind for kind, _ in seen} == {"refill", "drc"}
    assert all(limit == 3600 for _, limit in seen), seen
    assert result["progress"]["time_limit_s"] == 3600
    assert any("clamped to 3600" in note for note in result["notes"])
    # wall time of every run, the refill included, next to the limit
    kinds = [run["kind"] for run in result["progress"]["runs"]]
    assert "refill to compare the stored fill" in kinds and kinds.count("DRC with zone refill") == gate.GATE_RUNS - 1  # issue 403: the refill is run 1
    assert all(isinstance(run["seconds"], float) for run in result["progress"]["runs"])


def test_the_limit_changes_no_verdict(tmp_path: Path) -> None:
    def drc(path, **_kw):
        return dict(_CLEAN)

    def grade(limit):
        out = gate.verify_board(_board(tmp_path / str(limit)), parity="not_applicable", parity_reason="fixture",
                                drc=drc, time_limit_s=limit)
        return {k: out[k] for k in ("verdict", "incomplete_reasons", "violations", "unconnected")}

    assert grade(None) == grade(3600)


def test_the_parity_netlist_export_and_sheet_upgrades_get_the_callers_limit(kicad_demo, monkeypatch) -> None:
    real_run, seen = kicad_cli._run, []

    def recording_run(args, timeout=None):
        seen.append((tuple(args[:3]), timeout))
        return real_run(args, timeout)

    monkeypatch.setattr(kicad_cli, "_run", recording_run)
    pcb = kicad_demo("complex_hierarchy") / "complex_hierarchy.kicad_pcb"
    gate.verify_board(pcb, parity="required", drc=lambda *_a, **_kw: dict(_CLEAN), time_limit_s=5000)
    kinds = {args for args, _ in seen}
    assert ("sch", "export", "netlist") in kinds and ("sch", "upgrade", "--force") in kinds, kinds
    assert all(limit == 3600 for _, limit in seen), seen


def test_tool_text_and_skill_state_the_measured_run_times():
    """Issue 373: callers pick time_limit_s from measured figures, in the tool text and the skill."""
    root = Path(__file__).parent.parent
    for text in ((root / "src" / "boardproof" / "server.py").read_text(encoding="utf-8"),
                 (root / ".claude" / "skills" / "kicad-verification" / "reading-the-gate.md").read_text(encoding="utf-8")):
        flat = " ".join(text.split())
        assert "2.6 MB" in flat and "632, 834, 445 and 277 s" in flat and "2400" in flat


def test_measured_run_times_are_not_extrapolated_to_larger_boards():
    """Issue 373 review: the figures are one board's measurement, not advice for larger boards."""
    root = Path(__file__).parent.parent
    for text in ((root / "src" / "boardproof" / "server.py").read_text(encoding="utf-8"),
                 (root / ".claude" / "skills" / "kicad-verification" / "reading-the-gate.md").read_text(encoding="utf-8")):
        flat = " ".join(text.split())
        assert "or larger" not in flat and "or larger" not in whole("kicad-verification")
