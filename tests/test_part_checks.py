"""``propose_adopt_parts`` with expected dimensions and a model check (issue 482).

Footprints are built through ``kicad_tools``' object model; the 3D models are VRML text written by the test and one
STEP file made by ``kicad-cli pcb export step`` (neither is a KiCad file). The model reader is the real
``kicad-cli pcb export vrml``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from kicad_tools.schema import PCB
from kicad_tools.sexp import SExp

from boardproof import part_checks, write_layer
from tests.test_part_adoption import _part_assets, _propose, needs_cli


@pytest.fixture
def project(tmp_path: Path) -> Path:
    path = tmp_path / "proj" / "checks.kicad_pcb"
    path.parent.mkdir()
    write_layer.save_pcb(PCB.create(width=40.0, height=30.0, title="checks"), path)
    return path


def _pad(number: str, x: float, y: float, size=(1.0, 0.6), *, kind="smd", shape="rect", angle=0, drill=None) -> SExp:
    pad = SExp.list(
        "pad", write_layer.string(number), write_layer.symbol(kind), write_layer.symbol(shape),
        SExp.list("at", x, y, angle), SExp.list("size", *size),
    )  # fmt: skip
    if drill is not None:
        atoms = [write_layer.symbol(drill[0]), *drill[1:]] if isinstance(drill[0], str) else list(drill)
        pad.append(SExp.list("drill", *atoms))
    pad.append(SExp.list("layers", write_layer.string("*.Cu" if kind != "smd" else "F.Cu")))
    return pad


def _pad_on(number: str, x: float, y: float, layer: str) -> SExp:
    pad = _pad(number, x, y)
    pad.remove(pad.children[-1])
    pad.append(SExp.list("layers", write_layer.string(layer)))
    return pad


def _footprint(*pads: SExp) -> SExp:
    return SExp.list("footprint", write_layer.string("X"), SExp.list("layer", write_layer.string("F.Cu")), *pads)


def _figures(footprint: SExp, **expected) -> dict:
    return {f["figure"]: f for f in part_checks.check_dimensions(footprint, expected)["figures"]}


def _sop4(spacing: float) -> SExp:
    """Four pads as on the relay of the field report: 1 and 2 on the left, 3 and 4 on the right."""
    half = spacing / 2
    return _footprint(
        *(_pad(n, x, y, (2.0, 0.9)) for n, x, y in (("1", -half, -1.27), ("2", -half, 1.27), ("3", half, 1.27), ("4", half, -1.27)))
    )


def test_the_relay_pads_that_stand_7_mm_apart_are_a_mismatch_against_6() -> None:
    found = _figures(_sop4(7.0), pitch_mm=2.54, row_spacing_mm=6.0, pad_size_mm=[2.0, 0.9])
    assert (found["row_spacing_mm"]["result"], found["row_spacing_mm"]["measured"]) == ("mismatch", 7.0)
    assert (found["pitch_mm"]["result"], found["pitch_mm"]["measured"]) == ("match", 2.54)
    assert found["pad_size_mm"]["result"] == "match"


def test_the_fuse_holder_pitch_and_drill_are_a_mismatch() -> None:
    footprint = _footprint(*(_pad(n, x, 0, (3, 3), kind="thru_hole", shape="circle", drill=(1.8,)) for n, x in (("1", 0), ("2", 22.64))))
    found = _figures(footprint, pitch_mm=22.5, drill_mm=1.6)
    assert (found["pitch_mm"]["result"], found["pitch_mm"]["measured"]) == ("mismatch", 22.64)
    assert (found["drill_mm"]["result"], found["drill_mm"]["measured"]) == ("mismatch", 1.8)
    assert _figures(footprint, pitch_mm=22.72)["pitch_mm"]["result"] == "mismatch"
    assert part_checks.check_dimensions(footprint, {"pitch_mm": 22.6, "tolerance_mm": 0.03})["result"] == "mismatch"
    assert part_checks.check_dimensions(footprint, {"pitch_mm": 22.6, "tolerance_mm": 0.1})["result"] == "match"


def test_a_two_row_footprint_of_eight_pads() -> None:
    pads = [_pad(str(i + 1), -2.7, -1.905 + 1.27 * i) for i in range(4)]
    pads += [_pad(str(8 - i), 2.7, -1.905 + 1.27 * i) for i in range(4)]
    found = _figures(_footprint(*pads), pitch_mm=1.27, row_spacing_mm=5.4)
    assert [f["result"] for f in found.values()] == ["match", "match"]


@pytest.mark.parametrize(
    "footprint",
    [
        _footprint(*(_pad(str(i), x, 0) for i, x in enumerate((0, 1.27, 3.0), 1))),  # uneven
        _footprint(_pad("1", -1, -0.95), _pad("2", -1, 0.95), _pad("3", 1, 0)),  # SOT-23
        _footprint(_pad("1", 0, 0), _pad("2", 2, 0), _pad("3", 0, 3), _pad("4", 2, 3)),  # which sides are rows?
        _footprint(_pad("A", -2, -1), _pad("B", -2, 1), _pad("C", 2, 1), _pad("D", 2, -1)),
        _footprint(_pad("1", 0, -2), _pad("2", 2, 0), _pad("3", 0, 2), _pad("4", -2, 0)),  # four sides
        _footprint(_pad("1", 0, 0), _pad("2", 1, 0), _pad("3", 2, 0), _pad("4", 0.5, 2), _pad("5", 1.5, 2)),
    ],
)
def test_an_uneven_or_unclear_layout_is_not_checked(footprint: SExp) -> None:
    found = _figures(footprint, pitch_mm=1.27, row_spacing_mm=2.0)
    assert [f["result"] for f in found.values()] == ["not_checked", "not_checked"], found
    assert all(f["measured"] is None and f["reason"] for f in found.values())


def test_a_turned_pad_is_measured_in_the_footprints_axes() -> None:
    footprint = _footprint(_pad("1", 0, 0, (2.0, 0.9), angle=90), _pad("2", 3, 0, (0.9, 2.0)))
    assert _figures(footprint, pad_size_mm=[0.9, 2.0])["pad_size_mm"]["result"] == "match"
    assert _figures(footprint, pad_size_mm=[2.0, 0.9])["pad_size_mm"]["result"] == "mismatch"
    skew = _footprint(_pad("1", 0, 0, angle=45), _pad("2", 3, 0))
    assert _figures(skew, pad_size_mm=[1.0, 0.6])["pad_size_mm"]["result"] == "not_checked"


def test_different_pads_and_a_custom_pad_are_not_checked() -> None:
    uneven = _footprint(_pad("1", 0, 0), _pad("2", 3, 0, (2.0, 2.0)))
    assert _figures(uneven, pad_size_mm=[1.0, 0.6])["pad_size_mm"]["result"] == "not_checked"
    custom = _footprint(_pad("1", 0, 0, shape="custom"), _pad("2", 3, 0))
    assert _figures(custom, pad_size_mm=[1.0, 0.6])["pad_size_mm"]["result"] == "not_checked"


def test_holes_of_mounting_pads_are_not_compared_and_a_slot_has_two_figures() -> None:
    footprint = _footprint(
        _pad("1", 0, 0, (2, 3), kind="thru_hole", shape="oval", drill=("oval", 1.0, 2.0)),
        _pad("2", 5, 0, (2, 3), kind="thru_hole", shape="oval", drill=("oval", 1.0, 2.0)),
        _pad("MH1", 9, 9, (4, 4), kind="thru_hole", shape="circle", drill=(3.2,)),
        _pad("", 12, 9, (3, 3), kind="np_thru_hole", shape="circle", drill=(3.0,)),
    )
    assert _figures(footprint, drill_mm=[1.0, 2.0])["drill_mm"]["result"] == "match"
    assert _figures(footprint, drill_mm=1.0)["drill_mm"]["result"] == "mismatch"
    assert _figures(footprint, pitch_mm=5.0)["pitch_mm"]["result"] == "match"
    assert _figures(_sop4(6), drill_mm=1.0)["drill_mm"]["result"] == "mismatch"  # no plated hole at all


@pytest.mark.parametrize(
    "expected",
    [{}, {"tolerance_mm": 0.1}, {"pitch": 1.0}, {"pitch_mm": "1.0"}, {"pitch_mm": -1}, {"pad_size_mm": 1.0},
     {"pitch_mm": 1, "tolerance_mm": -0.1}, {"drill_mm": [1, 0]}, [1]],
)  # fmt: skip
def test_an_expected_that_cannot_be_used_rejects_the_part(project: Path, tmp_path: Path, expected) -> None:
    result = _propose(project, [{**_part_assets(tmp_path, "C100"), "expected": expected}], tmp_path / "rev")
    assert result["status"] == "blocked" and "expected" in " ".join(result["parts"][0]["problems"])


def test_a_mismatch_rejects_the_part_and_a_match_or_no_check_does_not(project: Path, tmp_path: Path) -> None:
    part = _part_assets(tmp_path, "C100")
    plain = _propose(project, [part], tmp_path / "rev")
    assert plain["status"] == "proposed"
    assert not {"dimension_check", "model_check"} & set(plain["parts"][0])
    wrong = _propose(project, [{**part, "expected": {"pitch_mm": 2.0}}], tmp_path / "rev")
    assert wrong["status"] == "blocked" and wrong["revision_token"] is None
    assert "pitch_mm expected 2.0" in wrong["parts"][0]["problems"][0]
    measured = wrong["parts"][0]["dimension_check"]["figures"][0]["measured"]
    right = _propose(project, [{**part, "expected": {"pitch_mm": measured}}], tmp_path / "rev")
    assert right["status"] == "proposed" and right["parts"][0]["dimension_check"]["result"] == "match"
    assert "asked_but_not_checked" not in right
    unknown = _propose(project, [{**part, "expected": {"row_spacing_mm": 2.0}}], tmp_path / "rev")
    assert unknown["status"] == "proposed" and unknown["asked_but_not_checked"] == ["C100"]
    assert "NOT CHECKED" in unknown["note"]


# ---------------------------------------------------------------------------- the model

_MM = 1 / 2.54


def _box_wrl(x0: float, y0: float, z0: float, x1: float, y1: float, z1: float, *, extra: str = "") -> str:
    """A box in mm, in the model's axes (y up), as an IndexedFaceSet in VRML units."""
    points = ", ".join(f"{x * _MM} {y * _MM} {z * _MM}" for z in (z0, z1) for y in (y0, y1) for x in (x0, x1))
    faces = "0 2 3 1 -1 4 5 7 6 -1 0 1 5 4 -1 2 6 7 3 -1 0 4 6 2 -1 1 3 7 5 -1"
    return (
        "#VRML V2.0 utf8\nShape { appearance Appearance { material Material { diffuseColor 0.8 0.1 0.1 } } geometry "
        f"IndexedFaceSet {{ coord Coordinate {{ point [ {points} ] }} coordIndex [ {faces} ] }} }}\n{extra}"
    )


def _checked(tmp: Path, footprint: SExp, wrl: str | None = None, *, model: Path | None = None, node: dict | None = None) -> dict:
    if node is not None:
        entry = SExp.list("model", write_layer.string("any.wrl"))
        for key, value in node.items():
            entry.append(SExp.list(key, SExp.list("xyz", *value)))
        footprint.append(entry)
    path = tmp / "X.kicad_mod"
    write_layer.save(footprint, path)
    if model is None:
        model = tmp / "m.wrl"
        model.write_text(wrl, encoding="utf-8")
    return part_checks.check_model(path, model)


def _chip() -> SExp:
    return _footprint(_pad("1", -1.0, -0.5, (1.0, 1.0)), _pad("2", 1.0, 0.5, (1.0, 1.0)))


@needs_cli
def test_a_model_on_the_board_over_both_pads_is_ok(tmp_path: Path) -> None:
    found = _checked(tmp_path, _chip(), _box_wrl(-1.2, -0.7, 0, 1.2, 0.7, 0.8))
    assert found["result"] == "ok", found
    assert found["seated"]["lowest_point_mm"] == pytest.approx(0, abs=0.002)
    assert found["seated"]["highest_point_mm"] == pytest.approx(0.8, abs=0.002)
    assert found["covers_pads"]["model_box_mm"] == pytest.approx([-1.2, -0.7, 1.2, 0.7], abs=0.002)


@needs_cli
@pytest.mark.parametrize(("z0", "says"), [(24.0, "above the board"), (-0.5, "below the board"), (-3.0, "at or below")])
def test_a_floating_or_sunk_model_fails(tmp_path: Path, z0: float, says: str) -> None:
    found = _checked(tmp_path, _chip(), _box_wrl(-1.2, -0.7, z0, 1.2, 0.7, z0 + 0.8))
    assert found["result"] == "fail" and says in found["seated"]["reason"], found


@needs_cli
def test_the_footprints_offset_scale_and_rotation_count(tmp_path: Path) -> None:
    wrl = _box_wrl(-1.2, -0.7, 0, 1.2, 0.7, 0.8)
    shifted = _checked(tmp_path, _chip(), wrl, node={"offset": (1.28, 0, 0)})
    assert shifted["covers_pads"]["pads_outside"] == ["1"] and shifted["result"] == "fail"
    raised = _checked(tmp_path, _chip(), wrl, node={"offset": (0, 0, 2.0)})
    assert raised["seated"]["lowest_point_mm"] == pytest.approx(2.0, abs=0.002) and raised["result"] == "fail"
    small = _checked(tmp_path, _chip(), wrl, node={"scale": (0.5, 0.5, 0.5)})
    assert small["covers_pads"]["pads_short_of_centre"] == ["1", "2"]
    turned = _checked(tmp_path, _chip(), wrl, node={"rotate": (0, 0, 90)})
    assert turned["covers_pads"]["model_box_mm"] == pytest.approx([-0.7, -1.2, 0.7, 1.2], abs=0.002)


@needs_cli
def test_model_y_points_up_and_footprint_y_down(tmp_path: Path) -> None:
    found = _checked(tmp_path, _chip(), _box_wrl(0, 1.0, 0, 1.0, 3.0, 1.0))
    assert found["covers_pads"]["model_box_mm"] == pytest.approx([0, -3.0, 1.0, -1.0], abs=0.002)


@needs_cli
def test_pins_below_a_through_hole_footprint_are_not_judged_but_a_floating_one_fails(tmp_path: Path) -> None:
    footprint = _footprint(*(_pad(n, x, 0, (1.6, 1.6), kind="thru_hole", shape="circle", drill=(0.8,)) for n, x in (("1", -1), ("2", 1))))
    pins = _checked(tmp_path, footprint, _box_wrl(-2, -1, -3.0, 2, 1, 5.0))
    assert pins["result"] == "not_checked" and pins["seated"]["result"] == "not_checked", pins
    floating = _checked(tmp_path, footprint, _box_wrl(-2, -1, 1.0, 2, 1, 5.0))
    assert floating["result"] == "fail"


@needs_cli
@pytest.mark.parametrize(
    ("wrl", "says"),
    [
        ("this is not a model", "not VRML"),
        ("#VRML V2.0 utf8\nGroup { children [ ] }\n", "no geometry"),
        ("#VRML V2.0 utf8\nShape { geometry IndexedFaceSet { } }\n", "no material"),
        (_box_wrl(-2, -1, 0, 2, 1, 1, extra="Shape { geometry Box { size 1 1 1 } }\n"), "no material"),
        (_box_wrl(-2, -1, 0, 2, 1, 1, extra='Inline { url "other.wrl" }\n'), "Inline"),
        ("#VRML V2.0 utf8\nShape {", "cannot be read"),
    ],
)
def test_a_model_that_is_not_wholly_read_is_not_checked(tmp_path: Path, wrl: str, says: str) -> None:
    found = _checked(tmp_path, _chip(), wrl)
    assert found["result"] == "not_checked" and says in found["reason"], found


@needs_cli
def test_a_step_model_is_read_and_a_broken_one_is_not(project: Path, tmp_path: Path) -> None:
    from boardproof.kicad_cli import find_kicad_cli

    # a STEP file of known geometry: the bare board of the fixture project, 1.6 mm thick
    step = tmp_path / "slab.step"
    done = subprocess.run(
        [str(find_kicad_cli()), "pcb", "export", "step", "--board-only", "-o", str(step), str(project)],
        capture_output=True, check=False, timeout=60,
    )  # fmt: skip
    assert done.returncode == 0 and step.is_file(), done.stdout
    found = _checked(tmp_path, _chip(), model=step)
    height = found["seated"]["highest_point_mm"] - found["seated"]["lowest_point_mm"]
    assert 1.4 < height < 1.7, found
    broken = tmp_path / "broken.step"
    broken.write_text("ISO-10303-21;\nnot a step file\n", encoding="utf-8")
    assert _checked(tmp_path, _chip(), model=broken)["result"] == "not_checked"


@needs_cli
def test_check_model_rejects_a_floating_model_only_when_asked(project: Path, tmp_path: Path) -> None:
    part = _part_assets(tmp_path, "C100", model_text=_box_wrl(-0.6, -0.3, 24, 0.6, 0.3, 24.5))
    assert _propose(project, [part], tmp_path / "rev")["status"] == "proposed"
    result = _propose(project, [{**part, "check_model": True}], tmp_path / "rev")
    assert result["status"] == "blocked"
    assert "24.000 mm above the board" in result["parts"][0]["problems"][0]
    good = _part_assets(tmp_path, "C200", model_text=_box_wrl(-0.6, -0.3, 0, 0.6, 0.3, 0.5))
    fine = _propose(project, [{**good, "check_model": True}], tmp_path / "rev")
    assert fine["status"] == "proposed" and fine["parts"][0]["model_check"]["result"] == "ok", fine
    assert not list(project.parent.glob("*.wrl"))


@needs_cli
def test_no_kicad_cli_leaves_the_model_not_checked(tmp_path: Path, monkeypatch) -> None:
    from boardproof import kicad_cli

    def absent() -> None:
        raise FileNotFoundError("kicad-cli")

    path, model = tmp_path / "X.kicad_mod", tmp_path / "m.wrl"
    write_layer.save(_chip(), path)
    model.write_text(_box_wrl(-1.2, -0.7, 0, 1.2, 0.7, 0.8), encoding="utf-8")
    monkeypatch.setattr(kicad_cli, "find_kicad_cli", absent)
    found = part_checks.check_model(path, model)
    assert found["result"] == "not_checked", found


def test_the_tool_text_names_both_checks_and_what_not_checked_means() -> None:
    from tests.test_part_adoption import _tools

    text = _tools()[1]["propose_adopt_parts"].description
    for words in ("expected:", "check_model:", "not_checked does not reject", "no PDF is read", "0.1 mm"):
        assert words in text


# ---------------------------------------------------------------------------- review round 1


@pytest.mark.parametrize(
    "footprint",
    [
        _footprint(_pad("1", -1.5, -0.635), _pad("2", 1.5, 0.635)),  # an SMD pin header of two, staggered
        _footprint(*(_pad(str(i + 1), i * 1.5, i * 2.0) for i in range(3))),  # any slanted line
        _footprint(*(_pad(str(i + 1), i * 1.385, 0) for i in range(2)), _pad_on("3", 2.77, 0, "B.Cu")),
        _footprint(_pad("1", 0, 0), _pad("2", 1.5, 0, (3.0, 3.0)), _pad("3", 3.0, 0)),  # a pad in the middle
        _footprint(_pad("1", 0, 0), _pad("1", 5.0, 0)),  # two pads of one pin
    ],
)
def test_pads_that_prove_no_row_have_no_pitch(footprint: SExp) -> None:
    found = _figures(footprint, pitch_mm=1.27)["pitch_mm"]
    assert (found["result"], found["measured"]) == ("not_checked", None), found


def test_an_offset_drill_and_a_padstack_are_not_measured() -> None:
    offset = _footprint(_pad("1", 0, 0), _pad("2", 3, 0))
    drill = SExp.list("drill", SExp.list("offset", 0.5, 0))
    offset.children[-1].append(drill)
    assert _figures(offset, pitch_mm=3.0)["pitch_mm"]["result"] == "not_checked"
    stacked = _footprint(_pad("1", 0, 0), _pad("2", 3, 0))
    stacked.children[-1].append(SExp.list("padstack", SExp.list("mode", write_layer.symbol("custom"))))
    assert _figures(stacked, pad_size_mm=[1.0, 0.6])["pad_size_mm"]["result"] == "not_checked"


def test_a_drill_that_only_a_mounting_pad_has_is_not_checked() -> None:
    footprint = _footprint(
        _pad("1", 0, 0), _pad("2", 3, 0), _pad("SH", 6, 0, kind="thru_hole", shape="circle", drill=(1.0,))
    )
    assert _figures(footprint, drill_mm=1.0)["drill_mm"]["result"] == "not_checked"


def _chip_0201() -> SExp:
    return _footprint(_pad("1", -0.32, 0, (0.46, 0.4)), _pad("2", 0.32, 0, (0.46, 0.4)))


@needs_cli
def test_a_body_that_ends_short_of_the_pad_centres_is_not_a_fail(tmp_path: Path) -> None:
    found = _checked(tmp_path, _chip_0201(), _box_wrl(-0.3, -0.15, 0, 0.3, 0.15, 0.3))
    assert found["result"] == "not_checked" and found["covers_pads"]["pads_short_of_centre"] == ["1", "2"], found


@needs_cli
@pytest.mark.parametrize("hole", ["peg", "cut-out"])
def test_a_body_below_a_footprint_with_a_hole_or_cut_out_is_not_a_fail(tmp_path: Path, hole: str) -> None:
    footprint = _chip()
    if hole == "peg":
        footprint.append(_pad("", 0, 0, (0.6, 0.6), kind="np_thru_hole", shape="circle", drill=(0.6,)))
    else:
        footprint.append(SExp.list(
            "fp_line", SExp.list("start", -0.3, 0), SExp.list("end", 0.3, 0),
            SExp.list("stroke", SExp.list("width", 0.05), SExp.list("type", write_layer.symbol("default"))),
            SExp.list("layer", write_layer.string("Edge.Cuts")),
        ))  # fmt: skip
    found = _checked(tmp_path, footprint, _box_wrl(-1.2, -0.7, -1.0, 1.2, 0.7, 0.8))
    assert found["seated"]["result"] == "not_checked", found


@needs_cli
@pytest.mark.parametrize("index", ["0 1 99 -1", "0 1 -5 -1", "0 1 -1"])
def test_a_face_that_cannot_be_drawn_leaves_the_model_not_checked(tmp_path: Path, index: str) -> None:
    second = (
        "Shape { appearance Appearance { material Material { diffuseColor 1 0 0 } } geometry IndexedFaceSet "
        "{ coord Coordinate { point [ 0 0 9, 1 0 9, 1 1 10 ] } coordIndex [ %s ] } }\n" % index
    )
    found = _checked(tmp_path, _chip(), _box_wrl(-1.2, -0.7, 0, 1.2, 0.7, 0.8, extra=second))
    assert found["result"] == "not_checked" and "face" in found["reason"], found


@needs_cli
def test_fewer_face_sets_drawn_than_the_file_holds_is_not_checked(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(part_checks, "_wrl_contents", lambda text: (2, 24))
    found = _checked(tmp_path, _chip(), _box_wrl(-1.2, -0.7, 0, 1.2, 0.7, 0.8))
    assert found["result"] == "not_checked" and "drew 1 of the 2" in found["reason"], found


@needs_cli
def test_a_box_and_a_shape_used_twice_count_as_drawn(tmp_path: Path) -> None:
    wrl = (
        "#VRML V2.0 utf8\nTransform { children [ DEF S Shape { appearance Appearance { material Material { diffuseColor 1 0 0 } } "
        "geometry Box { size 1 0.5 0.4 } } ] }\nTransform { translation 0 0 0.2 children [ USE S ] }\n"
    )
    found = _checked(tmp_path, _chip(), wrl)
    assert "reason" not in found, found


@needs_cli
def test_a_second_model_a_back_side_footprint_and_a_lost_calibration_are_not_checked(tmp_path: Path, monkeypatch) -> None:
    wrl = _box_wrl(-1.2, -0.7, 0, 1.2, 0.7, 0.8)
    two = _chip()
    two.append(SExp.list("model", write_layer.string("a.wrl")))
    two.append(SExp.list("model", write_layer.string("b.wrl")))
    assert "more than one" in _checked(tmp_path, two, wrl)["reason"]
    back = SExp.list("footprint", write_layer.string("X"), SExp.list("layer", write_layer.string("B.Cu")))
    assert "not on F.Cu" in _checked(tmp_path, back, wrl)["reason"]
    monkeypatch.setattr(part_checks, "_CAL_WRL", part_checks._CAL_WRL.replace("1.3 0 0", "1.9 0 0"))
    assert "calibration" in _checked(tmp_path, _chip(), wrl)["reason"]


@needs_cli
def test_exports_that_differ_beyond_the_model_and_reader_errors_are_not_fine(tmp_path: Path, monkeypatch) -> None:
    wrl = _box_wrl(-1.2, -0.7, 0, 1.2, 0.7, 0.8)
    export = part_checks._export
    monkeypatch.setattr(part_checks, "_export", lambda board: (export(board)[0], "*** ERR StepReaderData ***"))
    noisy = _checked(tmp_path, _chip(), wrl)
    assert noisy["result"] == "not_checked" and noisy["reader_messages"], noisy
    extra = "Shape { appearance Appearance { material Material { } } geometry IndexedFaceSet { coord Coordinate " \
        "{ point [ 9 9 9, 8 9 9, 9 8 9 ] } coordIndex [ 0 1 2 -1 ] } }\n"
    monkeypatch.setattr(part_checks, "_export", lambda board: (
        export(board)[0] + (extra if board.stem == "bare" else ""), ""))  # fmt: skip
    assert "differ" in _checked(tmp_path, _chip(), wrl)["reason"]


def test_an_already_adopted_part_says_its_checks_were_not_made(project: Path, tmp_path: Path) -> None:
    part = _part_assets(tmp_path, "C100")
    library = project.parent / "lib" / "project_parts.kicad_sym"
    symbol = write_layer.load(Path(part["symbol_path"]))
    symbol.children[-1].append(SExp.list("property", write_layer.string("LCSC"), write_layer.string("C100")))
    library.parent.mkdir()
    write_layer.save(symbol, library)
    result = _propose(project, [{**part, "expected": {"pitch_mm": 2.0}, "check_model": True}], tmp_path / "rev")
    entry = result["parts"][0]
    assert entry["status"] == "already_adopted", result
    assert entry["dimension_check"]["result"] == entry["model_check"]["result"] == "not_checked"
    assert result["asked_but_not_checked"] == ["C100"]


@needs_cli
def test_a_through_hole_model_wholly_under_the_board_or_beside_a_hole_fails(tmp_path: Path) -> None:
    footprint = _footprint(*(_pad(n, x, 0, (3.0, 3.0), kind="thru_hole", shape="circle", drill=(1.0,)) for n, x in (("1", -2), ("2", 2))))
    under = _checked(tmp_path, footprint, _box_wrl(-3, -1, -3.0, 3, 1, -2.2))
    assert under["seated"]["result"] == "fail", under
    shifted = _checked(tmp_path, footprint, _box_wrl(-2.2, -1, 0, 2.2, 1, 3), node={"offset": (1.28, 0, 0)})
    assert shifted["result"] == "fail" and shifted["covers_pads"]["pads_outside"] == ["1"], shifted


def test_offset_or_custom_smd_copper_is_not_checked_and_keeps_a_fail_found_before() -> None:
    box = [-1.2, -0.3, 1.2, 0.3]

    def covers(*pads: SExp) -> dict:
        return part_checks._covers(part_checks._pads(_footprint(*pads))[0], box)

    offset = [_pad("1", -1, 0), _pad("2", 1, 0)]
    for pad in offset:
        pad.append(SExp.list("drill", SExp.list("offset", 0, 3)))
    assert covers(*offset)["result"] == "not_checked"  # (at) is in the box, the copper is 3 mm away
    assert covers(_pad("1", 5, 0, shape="custom"))["result"] == "not_checked"
    found = covers(_pad("1", -5, 0, kind="thru_hole", shape="circle", drill=(1.0,)), _pad("2", 5, 0, shape="custom"))
    assert (found["result"], found["pads_outside"]) == ("fail", ["1"])


@needs_cli
@pytest.mark.parametrize("z", [(-1.5, -0.2), (0.0, 0.05)])
def test_under_or_flat_at_a_cut_out_is_not_checked(tmp_path: Path, z: tuple[float, float]) -> None:
    footprint = _chip()
    footprint.append(SExp.list(
        "fp_line", SExp.list("start", -0.3, 0), SExp.list("end", 0.3, 0),
        SExp.list("stroke", SExp.list("width", 0.05), SExp.list("type", write_layer.symbol("default"))),
        SExp.list("layer", write_layer.string("Edge.Cuts")),
    ))  # fmt: skip
    found = _checked(tmp_path, footprint, _box_wrl(-1.2, -0.7, z[0], 1.2, 0.7, z[1]))
    assert found["seated"]["result"] == "not_checked", found
