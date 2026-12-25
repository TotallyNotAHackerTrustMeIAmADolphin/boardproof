"""Issue 399: confirm_schematic_import takes time_limit_s for its kicad-cli DRC runs (as verify_board, issue 362)."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import kicad_cli
from boardproof import schematic_import as si
from tests._fixture_copy import copy_fixture
from tests.test_schematic_import import NAME, RUNG1, _kicad_cli_available

pytestmark = pytest.mark.skipif(not _kicad_cli_available(), reason="kicad-cli not installed")


@pytest.fixture()
def pcb(tmp_path: Path) -> Path:
    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    return tmp_path / "proj" / f"{NAME}.kicad_pcb"


def _confirm(pcb: Path, out: Path, monkeypatch: pytest.MonkeyPatch, limit: float | None) -> tuple[dict, list]:
    seen: list = []
    real = kicad_cli.run_drc

    def spy(path, **kw):
        seen.append(kw.get("timeout"))
        return real(path, **kw)

    monkeypatch.setattr(kicad_cli, "run_drc", spy)
    proposal = si.propose_schematic_import(pcb, output_dir=out)
    assert proposal["status"] == "proposed", proposal
    return si.confirm_schematic_import(pcb, proposal["revision_token"], time_limit_s=limit), seen


def test_passed_limit_reaches_every_drc_run(pcb: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result, seen = _confirm(pcb, tmp_path / "out", monkeypatch, 2400)
    assert result["status"] == "imported", result
    assert seen and all(t == 2400 for t in seen), seen
    assert "notes" not in result


def test_limit_outside_range_is_clamped_with_a_note(pcb: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result, seen = _confirm(pcb, tmp_path / "out", monkeypatch, 99999)
    assert result["status"] == "imported", result
    assert seen and all(t == kicad_cli.MAX_TIMEOUT_SECONDS for t in seen), seen
    assert any("clamped" in n for n in result["notes"]), result
