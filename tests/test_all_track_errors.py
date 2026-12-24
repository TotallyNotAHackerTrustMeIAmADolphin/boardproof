"""Issue 330: every DRC run of verify_board and pcb_run_drc passes --all-track-errors.

Without it kicad-cli reports only the first error on each track, which hid a short in one
research run (docs/research-drc-net-tie-false-alarms.md, S8).
"""

from __future__ import annotations

from pathlib import Path

from boardproof import kicad_cli
from boardproof import verify_board as gate
from tests._fixture_copy import copy_fixture

OBSTACLE = Path(__file__).parent / "fixtures" / "zone_obstacle"
_CLEAN = {"violations": [], "unconnected_items": [], "schematic_parity": [], "ignored_checks": []}


def _board(tmp_path: Path) -> Path:
    copy_fixture(OBSTACLE, tmp_path / "board")
    return next((tmp_path / "board").glob("*.kicad_pcb"))


def _record(monkeypatch) -> list[tuple]:
    seen: list[tuple] = []

    def fake_report(subcommand, input_path, *, extra_args=(), **_kw):
        seen.append(tuple(extra_args))
        return dict(_CLEAN)

    monkeypatch.setattr(kicad_cli, "_run_report", fake_report)
    return seen


def test_run_drc_passes_the_flag_by_default(monkeypatch) -> None:
    seen = _record(monkeypatch)
    kicad_cli.run_drc("x.kicad_pcb")
    assert "--all-track-errors" in seen[0]


def test_snapshot_rules_skips_the_flag(tmp_path: Path, monkeypatch) -> None:
    # it reads only ignored_checks, a rule setting; the flag would only cost time (issue 363)
    seen = _record(monkeypatch)
    gate.snapshot_rules(_board(tmp_path))
    assert seen and "--all-track-errors" not in seen[0]
