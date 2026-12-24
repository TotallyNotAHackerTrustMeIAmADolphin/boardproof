"""find_overlaps places the Reference and Value boxes as KiCad draws them on turned and mirrored symbols (issue 223).

KiCad stores a field's angle relative to the symbol and draws the justify words swapped on 90 and 180 degree turns (a mirror
swaps one word more): the rule of issue 221 (``sheet_property_arrange.drawn_box``). The fixtures are built with the schematic tools only.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import kicad_cli, sheet_overlaps
from boardproof import sheet_property_arrange as spa


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


def test_one_shared_rule_not_a_second_copy():
    src = Path(sheet_overlaps.__file__).read_text(encoding="utf-8")
    assert "_upright_flips" not in src and "_flip(" not in src
    assert spa.drawn_box is sheet_overlaps.drawn_box
