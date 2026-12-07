"""Issue 396: the verify_pass_base fixture gets an honest verify_board PASS (real kicad-cli, about a minute)."""
from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import kicad_cli
from boardproof import verify_board as vb
from tests._fixture_copy import copy_fixture

BASE = Path(__file__).parent / "fixtures" / "verify_pass_base"


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


def test_base_board_passes_the_gate(tmp_path: Path) -> None:
    copy_fixture(BASE, tmp_path / "board")
    pcb = tmp_path / "board" / "verify_pass_base.kicad_pcb"
    pinned = vb.pin_baseline_file(pcb)
    result = vb.verify_board(pcb, parity="not_applicable", parity_reason="fixture", baseline_path=pinned["baseline_path"])
    assert result["verdict"] == "PASS", (result.get("unconnected"), result.get("violations"))
    assert result["stored_fill"]["status"] == "present"
    assert result["stored_fill"]["comparison"]["status"] == "matches"
