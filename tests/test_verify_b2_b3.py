"""Issue 398: the B2 (clearance) and B3 (short) fixtures FAIL verify_board with VCC and GND named (real kicad-cli)."""
from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import kicad_cli
from boardproof import verify_board as vb
from tests._fixture_copy import copy_fixture

HERE = Path(__file__).parent / "fixtures" / "verify_b2_b3"


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.mark.parametrize(("name", "kind"), [("b2_clearance", "clearance"), ("b3_short", "shorting_items")])
def test_fault_fixture_fails_with_both_nets(tmp_path: Path, name: str, kind: str) -> None:
    copy_fixture(HERE, tmp_path / "board")
    pcb = tmp_path / "board" / f"{name}.kicad_pcb"
    pinned = vb.pin_baseline_file(pcb)
    result = vb.verify_board(pcb, parity="not_applicable", parity_reason="fixture", baseline_path=pinned["baseline_path"])
    assert result["verdict"] == "FAIL"
    hits = [v for v in result["violations"] if v["type"] == kind]
    assert hits, result["violations"]
    text = " ".join(i["description"] for v in hits for i in v["items"])
    assert "[VCC]" in text and "[GND]" in text
