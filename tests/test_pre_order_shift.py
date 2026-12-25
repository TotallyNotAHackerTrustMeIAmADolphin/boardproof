"""Issue 628: order files from another coordinate origin, and capacitors the caller says belong to another part.

The Gerber, drill and placement texts are modelled on kicad-cli 10.0.9 exports of the rung-1 board and on this project's
own export; one test runs the real export twice.
"""

from __future__ import annotations

import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp

from boardproof import fab_assembly, kicad_cli, order_file_shift, write_layer
from boardproof import pre_order_check as poc
from boardproof.toolsets import manufacturing as mf
from tests import test_decoupling_check as decoupling
from tests import test_pad_shape_readers as shapes
from tests._fixture_copy import copy_fixture

ROOT = Path(__file__).parents[1]
NAME = "verify_pass_base"
RUNG1 = ROOT / "evals" / "rung1" / "layout_run" / "07_poured" / "rung1_usbc_attiny1616.kicad_pcb"

OLD = (0, 0)
SHIFT = (-110_000_000, 60_000_000)  # nm, fresh minus existing


def _gerber(at=OLD, *, version="10.0.9", arc=-2450000, extra="", move=0) -> str:
    x, y = at
    return (f"%TF.GenerationSoftware,KiCad,Pcbnew,{version}*%\n%TF.SameCoordinates,Original*%\n%FSLAX46Y46*%\n%MOMM*%\n%LPD*%\nG01*\n"
            "%AMRoundRect*\n0 $1 Rounding radius*\n4,1,4,$2,$3,0*%\n%ADD10RoundRect,0.25X0.1X0.2*%\nD10*\n" + extra +
            f"X{145150000 + x}Y{-102500000 + y}D03*\nG75*\nG02*\nX{128750000 + x + move}Y{-92700000 + y}I{arc}J0D01*\nG01*\nM02*\n")


def _drill(at=OLD, *, move=0, unit="METRIC") -> str:
    def n(nm: int) -> str:  # KiCad's rounding to 0.001 mm, trailing zeros cut to one
        text = f"{round(nm / 1e6, 3):.3f}".rstrip("0")
        return text + "0" if text.endswith(".") else text
    x, y = at
    return (f"M48\nFMAT,2\n{unit}\nT1C0.200\n%\nG90\nG05\nT1\nX{n(140650400 + x + move)}Y{n(-98500000 + y)}\n"
            f"X{n(147600000 + x)}Y{n(-96500600 + y)}\nX{n(134180000 + x)}Y{n(-105870000 + y)}G85X{n(134180000 + x)}Y{n(-106570000 + y)}\nG05\nM30\n")


def _cpl(at=OLD, fab="jlcpcb", rotation=0.0) -> str:
    return fab_assembly.cpl_csv([fab_assembly.Placement("C1", '10uF, "X5R"', "C_0805", 146.1 + at[0] / 1e6, -102.5 + at[1] / 1e6, rotation, "F.Cu"),
                                 fab_assembly.Placement("U1", "MCU", "QFN", 153.0 + at[0] / 1e6, -111.2 + at[1] / 1e6, 90.0, "B.Cu")], fab)


def _set(folder: Path, at=OLD, **files) -> dict:
    texts = {"led-F_Cu.gtl": _gerber(at), "led-Edge_Cuts.gm1": _gerber(at), "led-PTH.drl": _drill(at), "cpl_jlcpcb.csv": _cpl(at),
             "bom_jlcpcb.csv": "Comment,Designator\n10uF,C1\n", **files}
    folder.mkdir()
    for name, text in texts.items():
        if text is not None:
            (folder / name).write_text(text, encoding="utf-8", newline="")
    return poc.collect(folder)


def _match(tmp_path: Path, at=SHIFT, fresh=None, **existing) -> dict:
    return poc.compare_order_files(_set(tmp_path / "old", **existing), _set(tmp_path / "new", at, **(fresh or {})))


# --------------------------------------------------------------------------- one offset in every file


def test_one_offset_in_every_file_is_a_match_that_names_the_offset(tmp_path):
    item = _match(tmp_path)
    assert (item["state"], item["different_count"], item["same_count"]) == ("no_findings", 0, 1), item
    assert item["origin_offset_mm"] == {"x": -110.0, "y": 60.0}
    assert sorted(item["shifted"]) == ["cpl_jlcpcb.csv", "led-Edge_Cuts.gm1", "led-F_Cu.gtl", "led-PTH.drl"]
    assert "(-110, 60) mm" in item["reasons"][0]
    assert "complete in itself" in item["reasons"][0] and "must not be mixed" in item["reasons"][0]


def test_an_offset_off_the_grid_is_rounded_in_the_drill_file_only_as_far_as_its_last_digit(tmp_path):
    fine = (-110_123_457, 60_765_432)
    item = _match(tmp_path, fine)
    assert item["state"] == "no_findings" and item["origin_offset_mm"] == {"x": -110.123457, "y": 60.765432}
    item = poc.compare_order_files(poc.collect(tmp_path / "old"), _set(tmp_path / "moved", fine, **{"led-PTH.drl": _drill(fine, move=2000)}))
    assert item["state"] == "findings" and "origin_offset_mm" not in item


def test_another_kicad_version_beside_the_offset_stays_a_warning(tmp_path):
    item = _match(tmp_path, **{"led-F_Cu.gtl": _gerber(version="10.0.5")})
    assert item["state"] == "warnings" and item["other_kicad_version"] == ["led-F_Cu.gtl"] and item["origin_offset_mm"]


def test_equal_files_say_nothing_of_an_offset(tmp_path):
    item = _match(tmp_path, OLD)
    assert item["state"] == "no_findings" and "shifted" not in item and item["same_count"] == 5


# --------------------------------------------------------------------------- everything else stays a difference


@pytest.mark.parametrize(("name", "text"), [("led-PTH.drl", _drill(SHIFT)), ("cpl_jlcpcb.csv", _cpl(SHIFT)), ("led-Edge_Cuts.gm1", _gerber(SHIFT)),
                                            ("led-PTH.drl", _drill((5_000_000, 0)))])
def test_a_file_with_another_offset_is_named_as_the_fault(tmp_path, name, text):
    item = _match(tmp_path, **{name: text})  # the existing file was made with the fresh origin, or a third one
    assert item["state"] == "findings" and "origin_offset_mm" not in item
    assert "do not share one origin" in " ".join(item["reasons"]) and name in " ".join(item["reasons"])
    assert {d["file"]: d["offset_mm"] for d in item["different"]}["led-F_Cu.gtl"] == {"x": -110.0, "y": 60.0}


@pytest.mark.parametrize("change", [
    {"led-F_Cu.gtl": _gerber(move=1)}, {"led-F_Cu.gtl": _gerber(arc=-2450001)}, {"led-PTH.drl": _drill(move=1_000_000)},
    {"led-PTH.drl": _drill(move=1000)}, {"cpl_jlcpcb.csv": _cpl(rotation=90.0)}, {"led-PTH.drl": None}, {"notes.pos": "x"},
    {"led-In1_Cu.g1": _gerber()}, {"broken.zip": "no zip"},
], ids=["one point", "an arc centre", "one hole", "one hole by a last digit", "a rotation", "a missing file", "an undecided file", "an extra file", "an unreadable file"])
def test_a_set_that_is_not_shifted_as_a_whole_stays_different(tmp_path, change):
    item = _match(tmp_path, **change)
    assert item["state"] == "findings" and "origin_offset_mm" not in item
    assert {"led-Edge_Cuts.gm1", "cpl_jlcpcb.csv"} <= {d["file"] for d in item["different"]}
    assert "not proven for every file" in " ".join(item["reasons"])


@pytest.mark.parametrize(("name", "form"), [
    ("led-F_Cu.gtl", lambda at: _gerber(at, extra="%SRX2Y1I5.0J0*%\n")), ("led-F_Cu.gtl", lambda at: _gerber(at, extra="G91*\n")),
    ("led-F_Cu.gtl", lambda at: _gerber(at, extra="X5000000D02*\n")), ("led-F_Cu.gtl", lambda at: _gerber(at).replace("MOMM", "MOIN")),
    ("led-PTH.drl", lambda at: _drill(at, unit="INCH")), ("led-PTH.drl", lambda at: _drill(at).replace("G90", "G91")),
    ("led-PTH.drl", lambda at: _drill(at).replace("G90\n", "")), ("led-PTH.drl", lambda at: _drill(at).replace("METRIC\n", "")),
    ("led-F_Cu.gtl", lambda at: _gerber(at).replace("%MOMM*%\n", "")), ("led-F_Cu.gtl", lambda at: _gerber(at).replace("%FSLAX46Y46*%\n", "")),
    ("cpl_jlcpcb.csv", lambda at: _cpl(at).replace("0mm", "mm", 1)),
    ("cpl_jlcpcb.csv", lambda at: _cpl(at).replace("0mm", "mm") if at == OLD else _cpl(at)),
    ("cpl_jlcpcb.csv", lambda at: _cpl(at).replace("Mid X", "East X")), ("cpl_jlcpcb.csv", lambda at: _cpl(at).replace("Package", "Edge X")),
])
def test_a_form_that_is_not_known_is_no_match_although_both_files_hold_it(tmp_path, name, form):
    item = _match(tmp_path, fresh={name: form(SHIFT)}, **{name: form(OLD)})
    assert item["state"] == "findings" and "origin_offset_mm" not in item and name in {d["file"] for d in item["different"]}


def test_an_equal_table_counts_only_when_it_is_a_bom_without_positions(tmp_path):
    for n, name in enumerate(("sites.csv", "bom_cpl.csv")):
        (tmp_path / str(n)).mkdir()
        table = {name: "Ref,Loc\nC1,5\n" if name == "sites.csv" else _cpl()}
        assert _match(tmp_path / str(n), fresh=table, **table)["state"] == "findings", name


@pytest.mark.parametrize(("without", "what"), [("cpl_jlcpcb.csv", "placement"), ("led-PTH.drl", "drill")])
def test_a_set_without_a_placement_or_drill_file_is_not_proven(tmp_path, without, what):
    item = _match(tmp_path, fresh={without: None}, **{without: None})
    assert item["state"] == "findings" and f"no {what} file" in " ".join(item["reasons"])


def test_gerbers_without_a_coordinate_prove_no_offset(tmp_path):
    empty = {name: "%FSLAX46Y46*%\n%MOMM*%\nM02*\n" for name in ("led-F_Cu.gtl", "led-Edge_Cuts.gm1")}
    item = _match(tmp_path, fresh=empty, **empty)
    assert item["state"] == "findings" and "no Gerber coordinate" in " ".join(item["reasons"])


FINE = (-110_123_457, 60_765_432)


@pytest.mark.parametrize("gerbers", [{"led-F_Cu.gtl": _gerber(move=1)}, {n: _gerber().replace("46Y46", "45Y45") for n in ("led-F_Cu.gtl", "led-Edge_Cuts.gm1")}],
                         ids=["one point", "4.5"])
def test_rounding_alone_is_no_other_origin(tmp_path, gerbers):
    item = _match(tmp_path, FINE, **gerbers)
    said = " ".join(item["reasons"])
    assert item["state"] == "findings" and "do not share one origin" not in said and next(reversed(gerbers)) in said


def test_one_moved_hole_is_no_other_origin(tmp_path):
    said = " ".join(_match(tmp_path, FINE, **{"led-PTH.drl": _drill(move=-1000)})["reasons"])
    assert "do not share one origin" not in said and "led-PTH.drl: its coordinates do not all differ by one offset" in said
    unread = {n: _gerber().replace("46Y46", "45Y45") for n in ("led-F_Cu.gtl", "led-Edge_Cuts.gm1")}
    (tmp_path / "b").mkdir()
    item = _match(tmp_path / "b", OLD, fresh={**unread, "cpl_jlcpcb.csv": None}, **unread, **{"cpl_jlcpcb.csv": None, "led-PTH.drl": _drill(move=1000)})
    assert item["state"] == "findings" and "shifted by" not in " ".join(item["reasons"]) and "offset_mm" not in item["different"][0]


def test_every_file_of_a_group_narrows_the_offset_it_can_have():
    first, low, high = (order_file_shift.Offset((x, x), (0, 0), unit) for x, unit in ((5000, 1000), (4000, 1000), (6000, 1000)))
    groups, without = order_file_shift.origins({"first": first, "low": low, "high": high})
    assert [names for _, names in groups] == [["first", "low"], ["high"]] and not without
    finer = order_file_shift.Offset((4900, 5000), (0, 0), 100)  # its differences vary, so the steady file goes first
    assert order_file_shift.origins({"finer": finer, "steady": first}) == ([((5000, 0), ["steady", "finer"])], [])


def test_a_moved_hole_is_no_other_origin_when_the_known_offset_is_rounded_itself():
    npth = order_file_shift.Offset((-110_123_000, -110_123_000), (0, 0), 1000)  # the true offset is -110.123457
    pth = order_file_shift.Offset((-110_125_000, -110_124_000), (0, 0), 1000)  # one hole moved by 0.001 mm
    assert order_file_shift.origins({"npth": npth, "pth": pth}) == ([((-110_123_000, 0), ["npth"])], ["pth"])
    far = order_file_shift.Offset((-110_126_000, -110_125_000), (0, 0), 1000)
    assert len(order_file_shift.origins({"npth": npth, "far": far})[0]) == 2


def test_a_table_header_that_cannot_be_read_may_hold_positions():
    assert order_file_shift.has_positions("A,B\r1,2\r") and not order_file_shift.has_positions("Comment,Designator\n")


def test_every_hole_off_by_one_more_digit_is_another_offset(tmp_path):
    item = _match(tmp_path, **{"led-PTH.drl": _drill((1000, 0))})
    assert "do not share one origin" in item["reasons"][0] and "(-110.001, 60) mm in 1 file(s), for example led-PTH.drl" in item["reasons"][0]


def test_a_file_the_readers_choke_on_stays_a_finding(tmp_path):
    item = _match(tmp_path, **{"bom_jlcpcb.csv": "A,B\r1,2\r", "cpl_jlcpcb.csv": _cpl().replace("\n", "\r"),
                               "led-F_Cu.gtl": _gerber().replace("X145150000", "X" + "1" * 5000)})
    assert item["state"] == "findings" and item["different_count"] == 5


def test_an_offset_off_the_grid_is_said_to_hold_to_the_last_digit(tmp_path):
    assert "to the last digit" in _match(tmp_path, FINE)["reasons"][0]
    assert "to the last digit" not in poc.compare_order_files(poc.collect(tmp_path / "old"), _set(tmp_path / "whole", SHIFT))["reasons"][0]


def test_another_bom_is_a_finding_of_its_own_beside_the_offset(tmp_path):
    item = _match(tmp_path, **{"bom_jlcpcb.csv": "Comment,Designator\n1uF,C1\n"})
    assert item["state"] == "findings" and [d["file"] for d in item["different"]] == ["bom_jlcpcb.csv"] and item["shifted_count"] == 4


@pytest.mark.parametrize("fab", ["jlcpcb", "pcbway", "seeed", "generic"])
def test_the_placement_file_of_every_fab_is_read(fab):
    offset = order_file_shift.offset_between(_cpl(fab=fab), _cpl(SHIFT, fab), "table")
    assert offset is not None and offset.agrees(SHIFT) and offset.unit_nm == 100


def _key(origin) -> str:
    """The header line pcbnew/pcbplot.cpp (10.0.9) writes: PX%xPY%x of the origin, or Original."""
    return "%TF.SameCoordinates," + ("Original" if origin is None else "PX{:x}PY{:x}".format(*(v % 2**32 for v in origin))) + "*%"


def _keyed(tmp_path: Path, old, new, at=SHIFT, **odd) -> dict:
    """Two sets whose Gerbers, an empty layer among them, name the origins ``old`` and ``new``; ``odd``: another key of an existing file."""
    names = {"led-F_Cu.gtl": _gerber, "led-Edge_Cuts.gm1": _gerber,
             "led-B_Paste.gbp": lambda _at=OLD: "%TF.SameCoordinates,Original*%\n%FSLAX46Y46*%\n%MOMM*%\nM02*\n"}
    sides = [{n: make(where).replace(_key(None), _key(odd.get(n, key) if side == "old" else key)) for n, make in names.items()}
             for side, where, key in (("old", OLD, old), ("new", at, new))]
    return poc.compare_order_files(_set(tmp_path / "old", **sides[0]), _set(tmp_path / "new", at, **sides[1]))


A, B = (-10_000_000, 120_000_000), (100_000_000, 180_000_000)  # B - A gives SHIFT: page Y points down


# KiCad takes the key from the board's stored setting, also for files plotted from the page origin: it says nothing of the offset
@pytest.mark.parametrize(("old", "new"), [(A, B), (None, B), (A, None), (B, B), (A, (B[0] + 1, B[1]))])
def test_the_origin_named_in_the_gerber_headers_is_no_difference_of_its_own(tmp_path, old, new):
    item = _keyed(tmp_path, old, new)
    assert item["state"] == "no_findings" and item["origin_offset_mm"] == {"x": -110.0, "y": 60.0}, item
    assert ("led-B_Paste.gbp" in item["shifted"]) is (old != new)
    assert ("nothing else differs in them but the origin key in the Gerber headers" in item["reasons"][0]) is (old != new)


@pytest.mark.parametrize(("old", "new", "odd", "why"), [
    (None, B, {"led-B_Paste.gbp": A}, "do not all hold the same pair of origin keys"),
    (None, B, {"led-B_Paste.gbp": B}, "do not all hold the same pair of origin keys"),
])
def test_a_header_that_contradicts_the_other_files_proves_nothing(tmp_path, old, new, odd, why):
    item = _keyed(tmp_path, old, new, **odd)
    assert item["state"] == "findings" and "origin_offset_mm" not in item and why in " ".join(item["reasons"]), item["reasons"]


def test_a_difference_in_the_origin_key_alone_is_said_to_be_one(tmp_path):
    item = _keyed(tmp_path, None, B, at=OLD)
    [said] = [r for r in item["reasons"] if "differ only in KiCad's origin key" in r]
    assert item["state"] == "findings" and "apart from dates and the KiCad version, which are not compared here" in said
    (tmp_path / "x").mkdir()
    assert not any("only in KiCad's origin key" in r for r in _match(tmp_path / "x", **{"led-PTH.drl": _drill(move=1000)})["reasons"])


def test_two_origin_lines_in_one_gerber_are_not_read():
    text = _gerber().replace(_key(None), _key(A) + "\n" + _key(B))
    with pytest.raises(order_file_shift.NotRead, match="second origin key"):
        order_file_shift.offset_between(text, text, "gerber")


@pytest.mark.parametrize(("first", "stored", "page", "offset"), [
    (None, "no", False, (-110.0, 60.0)), (None, "yes", False, (-110.0, 60.0)), ((20.0, 30.0), "yes", False, (-90.0, 30.0)),
    ((110.0, 60.0), "yes", True, (-110.0, 60.0)), ((20.0, 30.0), "yes", True, (-110.0, 60.0)),  # existing files plotted from the page origin
])
def test_two_real_exports_with_another_drill_origin_match_by_their_offset(tmp_path, first, stored, page, offset):
    """The two kicad-cli calls of the package export and this project's placement file, side by side to save time."""
    for name in "ab":
        copy_fixture(ROOT / "tests" / "fixtures" / NAME, tmp_path / name, ignore=shutil.ignore_patterns("build.py"))
    for name, origin in (("a", first), ("b", (110.0, 60.0))):
        root = write_layer.load(tmp_path / name / f"{NAME}.kicad_pcb")
        setup = root.find("setup")
        if origin:
            setup.append(SExp.list("aux_axis_origin", *origin))
        params = setup.find("pcbplotparams")
        if params is None:
            params = SExp.list("pcbplotparams")
            setup.append(params)
        if params.find("useauxorigin") is not None:
            params.remove(params.find("useauxorigin"))
        params.append(SExp.list("useauxorigin", SExp.atom(stored)))
        write_layer.save(root, tmp_path / name / f"{NAME}.kicad_pcb")

    def export(name: str) -> dict:
        pcb, out = tmp_path / name / f"{NAME}.kicad_pcb", tmp_path / f"out_{name}"
        out.mkdir()
        from_page = page and name == "a"
        for args in (["gerbers", *([] if from_page else ["--use-drill-file-origin"]), "--layers", "F.Cu,F.Mask,B.Paste,Edge.Cuts"],
                     ["drill", "--drill-origin", "absolute" if from_page else "plot", "--excellon-separate-th"]):
            assert kicad_cli._run(["pcb", "export", *args, "-o", f"{out}/", str(pcb)]).returncode == 0
        root = write_layer.load(pcb)
        if from_page:
            root.find("setup").remove(root.find("setup").find("aux_axis_origin"))
        rows, _ = fab_assembly.placements(root, set())
        (out / "cpl_jlcpcb.csv").write_text(fab_assembly.cpl_csv(rows, "jlcpcb"), encoding="utf-8", newline="")
        return poc.collect(out)

    with ThreadPoolExecutor(2) as pool:
        item = poc.compare_order_files(*pool.map(export, "ab"))
    assert item["state"] == "no_findings" and item["origin_offset_mm"] == dict(zip("xy", offset, strict=True)), item
    gerber = (tmp_path / "out_b" / f"{NAME}-F_Cu.gtl").read_text(encoding="utf-8")
    assert _key(None if stored == "no" else (110_000_000, 60_000_000)) in gerber
    assert {"cpl_jlcpcb.csv", f"{NAME}-PTH.drl", f"{NAME}-F_Cu.gtl"} <= set(item["shifted"])


# --------------------------------------------------------------------------- capacitors of another part


def _far(item: dict) -> str:
    return " ".join(r for r in item["reasons"] if "too far" in r)


def test_a_net_with_more_capacitors_says_what_each_was_measured_to():
    item = poc._decoupling(RUNG1, None, None)  # +3V3: C3 is near U1.4, C2 far from U2.3; /VBUS_F: C1 alone
    assert [(m["capacitor"], m["ic"], m["ic_pin"], m["status"], m["supply_pins_on_net"]) for m in item["measured_against"]] == [
        ("C2", "U2", "3", "too_far", 2), ("C3", "U1", "4", "ok", 2)]
    assert "not_decoupling" in item["measured_why"] and _far(item).startswith("2 of 3")
    assert item["state"] == "warnings" and "left_out_by_caller" not in item


def test_a_capacitor_of_another_part_is_listed_as_left_out_and_its_pins_still_need_one(tmp_path):
    item = poc._decoupling(RUNG1, None, None, {"C2": "half bridge"})
    [left] = item["left_out_by_caller"]
    assert (left["capacitor"], left["belongs_to"], left["measured"][0]["status"]) == ("C2", "half bridge", "too_far")
    assert _far(item).startswith("1 of 2") and "measured_against" not in item
    assert item["supply_pins_without_near_capacitor"] == [{"net": "+3V3", "ic": "U2", "ic_pin": "3"}]  # C3 is near U1.4 only
    assert item["state"] == "warnings" and any("U2.3 (+3V3)" in r for r in item["reasons"])
    assert any("left out on the caller's word, not judged: C2" in r for r in item["reasons"])
    assert left["basis"].startswith("the caller's statement")


def test_leaving_out_every_capacitor_is_no_way_to_a_clean_item():
    item = poc._decoupling(RUNG1, None, None, {"C1": "x", "C2": "x", "C3": "x"})
    assert {(p["ic"], p["ic_pin"]) for p in item["supply_pins_without_near_capacitor"]} == {("U1", "4"), ("U2", "2"), ("U2", "3")}
    assert item["state"] == "warnings"


@pytest.mark.parametrize("change", [{}, {"over_threshold": True}, {"same_side": False}, {"outline_not_exact": True}])
def test_only_a_capacitor_that_is_surely_near_on_the_same_side_serves_a_pin(change):
    pair = {"net": "+12V", "ic": "U1", "pin": "3", "same_side": True, "over_threshold": False, **change}
    rows = [{"net": "+12V", "capacitor": ref, "pairs": [pair]} for ref in ("C1", "C2")]
    assert bool(poc._pins_without_capacitor(rows, {"C2": "half bridge"})) is bool(change)


def test_a_pair_near_only_by_an_outline_that_is_not_exact_says_so(tmp_path):
    away = shapes.CURVE.replace("(xy 0 0)", "(xy 5 0)", 1).replace("(size 0.5 0.5)", "(size 0.01 0.01)")
    near = decoupling.row(shapes._decoupled(tmp_path, away), "C3")["nearest"]["gap_mm"]
    row = decoupling.row(shapes._decoupled(tmp_path, shapes.CURVE.replace("(xy 0 0)", "(xy -1 0)", 1), max_pad_gap_mm=near - 0.4), "C3")
    assert row["nearest"]["outline_not_exact"] is True
    assert not any("outline_not_exact" in p for r in decoupling.check(RUNG1)["capacitors"]["items"] for p in r["pairs"])


def test_a_name_that_is_no_capacitor_of_the_board_makes_the_item_incomplete():
    item = poc._decoupling(RUNG1, None, None, {"C99": "half bridge", "U1": "x"})
    assert item["state"] == "incomplete" and "C99, U1" in item["reasons"][0]


@pytest.mark.parametrize("named", [["C2"], {"C2": " "}, {"C2": None}])
def test_not_decoupling_needs_a_text_for_each_capacitor(tmp_path, named):
    answer = poc.run_pre_order_check(RUNG1, tmp_path / "out", parity="required", not_decoupling=named)
    assert answer["status"] == "refused" and "not_decoupling" in answer["reason"]


def test_the_call_hands_the_named_capacitors_on(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(poc.gate, "verify_board", lambda *_a, **_k: {"verdict": "INCOMPLETE"})
    monkeypatch.setattr(mf, "export_manufacturing_package", lambda *_a, **_k: {"status": "partial"})
    monkeypatch.setattr(poc, "_decoupling", lambda *a: seen.append(a) or poc._item("no_findings", []))
    poc.run_pre_order_check(RUNG1, tmp_path / "out", parity="required", not_decoupling={"C2": "half bridge"})
    assert seen[0][3] == {"C2": "half bridge"}


def test_an_undecided_capacitor_that_is_not_left_out_keeps_the_item_incomplete(tmp_path):
    root = write_layer.load(RUNG1)
    curve = shapes.CURVE.replace("(xy 2 0) (xy 4 1) (xy 5 0.5)", "(xy -1 0) (xy -2 1) (xy -3 0.5)")
    shapes._replace_pad(root, "C3", "1", shapes._spec(curve, "2.225 0 180"))
    write_layer.save(root, tmp_path / "b.kicad_pcb")
    assert poc._decoupling(tmp_path / "b.kicad_pcb", None, None, {"C1": "x"})["state"] == "incomplete"


def test_rows_beyond_the_default_cut_are_fetched_or_the_item_is_incomplete(monkeypatch):
    monkeypatch.setattr(poc.decoupling_check, "FINDINGS_CAP", 1)
    assert [m["capacitor"] for m in poc._decoupling(RUNG1, None, None)["measured_against"]] == ["C2", "C3"]
    real = poc.decoupling_check.check_decoupling_placement
    monkeypatch.setattr(poc.decoupling_check, "check_decoupling_placement", lambda *a, **k: real(*a, **{**k, **({"limit": 1} if k.get("detail") else {})}))
    item = poc._decoupling(RUNG1, None, None)
    assert item["state"] == "incomplete" and "could be listed" in item["reasons"][0]


def test_a_left_out_capacitor_is_listed_although_nothing_was_checked(monkeypatch):
    monkeypatch.setattr(poc.decoupling_check, "POWER_NAME_PATTERNS", ())
    item = poc._decoupling(RUNG1, None, None, {"C2": "half bridge"})
    assert item["state"] == "incomplete" and [c["capacitor"] for c in item["left_out_by_caller"]] == ["C2"]
