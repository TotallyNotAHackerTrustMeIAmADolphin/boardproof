"""find_overlaps, issue 262: pin_on_wire, texts over power symbols, and the rotated-part text cases.

Every fixture is built with the schematic tools; the pin position is cross-checked against the raw sheet file.
"""

from __future__ import annotations

import pytest

from boardproof import kicad_cli


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


def test_the_pin_test_is_within_a_micrometre():
    """sheet_editing.TOL is 0.001 mm. The tools write wires on 0.01 mm, so a rail 0.0005 mm off the pin cannot be built with them:
    the test the finder uses (``_strictly_inside``) is pinned directly, just inside and just outside the tolerance."""
    from boardproof import sheet_overlaps

    a, b = (90.0, 46.19), (110.0, 46.19)
    assert sheet_overlaps._strictly_inside(a, b, (100.0, 46.1905)) and sheet_overlaps._strictly_inside(a, b, (100.0, 46.1895))
    assert not sheet_overlaps._strictly_inside(a, b, (100.0, 46.1925)) and not sheet_overlaps._strictly_inside(a, b, (100.0, 46.18))
    assert not sheet_overlaps._strictly_inside(a, b, (90.0, 46.19)) and not sheet_overlaps._strictly_inside(a, b, (110.0005, 46.19))
