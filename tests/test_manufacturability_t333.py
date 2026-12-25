"""Issue 333: a `.kicad_dru` silk_clearance rule counts toward silk to pad unless its layer is one KiCad's
silk test never pairs with silk.

KiCad 10.0.7 pcbnew/drc/drc_rule_parser.cpp parseLayer: bare `outer` gives the outer copper, bare `inner`
the inner copper; any other string is a wxString::Matches wildcard (`*`, `?`, whole name, case
sensitive) against every canonical layer name; no match gives Rescue. drc_test_provider_silk_clearance.cpp
Run pairs each silk layer with its side's SilkS, Mask, Adhes, Paste, CrtYd, Fab and outer Cu plus
Edge.Cuts and Margin, and evaluates the rule on that second layer; a pad may carry any of them (an
F.Paste rule flags pads, measured with kicad-cli). Inner copper and user layers are never paired with
silk there, so they never reach silk to pad; the edge provider (UNDEFINED_LAYER) still applies a rule on
any enabled layer to silk to edge, which is why a Dwgs.User rule raised silk_edge_clearance markers.
Dwgs.User counts anyway, conservatively.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof.manufacturing_profiles import board_rules as br
from tests.test_manufacturability_t326_review import _silk_pair


@pytest.mark.parametrize(
    "layer",
    ["inner", "In1.Cu", "In*.Cu", "In?.Cu", "????.Cu", "Cmts.User", "Eco?.User", "User.*", "I*",
     "User.45"],
)
def test_a_silk_rule_on_a_layer_the_silk_test_never_pairs_gives_no_row(layer: str) -> None:
    assert br._dru_canonical("silk_clearance", None, layer) == []


@pytest.mark.parametrize(
    "layer",
    [None, "outer", "F.Cu", "B.Cu", "F.Mask", "B.Mask", "F.Paste", "B.Paste", "F.Adhes", "B.Adhes",
     "F.SilkS", "B.SilkS", "F.CrtYd", "F.Fab", "B.Fab", "Edge.Cuts", "Margin", "F.*", "*", "?.Cu",
     "*.Mask", "*SilkS", "*.Cu", "Dwgs.User", "*.User"],
)
def test_a_silk_rule_that_may_meet_a_pad_lowers_the_value(layer: str | None) -> None:
    assert br._dru_canonical("silk_clearance", None, layer) == ["silk_clearance_mm"]


@pytest.mark.parametrize("layer", ["Top", "MyLayer[1]", "f.cu", "dwgs.user", "cmts.user", "User", "In1"])
def test_a_layer_name_kicad_does_not_know_lowers_the_value(layer: str) -> None:
    # unknown is never pass: it may be a user layer name this reader cannot resolve; a false alarm only
    assert br._dru_canonical("silk_clearance", None, layer) == ["silk_clearance_mm"]


@pytest.mark.parametrize("layer", ["In*.Cu", "Cmts.User"])
def test_end_to_end_a_never_paired_layer_lowers_nothing(tmp_path: Path, layer: str) -> None:
    f = _silk_pair(tmp_path, layer)
    assert (f["verdict"], f["board_value_mm"]) == ("ok", pytest.approx(0.5))


@pytest.mark.parametrize("layer", ["F.Paste", "F.Adhes", "Edge.Cuts"])
def test_end_to_end_a_layer_a_pad_may_carry_lowers_the_value(tmp_path: Path, layer: str) -> None:
    f = _silk_pair(tmp_path, layer)
    assert (f["verdict"], f["board_value_mm"]) == ("below_fab_floor", pytest.approx(0.01))
