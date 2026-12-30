"""The one reader of a via's tenting (src/boardproof/via_tenting.py; GitHub issue 779).

What each form means is KiCad's, not this file's: ``test_the_reader_says_what_kicad_plots`` puts a via per form on a
board, one board per setup, and compares the reader with kicad-cli's F.Mask and B.Mask plot.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from shapely.geometry import Point
from tests.test_alignment_offsets import _uuid, board

from boardproof import gerber_openings, via_tenting, write_layer

VIA_FORMS = [
    "", "(tenting)", "(tenting none)", "(tenting front)", "(tenting back)", "(tenting back front)", "(tenting front none)",
    "(tenting none front)", "(tenting front front)", "(tenting (front yes))", "(tenting (front no))", "(tenting (front none))",
    "(tenting (back yes))", "(tenting (back no))", "(tenting (back no) (front yes))", "(tenting (front yes) (front no))",
    "(tenting (front no) (front yes))", "(tenting (front no) (front none))", "(tenting (front no)) (tenting (back no))",
    "(tenting (front no) (back no)) (tenting none)",
]
SETUPS = [
    "",  # KiCad tents
    "(tenting)",  # KiCad does not
    "(tenting (front yes))",  # the side that is not named is open
    "(tenting none front) (pcbplotparams (viasonmask no))",  # the later of the two counts
    "(tenting front back) (pcbplotparams (viasonmask yes))",
    "(pcbplotparams (viasonmask false)) (tenting back)",
]


def _with_setup(root, setup: str):
    old = next((c for c in root.children if c.name == "setup"), None)
    if old is not None:
        root.remove(old)
    root.append(parse_string(f"(setup {setup})"))
    return root


@pytest.mark.parametrize("setup", SETUPS)
def test_the_reader_says_what_kicad_plots(tmp_path: Path, setup: str) -> None:
    vias = [f'(via (at {20 + 3 * i} 150) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") {form} (net 1) {_uuid()})' for i, form in enumerate(VIA_FORMS)]
    pcb = board(tmp_path, *vias)
    write_layer.save(_with_setup(write_layer.load(pcb), setup), pcb)
    plot = gerber_openings.read_openings(pcb, ("F.Mask", "B.Mask"))
    root = write_layer.load(pcb)
    tenting = via_tenting.board_tenting(root)
    nodes = [c for c in root.children if c.name == "via"]
    assert len(nodes) == len(VIA_FORMS)
    for i, node in enumerate(nodes):
        for side, layer in (("front", "F.Mask"), ("back", "B.Mask")):
            covered = not plot[layer].contains(Point(20 + 3 * i, 150))
            assert via_tenting.covers(node, tenting, side) == (covered, None), (setup, VIA_FORMS[i], side)


@pytest.mark.parametrize("form", [
    "(tenting (front))", "(tenting (front maybe))", "(tenting (front yes no))", "(tenting yes)", "(tenting front (back no))",
    "(tenting (inner no))", "(tenting (front maybe)) (tenting front)", '(tenting "front" "back")', '(tenting (front "yes"))',
])
def test_an_unknown_form_on_a_via_counts_as_open_and_is_named(form: str) -> None:
    covered, reason = via_tenting.covers(parse_string(f"(via {form})"), via_tenting.board_tenting(parse_string("(kicad_pcb)")), "front")
    assert not covered and "via" in reason and "(tenting" in reason


@pytest.mark.parametrize("setups", [
    "(setup (tenting side))", "(setup (pcbplotparams (viasonmask maybe)))", "(setup (pcbplotparams (viasonmask)))",
    "(setup (tenting front)) (setup (tenting back))", '(setup (tenting "front" "back"))', '(setup (pcbplotparams (viasonmask "no")))',
])
def test_an_unknown_board_setup_counts_as_open_unless_the_via_says_itself(setups: str) -> None:
    tenting = via_tenting.board_tenting(parse_string(f"(kicad_pcb {setups})"))
    covered, reason = via_tenting.covers(parse_string("(via)"), tenting, "front")
    assert not covered and "board setup" in reason
    assert via_tenting.covers(parse_string("(via (tenting (front yes)))"), tenting, "front") == (True, None)
    assert via_tenting.covers(parse_string("(via (tenting (front no)))"), tenting, "front") == (False, None)
