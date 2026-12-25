"""The fill confirm_zone_refill stores is read by KiCad as the filler computed it, in every file form (issue 572).

KiCad 10.0.9 inflates a stored fill by ``min_thickness / 2`` when it loads a file older than version 20250210 whose
zone lacks ``(filled_areas_thickness no)``. All fills, reads and clearances here come from the real kicad-cli.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import kicad_cli, write_layer
from boardproof import verify_board as gate
from boardproof import zone_refill as zr
from tests._fixture_copy import copy_fixture
from tests.test_zone_outline_edit import LEFT, RIGHT, VCC, A, B, _board, _zone

NO, YES = "(filled_areas_thickness no)", "(filled_areas_thickness yes)"


def _old(tmp_path: Path, token: str = "", *, version: int | None = None, **kw) -> Path:
    pcb = _board(tmp_path, _zone(A, LEFT, extra=token), _zone(B, RIGHT, VCC), **kw)
    if version is not None:
        root = write_layer.load(pcb)
        write_layer.set_number(root.find("version"), 0, version)
        write_layer.save(root, pcb)
    return pcb


def _rings(pcb: Path) -> dict[str, list]:
    """``{zone uuid: [(layer, points)]}`` of the raw filled_polygon tokens."""
    return {uid: [(str(f.find("layer").values[0]), [(float(p.values[0]), float(p.values[1])) for p in f.find("pts").find_all("xy")])
                  for f in zone.find_all("filled_polygon")]
            for uid, zone in gate._zone_nodes(write_layer.load(pcb)).items()}


def _scratch(pcb: Path, tmp_path: Path, name: str) -> Path:
    copy_fixture(pcb.parent, tmp_path / name)
    return tmp_path / name / pcb.name


def _read_by_kicad(pcb: Path, tmp_path: Path) -> dict[str, list]:
    copy = _scratch(pcb, tmp_path, "read")
    kicad_cli.upgrade_board(copy)  # loads and saves, no refill
    return _rings(copy)


def _computed(pcb: Path, tmp_path: Path) -> dict[str, list]:
    copy = _scratch(pcb, tmp_path, "computed")
    kicad_cli.refill_and_save(copy)
    return _rings(copy)


def _tokens(pcb: Path) -> dict[str, list[str]]:
    return {uid: [str(v) for t in zone.find_all("filled_areas_thickness") for v in t.values]
            for uid, zone in gate._zone_nodes(write_layer.load(pcb)).items()}


def _errors(pcb: Path) -> list[dict]:
    return [v for v in kicad_cli.run_drc(pcb)["violations"] if v["severity"] == "error"]


def _confirm(pcb: Path, tmp_path: Path, **kw) -> dict:
    proposal = zr.propose_zone_refill(pcb, output_dir=tmp_path / "out")
    assert proposal["status"] == "proposed", proposal
    return zr.confirm_zone_refill(pcb, proposal["revision_token"], **kw)


@pytest.mark.parametrize(("token", "kw", "written"), [
    (YES, {}, "no"),
], ids=["old-yes"])
def test_kicad_reads_the_stored_fill_as_the_filler_computed_it(tmp_path: Path, token: str, kw: dict, written: str | None) -> None:
    pcb = _old(tmp_path, token, **kw)
    computed, before = _computed(pcb, tmp_path), pcb.read_bytes()
    assert set(computed) == {A, B} and all(computed.values())
    done = _confirm(pcb, tmp_path)
    assert done["status"] == "refilled", done
    out = Path(done["output_pcb"])
    assert _read_by_kicad(out, tmp_path) == computed
    assert _errors(out) == []  # before the fix: 0.1755 mm to a pad at a zone clearance of 0.3 mm
    assert _tokens(out) == {A: [written] if written else [], B: [written] if written else []}
    assert pcb.read_bytes() == before


def test_a_fill_kicad_reads_differently_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the token the points in the file equal a fresh refill, so only KiCad's own reading shows the difference."""
    pcb = _old(tmp_path)
    before = pcb.read_bytes()
    monkeypatch.setattr(zr, "_mark_fill_form", lambda _root: None)
    done = _confirm(pcb, tmp_path)
    assert done["ok"] is False and done["code"] == "write_not_verified", done
    assert "KiCad reads" in done["reason"] and A in str(done["mismatches"]) and B in str(done["mismatches"])
    assert "matches" not in str(done.get("stored_fill_comparison"))
    assert not (tmp_path / "out").exists() and pcb.read_bytes() == before


@pytest.mark.parametrize("fault", ["fails", "loses a zone", "moves a point", "another layer"])
def test_a_reading_that_fails_or_differs_is_never_verified(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    pcb = _old(tmp_path, kicad10=True)
    real = kicad_cli.upgrade_board

    def faulty(copy: Path, timeout: float | None = None) -> None:
        if fault == "fails":
            raise kicad_cli.KicadCliError("kicad-cli pcb upgrade exited 3")
        real(copy, timeout)
        root = write_layer.load(copy)
        zone = gate._zone_nodes(root)[A]
        if fault == "loses a zone":
            root.children[:] = [c for c in root.children if c is not zone]
        elif fault == "moves a point":
            xy = zone.find("filled_polygon").find("pts").find("xy")
            write_layer.set_number(xy, 0, float(xy.values[0]) + 0.0001)
        else:
            zone.find("filled_polygon").find("layer").children[:] = [write_layer.string("F.Cu")]
        write_layer.save(root, copy)

    monkeypatch.setattr(kicad_cli, "upgrade_board", faulty)
    done = _confirm(pcb, tmp_path)
    assert done["ok"] is False and done["code"] == "write_not_verified", done
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(("text", "want"), [
    ('(kicad_pcb (footprint "x" (version 20260206)) {})', ["no"]),
], ids=["only-a-footprints-version"])
def test_which_file_forms_are_marked(text: str, want: list[str]) -> None:
    root = parse_string(text.format(_zone(A, LEFT)))
    zr._mark_fill_form(root)
    assert [str(t.values[0]) for t in gate._zone_nodes(root)[A].find_all("filled_areas_thickness")] == want
