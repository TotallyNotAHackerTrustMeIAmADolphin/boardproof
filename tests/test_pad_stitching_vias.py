"""propose/confirm_pad_stitching_vias (GitHub issue 488), with real kicad-cli.

Board: the simple_led fixture of test_testpoint_placement (outline 136..161 x 77.5..97.5) with GND pours and single-pad SMD parts
added through the write layer. Its GND through-hole pads (J1 at 141,88.8 and D1 at 154.7,87.5) are the layer changes it starts with.
"""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import raw_geometry, write_layer
from boardproof import pad_stitching_vias as psv
from tests.test_testpoint_placement import board as plain_board
from tests.test_testpoint_placement import keepout, pour, tp

pytestmark = pytest.mark.usefixtures("empty_kicad_config_module")  # issue 623

BOTH = (pour("GND", "F.Cu"), pour("GND", "B.Cu"))
SPOT = (147.5, 80.0)  # more than 10 mm from both through-hole pads


def board(tmp_path: Path, *extra, four_layers: bool = False, **kw) -> Path:
    """The fixture board with ``extra``; its zones have no stored fill, because the proposal makes KiCad's own on a scratch copy."""
    pcb = plain_board(tmp_path, **kw)
    root = write_layer.load(pcb)
    for n in (2, 1) if four_layers else ():
        root.find("layers").children.insert(1, parse_string(f'({n} "In{n}.Cu" signal)'))
    for text in extra:
        for one in [text] if isinstance(text, str) else text:
            root.append(parse_string(one))
    write_layer.save(root, pcb)
    return pcb


def smd(ref: str, net: str = "GND", at=SPOT, **kw) -> str:
    return tp(ref, net, at, lib="Test:OnePad", **kw)


def propose(pcb: Path, tmp_path: Path, **kw) -> dict:
    return psv.propose_pad_stitching_vias(pcb, output_dir=tmp_path / "out", **kw)


@pytest.mark.parametrize(("tokens", "outer", "inner"), [
    ("(remove_unused_layers)", False, False)])
def test_a_ring_kicad_may_not_flash_is_no_copper(tokens: str, outer: bool, inner: bool) -> None:
    via = parse_string(f'(via (at 1 1) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") {tokens} (net 3))')
    assert (psv._flashed(via, "F.Cu"), psv._flashed(via, "In1.Cu")) == (outer, inner)


@pytest.mark.parametrize("key", ["min_through_hole_diameter"])
def test_a_via_size_below_the_board_minimum_is_named_before_the_confirm(tmp_path: Path, key: str) -> None:
    found = propose(board(tmp_path, *BOTH, smd("U1"), rules={key: 0.9}), tmp_path)
    assert found["status"] == "incomplete" and f"{key} of 0.9" in found["without_via"][0]["reason"]


def test_a_pad_the_measure_cannot_take_is_listed(tmp_path: Path) -> None:
    two = smd("U1").replace('"F.Cu" "F.Mask"', '"F.Cu" "B.Cu" "F.Mask"')
    assert '"B.Cu"' in two
    pcb = board(tmp_path, *BOTH, two, smd("U2", at=(147.55, 95.05), size=0.06))
    rows = {r["pad"]: r["reason"] for r in propose(pcb, tmp_path)["without_via"]}
    assert "more than one layer" in rows["U1.1"] and "grid lies on it" in rows["U2.1"]


def test_a_name_that_matches_nothing_is_never_nothing_to_do(tmp_path: Path) -> None:
    found = propose(board(tmp_path, *BOTH, smd("U1", at=(144.3, 88.8))), tmp_path, pads=["U1", "R9"])
    assert found["status"] == "incomplete" and found["not_found"] == ["R9"] and found["near_a_layer_change"]


def test_a_later_via_can_serve_a_pad_that_got_none(tmp_path: Path) -> None:
    """Vias are allowed in one small window only: its centre is too far for U1 to choose, its edge is near enough to serve U1."""
    walls = [keepout(box, "vias", "B.Cu") for box in ((140, 78, 149.28, 84), (149.97, 78, 156, 84), (149.28, 78, 149.97, 79.6), (149.28, 80.4, 149.97, 84))]
    found = propose(board(tmp_path, *BOTH, smd("U1"), smd("U2", at=(150.8, 80.0)), *walls), tmp_path, max_path_mm=1.9)
    assert [v["for_pad"] for v in found["vias"]] == ["U2.1"], found
    assert [r["pad"] for r in found["served_by_a_planned_via"]] == ["U1.1"] and not found["without_via"]


@pytest.mark.parametrize("bad", [{"pads": "U1"}])
def test_bad_arguments_are_refused(tmp_path: Path, bad: dict) -> None:
    pcb = board(tmp_path, smd("U1"))
    assert propose(pcb, tmp_path, **bad)["status"] == "error"


def test_a_refill_that_fails_is_incomplete(tmp_path: Path) -> None:
    def broken(_pcb):
        raise RuntimeError("kicad-cli is gone")
    found = propose(board(tmp_path, *BOTH, smd("U1")), tmp_path, fill=broken)
    assert found["status"] == "incomplete" and found["revision_token"] is None and "kicad-cli is gone" in found["reason"]


# --------------------------------------------------------------------------- the confirm refuses


@pytest.fixture(scope="module")
def proposed(tmp_path_factory) -> tuple[Path, dict]:
    """One board and its proposal for every refusal: a refused confirm keeps the token."""
    folder = tmp_path_factory.mktemp("proposed")
    pcb = board(folder, *BOTH, smd("U1"))
    return pcb, propose(pcb, folder)


@pytest.mark.parametrize("change", [{"x": 147.9}, {"drill": 0.2}, {"net": "VCC"}], ids=str)
def test_a_via_written_other_than_planned_is_refused(proposed: tuple, monkeypatch: pytest.MonkeyPatch, change: dict) -> None:
    """Without the refill, so that nothing but the written token differs."""
    pcb, found = proposed
    source, real = pcb.read_bytes(), psv._via_node

    def corrupted(via, net, uid):
        node = real(via | {k: v for k, v in change.items() if k != "net"}, net, uid)
        if "net" in change:
            table = raw_geometry.net_table(write_layer.load(pcb))
            node.children[node.children.index(node.find("net"))] = parse_string(f"(net {next(n for n, name in table.items() if name == change['net'])})")
        return node
    monkeypatch.setattr(psv, "_via_node", corrupted)
    done = psv.confirm_pad_stitching_vias(pcb, found["revision_token"], fill=lambda _pcb: None, drc=lambda _pcb: {"violations": [], "unconnected_items": [], "ignored_checks": []})
    assert done["ok"] is False and done["code"] == "write_not_verified" and "1 item(s) do not read back" in done["reason"], done
    assert pcb.read_bytes() == source and not Path(found["output_pcb"]).parent.exists()


def test_only_the_named_checks_may_be_ignored() -> None:
    """Every check of kicad-cli 10.0.9 a via can break refuses when ignored, but for the five the tool text names."""
    can_break = {"annular_width", "clearance", "copper_edge_clearance", "creepage", "drill_out_of_range", "hole_clearance", "hole_to_hole", "holes_co_located", "items_not_allowed",
                 "padstack", "padstack_invalid", "shorting_items", "solder_mask_bridge", "starved_thermal", "too_many_vias", "unconnected_items", "via_dangling", "via_diameter"}
    assert not can_break & psv._MAY_BE_IGNORED
    named = {"connection_width", "copper_sliver", "isolated_copper", "silk_over_copper", "track_not_centered_on_via"}
    assert named <= psv._MAY_BE_IGNORED and all(n in psv.CHECK_SENTENCE for n in named)


def test_the_tools_expose_no_seam() -> None:
    from boardproof.toolsets import routing

    text = inspect.getsource(routing)
    for name in ("propose_pad_stitching_vias", "confirm_pad_stitching_vias"):
        body = text.split(f"def {name}(")[1].split("mcp.add_tool")[0]
        assert "fill=" not in body and "drc=" not in body
