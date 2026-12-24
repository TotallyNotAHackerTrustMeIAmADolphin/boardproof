"""GitHub issue 348: the opt-in footprint swap of the schematic import (``replace_footprints``).

A symbol whose Footprint field names another library id than the board has gets the new library
footprint at the old raw (at ...) and side; reference, uuid, path and fields stay; pad nets come
from the kicad-cli netlist. Built on the rung-1 project (R1 is an R_0603 on the board)."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import write_layer
from boardproof import schematic_import as si
from tests._fixture_copy import copy_fixture
from tests.test_schematic_import import NAME, RUNG1, _edit_sch, _first_revision, _kicad_cli_available, _symbol_with_ref

pytestmark = [pytest.mark.skipif(not _kicad_cli_available(), reason="kicad-cli not installed"), pytest.mark.usefixtures("empty_kicad_config")]

def _set_footprint(ref: str, lib_id: str):
    def edit(root) -> None:
        sym = _symbol_with_ref(root, ref)
        prop = next(p for p in sym.children if p.name == "property" and str(p.values[0]) == "Footprint")
        write_layer.set_string(prop, 1, lib_id)

    return edit


def _fp(pcb: Path, ref: str):
    found = [n for n in write_layer.load(pcb).children if n.name == "footprint" and si._reference_of(n) == ref]
    assert len(found) == 1
    return found[0]


def _raw(fp, name: str) -> list:
    nodes = [c for c in fp.children if not c.is_atom and c.name == name]  # the footprint's own, not a pad's
    assert len(nodes) <= 1, name
    return [str(v) for v in nodes[0].values] if nodes else None


@pytest.fixture()
def rev(tmp_path: Path) -> Path:
    copy_fixture(RUNG1 / "project", tmp_path / "proj")
    pcb = tmp_path / "proj" / f"{NAME}.kicad_pcb"
    return _first_revision(pcb, tmp_path) / pcb.name


def _swap(rev: Path, tmp_path: Path, **kw) -> tuple[dict, dict | None]:
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "out2", **kw)
    if proposal["status"] != "proposed":
        return proposal, None
    return proposal, si.confirm_schematic_import(rev, proposal["revision_token"])


# --- review of 348 at 64ca8b0: one test per guard -------------------------------------------------


# --- issue 433: align -------------------------------------------------------------------------
HEADER = "Connector_PinHeader_2.54mm:PinHeader_1x02_P2.54mm_Vertical"  # origin at pad 1; the 0603's is the body centre


def _crtyd_centre(pcb: Path, ref: str) -> tuple[float, float]:
    from boardproof import raw_geometry

    fp = _fp(pcb, ref)
    x, y, a = raw_geometry.at_of(fp, "fp")
    return raw_geometry.place((x, y), a, si._anchor(fp, "courtyard"))


def _swapped_copy(rev: Path, tmp_path: Path, align: str) -> tuple[dict, Path]:
    """The proposal, and the swap applied by the confirm's own writer on a copy (the header may fail the DRC)."""
    import shutil

    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "out2", replace_footprints=True, align=align)
    assert proposal["status"] == "proposed", proposal
    plan = si._plan(rev, rev.with_suffix(".kicad_sch"), None, 5, 10.0, None, None, replace_footprints=True, align=align)
    out = tmp_path / f"{align}.kicad_pcb"
    shutil.copy(rev, out)
    si._swap_all(out, plan["swaps"])
    return proposal, out


@pytest.mark.parametrize("align,anchor", [("courtyard", _crtyd_centre)])
def test_align_keeps_the_anchor_where_it_was(rev: Path, tmp_path: Path, align, anchor) -> None:
    before = anchor(rev, "R1")
    _edit_sch(rev.parent, _set_footprint("R1", HEADER))
    proposal, out = _swapped_copy(rev, tmp_path, align)
    (row,) = proposal["footprints_replaced"]
    assert row["align"] == align and row["offset"] != [0.0, 0.0], row
    after = anchor(out, "R1")
    assert after == pytest.approx(before, abs=1e-5), (before, after)
    old_at = [float(v) for v in _raw(_fp(rev, "R1"), "at")]
    new_at = [float(v) for v in _raw(_fp(out, "R1"), "at")]
    assert new_at[0] - old_at[0] == pytest.approx(row["offset"][0]) and new_at[1] - old_at[1] == pytest.approx(row["offset"][1])
    assert new_at[2:] == old_at[2:]  # the orientation is kept


def test_an_npth_numbered_1_is_no_pad_1() -> None:
    lib = write_layer.load(si.Resolver(Path("."), None).resolve(HEADER)[0])
    pad1 = next(p for p in lib.children if p.name == "pad" and str(p.values[0]) == "1")
    write_layer.set_symbol(pad1, 1, "np_thru_hole")
    with pytest.raises(si.RawGeometryError, match="0 copper pads numbered 1"):
        si._anchor(lib, "pad1")


def test_a_footprint_without_courtyard_has_no_courtyard_anchor() -> None:
    lib = write_layer.load(si.Resolver(Path("."), None).resolve(HEADER)[0])
    lib.children[:] = [c for c in lib.children if c.is_atom or c.find("layer") is None
                       or str(c.find("layer").values[0]) != "F.CrtYd"]
    with pytest.raises(si.RawGeometryError, match="no courtyard"):
        si._anchor(lib, "courtyard")
