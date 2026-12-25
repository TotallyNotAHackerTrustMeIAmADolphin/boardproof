"""propose/confirm_library_pad_sizes (src/boardproof/library_pad_sizes.py; GitHub issue 696)."""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import library_pad_sizes as ps
from boardproof import raw_geometry, write_layer
from tests.test_copper_width import uid
from tests.test_pad_vias import hole
from tests.test_thermal_via_pad import files, project

SMD = '(pad "{n}" smd rect (at {at}) (size {size}) (layers "F.Cu" "F.Mask" "F.Paste") {extra} {uid})'


def smd(number: str, at: str, size: str = "1 1", extra: str = "") -> str:
    return SMD.format(n=number, at=at, size=size, extra=extra, uid=uid())


def tht(number: str, at: str, size: str, drill: str, shape: str = "circle", kind: str = "thru_hole") -> str:
    return f'(pad "{number}" {kind} {shape} (at {at}) (size {size}) (drill {drill}) (layers "*.Cu" "*.Mask") {uid()})'


def propose(pcb: Path, tmp_path: Path, *pads: dict) -> dict:
    return ps.propose_library_pad_sizes(pcb, [{"footprint": "EP", **p} for p in pads], output_dir=tmp_path / "out")


def saved(result: dict) -> list:
    root = write_layer.load(Path(result["output_pcb"]).parent / "lib" / "project_parts.pretty" / "EP.kicad_mod")
    return [n for n in root.children if n.name == "pad"]


def test_size_and_drill_change_and_nothing_else(tmp_path: Path) -> None:
    """Every hole form; the offset of a drill, the other pads and all other files stay."""
    pcb = project(tmp_path, tht("9", "0 0", "1.6 1.6", "0.8"), tht("2", "3 0", "2 1.2", "oval 1 0.6 (offset 0.1 0)", "oval"), hole(6, 0, number="3"))
    before = files(pcb.parent)
    found = propose(pcb, tmp_path, {"pad": "9", "size_mm": 1.8, "drill_mm": 1}, {"pad": "2", "drill_mm": [1.2, 0.7]})
    assert found["status"] == "proposed", found
    round_, oval = sorted(found["pads"], key=lambda r: r["pad"], reverse=True)
    assert (round_["before"]["annular_ring_mm"], round_["after"]["annular_ring_mm"]) == (0.4, 0.4)
    assert (round_["before"]["nearest_pad"]["distance_mm"], round_["after"]["nearest_pad"]["distance_mm"]) == (2.7, 2.6)
    assert round_["after"]["nearest_pad"]["to_pad"] == "1"
    assert oval["after"]["annular_ring_mm"] == {"not_computed": "an oval drill"} and oval["after"]["drill_mm"] == [1.2, 0.7]
    assert oval["after"]["nearest_pad"]["distance_mm"] is None and oval["after"]["nearest_pad"]["not_computed"][0]["reason"] == "a drill offset"
    result = ps.confirm_library_pad_sizes(pcb, found["revision_token"])
    assert result["status"] == "written", result
    old = [write_layer.serialise(n, compact=True) for n in write_layer.load(pcb.parent / "lib/project_parts.pretty/EP.kicad_mod").children if n.name == "pad"]
    new = [write_layer.serialise(n, compact=True) for n in saved(result)]
    assert new[0] == old[0].replace("(size 1.6 1.6)", "(size 1.8 1.8)").replace("(drill 0.8)", "(drill 1)")
    assert new[1] == old[1].replace("(drill oval 1 0.6 ", "(drill oval 1.2 0.7 ") and new[2:] == old[2:]
    after = files(Path(result["output_pcb"]).parent)
    changed = {name for name in before if after.get(name) != before[name]}
    assert changed == {"lib/project_parts.pretty/EP.kicad_mod"} and set(after) == set(before) and files(pcb.parent) == before
    assert ps.confirm_library_pad_sizes(pcb, found["revision_token"])["status"] == "error"  # single use


@pytest.mark.parametrize(("pad", "why"), [
    (tht("9", "0 0", "2 2", "oval 1 0.6", "oval"), "an oval drill"),
    (tht("9", "0 0", "2 2", "1 (offset 0.2 0)"), "a drill offset"),
    ('(pad "9" thru_hole custom (at 0 0) (size 2 2) (drill 1) (layers "*.Cu") (options (clearance outline) (anchor circle)) '
     '(primitives (gr_circle (center 1 0) (end 2 0) (width 0.1) (fill yes))) ' + uid() + ")", "a custom pad"),
    (tht("9", "0 0", "2 2", "1", "roundrect").replace("(layers", "(roundrect_rratio 0.25) (chamfer_ratio 0.2) (chamfer top_left) (layers"), "a chamfered pad"),
    (tht("9", "0 0", "2 2", "1", kind="np_thru_hole"), "no plated hole"),
])  # fmt: skip
def test_a_ring_that_does_not_follow_from_the_numbers_is_named_as_not_computed(tmp_path: Path, pad: str, why: str) -> None:
    root = parse_string(f'(footprint "X" {pad} {smd("1", "-4 0")})')
    assert ps._ring(ps._pads(root)[0]) == {"not_computed": why}
    if why not in ("an oval drill", "no plated hole"):  # those have plain copper
        assert ps._nearest(root, 0)["distance_mm"] is None and ps._nearest(root, 0)["not_computed"]
        assert ps._nearest(root, 1) == {"distance_mm": None, "to_pad": None, "not_computed": [{"pad": "9", "at_mm": [0.0, 0.0], "reason": why}]}


def test_ring_and_distance_of_plain_pads() -> None:
    """Turned, rounded and oval outlines, by hand: a square turned by 45 degrees reaches 0.7071 mm towards its neighbour."""
    root = parse_string(f'(footprint "X" {smd("1", "0 0 45")} {smd("2", "3 0")} {tht("3", "0 5", "1 2", "0.6", "oval")} {smd("4", "0 7.5")} '
                        f'(pad "5" smd rect (at 0.1 0) (size 1 1) (layers "B.Cu") {uid()}))')
    assert ps._nearest(root, 0)["distance_mm"] == pytest.approx(3 - 0.5 - 0.7071, abs=1e-4) and ps._nearest(root, 0)["to_pad"] == "2"
    assert ps._ring(ps._pads(root)[2]) == 0.2
    assert ps._nearest(root, 3) == {"distance_mm": 1.0, "to_pad": "3", "not_computed": []}
    assert ps._nearest(root, 4)["to_pad"] == "3"  # not pad 1, which is on the other side


def test_pads_with_one_number_change_together_only_when_alike(tmp_path: Path) -> None:
    pcb = project(tmp_path, smd("9", "0 0", "4 4"), hole(1, 1), hole(-1, 1))
    found = propose(pcb, tmp_path, {"pad": "9", "drill_mm": 0.2})
    assert found["status"] == "nothing_to_do" and "not alike" in found["refused"][0]["reason"]
    found = propose(pcb, tmp_path, {"pad": "9", "drill_mm": 0.2, "at_mm": [1, 1]})
    result = ps.confirm_library_pad_sizes(pcb, found["revision_token"])
    assert [raw_geometry.drill_atoms(n.find("drill")) for n in saved(result)][1:3] == [[0.2], [0.3]]
    pcb = project(tmp_path / "b", hole(1, 1), hole(-1, 1))
    assert len(propose(pcb, tmp_path / "b", {"pad": "9", "drill_mm": 0.2})["pads"]) == 2


@pytest.mark.parametrize(("pad", "change", "why"), [
    (tht("9", "0 0", "1 1", "0.5"), {"drill_mm": 1}, "leaves no copper"),
    (tht("9", "0 0", "1 1", "0.5"), {"drill_mm": [0.5, 0.6]}, "its drill is round"),
    (tht("9", "0 0", "1 1", "0.5"), {"size_mm": [1, 2]}, "it is a circle"),
    (tht("9", "0 0", "1 1", "0.5"), {"size_mm": 1, "drill_mm": 0.5}, "already"),
    (smd("9", "0 0"), {"drill_mm": 0.5}, "without a hole"),
    ('(pad "9" smd trapezoid (at 0 0) (size 1 1) (rect_delta 0.2 0) (layers "F.Cu") ' + uid() + ")", {"size_mm": 2}, "trapezoid"),
])  # fmt: skip
def test_what_is_refused_changes_nothing(tmp_path: Path, pad: str, change: dict, why: str) -> None:
    pcb = project(tmp_path, pad)
    before = files(tmp_path)
    found = propose(pcb, tmp_path, {"pad": "9", **change})
    assert found["status"] == "nothing_to_do" and why in found["refused"][0]["reason"], found
    assert files(tmp_path) == before


def test_the_placed_copies_of_every_board_in_the_folder(tmp_path: Path) -> None:
    """U1 is stale already (its pad 9 is 4 x 5); a copy taken from the library differs only after the change."""
    pcb = project(tmp_path, smd("9", "0 0", "4 4"))
    lib = write_layer.load(pcb.parent / "lib/project_parts.pretty/EP.kicad_mod")
    other = write_layer.load(pcb)
    copy = parse_string(write_layer.serialise(lib, compact=True))
    copy.children[:] = [c for c in copy.children if c.is_atom or c.name not in ("version", "generator", "generator_version")]
    write_layer.set_string(copy, 0, "PROJECT_PARTS:EP")
    copy.children.insert(2, parse_string("(at 100 80)"))
    write_layer.set_string(next(c for c in copy.children if c.name == "property"), 1, "U7")
    other.append(copy)
    write_layer.save(other, pcb.parent / "second.kicad_pcb")
    found = propose(pcb, tmp_path, {"pad": "9", "size_mm": [4, 4.5]})
    rows = {r["board"]: r for r in found["placed_copies"]["EP"]}
    assert rows["simple_led.kicad_pcb"]["differed_before_too"] == ["U1"]
    assert rows["second.kicad_pcb"]["differ_now"] == ["U7"] and rows["second.kicad_pcb"]["differed_before_too"] == ["U1"]
    assert found["boards_not_in_the_revision"] == ["second.kicad_pcb"]


def test_a_changed_file_and_a_library_behind_a_link_are_refused(tmp_path: Path) -> None:
    pcb = project(tmp_path, smd("9", "0 0", "4 4"))
    found = propose(pcb, tmp_path, {"pad": "9", "size_mm": 3})
    file = pcb.parent / "lib/project_parts.pretty/EP.kicad_mod"
    root = write_layer.load(file)
    root.append(parse_string('(descr "changed")'))
    write_layer.save(root, file)
    assert "changed since" in ps.confirm_library_pad_sizes(pcb, found["revision_token"])["reason"] and not (tmp_path / "out").exists()
    outside = tmp_path / "shared.pretty"
    file.parent.rename(outside)
    file.parent.symlink_to(outside, target_is_directory=True)
    assert "link" in propose(pcb, tmp_path, {"pad": "9", "size_mm": 3})["reason"]
    file.parent.unlink()
    file.parent.mkdir()
    file.symlink_to(outside / "EP.kicad_mod")
    assert "link" in propose(pcb, tmp_path, {"pad": "9", "size_mm": 3})["refused"][0]["reason"]
    assert ps.propose_library_pad_sizes(pcb, [{"footprint": "EP", "pad": "9", "size_mm": 3}], library_dir="../x")["status"] == "error"


@pytest.mark.parametrize("fault", ["another pad", "a property of the pad", "the size", "another node"])
def test_a_write_that_is_not_the_plan_is_caught(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    pcb = project(tmp_path, smd("9", "0 0", "4 4"))
    found = propose(pcb, tmp_path, {"pad": "9", "size_mm": 3})
    save = write_layer.save

    def bad(root, path, **kw):
        if Path(path).name == "EP.kicad_mod":
            pads = [n for n in root.children if n.name == "pad"]
            if fault == "another pad":
                write_layer.set_number(pads[1].find("size"), 0, 0.9)
            elif fault == "the size":
                write_layer.set_number(pads[0].find("size"), 0, 3.1)
            elif fault == "another node":
                root.children.remove(root.find("attr"))
            else:
                pads[0].append(parse_string("(solder_mask_margin 0.1)"))
        return save(root, path, **kw)

    monkeypatch.setattr(ps.write_layer, "save", bad)
    result = ps.confirm_library_pad_sizes(pcb, found["revision_token"])
    assert result["ok"] is False and result["code"] == "write_not_verified" and not (tmp_path / "out").exists()


# --- review 1 ---------------------------------------------------------------------------------------


def test_a_pad_on_any_inner_layer_and_a_hole_without_copper() -> None:
    """B5: In2.Cu is a copper layer like In1.Cu. B6: a hole without copper has no copper distance."""
    root = parse_string(f'(footprint "X" {tht("9", "0 0", "1.6 1.6", "0.8")} (pad "2" smd rect (at 1.5 0) (size 0.4 0.4) (layers "In2.Cu") {uid()}) '
                        f'{smd("1", "-4 0")} {tht("", "0 5", "1.5 1.5", "1.5", kind="np_thru_hole")})')
    assert ps._nearest(root, 0)["distance_mm"] == 0.5 and ps._nearest(root, 0)["to_pad"] == "2"
    assert ps._nearest(root, 1)["distance_mm"] == 0.5
    assert ps._nearest(root, 3) == {"distance_mm": None, "to_pad": None, "not_computed": [{"pad": "", "at_mm": [0.0, 5.0], "reason": "a hole without copper"}]}


def _wide(root) -> None:
    write_layer.set_number(next(n for n in root.children if n.name == "pad").find("size"), 0, 7)


@pytest.mark.parametrize("when", ["before", "after"])
def test_pads_kicad_reads_otherwise_are_refused_or_caught(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str) -> None:
    """B7: the file's text and KiCad's re-save of it must agree, before the change and in the self-check."""
    pcb = project(tmp_path, smd("9", "0 0", "4 4"))
    read = ps._library_as_kicad_reads

    def otherwise(file: Path):
        root = read(file)
        if when == "before" or any(ps._read(n).size_mm == (3.0, 3.0) for n in ps._pads(root)):
            _wide(root)
        return root

    monkeypatch.setattr(ps, "_library_as_kicad_reads", otherwise)
    found = propose(pcb, tmp_path, {"pad": "9", "size_mm": 3})
    if when == "before":
        assert found["status"] == "nothing_to_do" and "KiCad reads its pads differently" in found["refused"][0]["reason"]
        return
    result = ps.confirm_library_pad_sizes(pcb, found["revision_token"])
    assert result["code"] == "write_not_verified" and "KiCad reads them as planned" in str(result["mismatches"])


def test_a_second_board_that_changed_since_the_proposal_refuses(tmp_path: Path) -> None:
    """B7: the project hash does not hold the other boards beside the source, the plan does."""
    pcb = project(tmp_path, smd("9", "0 0", "4 4"))
    found = propose(pcb, tmp_path, {"pad": "9", "size_mm": 3})
    write_layer.save(write_layer.load(pcb), pcb.parent / "second.kicad_pcb")
    assert "changed since" in ps.confirm_library_pad_sizes(pcb, found["revision_token"])["reason"] and not (tmp_path / "out").exists()
