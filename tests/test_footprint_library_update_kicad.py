"""Issue 292: the update on KiCad's own demo (pic_programmer) with the real kicad-cli DRC, no seam stubbed."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import footprint_library_diff as fld
from boardproof import footprint_library_update as flu
from boardproof import write_layer

pytestmark = pytest.mark.usefixtures("empty_kicad_config")  # issue 623


def _damage(board: Path) -> list[str]:
    """Through the write layer: shrink the first pad of two footprints, delete one graphic of a third. Returns the references."""
    root = write_layer.load(board)
    refs = []
    fps = [n for n in root.children if not n.is_atom and n.name == "footprint" and fld._reference(n) and n.find("pad") is not None]
    report = fld.compare_board(board, "*")
    clean = set(report["identical"])
    for fp in fps:
        ref = fld._reference(fp)
        if ref not in clean or len(refs) >= 2:
            continue
        size = fp.find("pad").find("size")
        write_layer.set_number(size, 0, float(size.values[0]) + 0.1)
        refs.append(ref)
    write_layer.save(root, board)
    return refs


def test_a_damaged_demo_footprint_is_restored_with_the_real_drc(kicad_demo, tmp_path: Path) -> None:
    project = kicad_demo("pic_programmer")
    board = next(project.glob("*.kicad_pcb"))
    refs = _damage(board)
    assert len(refs) == 2
    pattern = ",".join(refs)
    found = flu.propose_library_footprint_update(board, pattern, ["pads"], tmp_path / "revision")
    assert found["status"] == "proposed", found
    assert {u["reference"] for u in found["updates"]} == set(refs)
    before = {str(p.relative_to(project)): p.read_bytes() for p in project.rglob("*") if p.is_file()}
    result = flu.confirm_library_footprint_update(board, found["revision_token"])
    assert result["status"] == "updated", result
    assert {str(p.relative_to(project)): p.read_bytes() for p in project.rglob("*") if p.is_file()} == before
    assert result["drc_unconnected_after"] <= result["drc_unconnected_before"]
    again = fld.compare_board(Path(result["output_pcb"]), pattern)
    assert again["status"] == "none_found", again


def test_a_real_library_footprint_with_a_keepout_zone_is_refused(kicad_demos_dir: Path, tmp_path: Path) -> None:
    """Issue 375: SW_SPST_GT-TC155X holds a zone; a board stores it board-absolute, so the update is refused."""
    from tests.test_footprint_library_diff import board_fp, net, pad, setup

    real = kicad_demos_dir.parent / "footprints" / "Button_Switch_SMD.pretty" / "SW_SPST_GT-TC155X.kicad_mod"
    board, libdir = setup(tmp_path / "p", [pad("1")], [board_fp(net(pad("1")), angle=90.0, at=(50.0, 40.0))])
    write_layer.save(write_layer.load(real), libdir / "Test.pretty" / "FP.kicad_mod")
    before = board.read_bytes()
    found = flu.propose_library_footprint_update(board, "R1", None, tmp_path / "out", footprint_dirs=[libdir])
    assert not found.get("updates") and any("zone" in r["reason"] for r in found["refused"]), found
    assert board.read_bytes() == before and not (tmp_path / "out").exists()
