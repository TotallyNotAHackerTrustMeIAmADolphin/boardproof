"""The checks of the board writers on a KiCad 10 board, which is saved without net declarations (issue 226).

kicad_tools' loader synthesises ``(net N "name")`` nodes into the tree of a KiCad 10 board; ``save`` does not write
them. Every write check that compared the reload with the tree in memory counted them and refused the write
(``confirm_board_outline`` failed with ``write_not_verified`` on the pic_programmer demo). The fixtures of the
other tests are older formats and never showed it.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import write_layer

def test_the_schematic_import_confirm_on_a_v10_board_is_the_kicad10_test() -> None:
    """``tests/test_schematic_import.py -k kicad10`` covers the import confirm (it failed with ``write_not_verified``
    before ``saved_tag_counts`` and the pad-name read); this only pins that the test exists."""
    text = Path(__file__).with_name("test_schematic_import.py").read_text(encoding="utf-8")
    assert "def test_kicad10_confirm_writes_a_board_kicad_loads_with_the_new_nets" in text


# --------------------------------------------------------------------------- the self-check on a v10 board


@pytest.mark.parametrize("version,dropped", [(20260207, True)])
def test_only_a_board_of_version_20260206_or_newer_drops_declarations(version: int, dropped: bool) -> None:
    root = parse_string(f'(kicad_pcb (version {version}) (net 1 "A") (footprint "F"))')
    counts = write_layer.saved_tag_counts(root)
    assert (counts["net"] == 0) is dropped and counts["footprint"] == 1
    assert write_layer.drops_net_declarations(root) is dropped
    assert not write_layer.drops_net_declarations(parse_string(f"(kicad_sch (version {version}))"))
