"""check_testpoint_distances (src/boardproof/testpoint_distance.py; GitHub issue 641).

Board: ``simple_led`` (nets VCC 1, LED_ANODE 2, GND 3; its parts near x 141 and 154, y 100) plus footprints, tracks and vias
added through the write layer, one case per place, so that one kicad-cli plot and one DRC serve every case.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from tests.test_alignment_offsets import _uuid, board, seg, tp, via

from boardproof import gerber_openings, kicad_cli, testpoint_distance, write_layer

NETS = {1: "VCC", 2: "LED_ANODE", 3: "GND"}
RULE = """(version 1)
(rule "test point probe"
  (constraint physical_clearance (min 0.5mm))
  (condition "A.Reference == 'TP*' && B.Type == 'Pad' && A.Net != B.Net"))
"""


def part(ref: str, x: float, y: float, net: int, shape: str = "rect", more: str = "", layers: str = '"F.Cu" "F.Mask"') -> str:
    return (f'(footprint "T:P" (layer "F.Cu") {_uuid()} (at {x} {y}) (property "Reference" "{ref}" (at 0 0 0) (layer "F.Fab") {_uuid()}) '
            f'(pad "1" smd {shape} (at 0 0) (size 1 1) (layers {layers}) (net {net} "{NETS[net]}") {more} {_uuid()}))')


def zone(x0: float, y0: float, x1: float, y1: float, filled: bool = True, layer: str = "F.Cu", form: str = "(filled_areas_thickness no)") -> str:
    """A GND zone, by default with a stored fill to its outline."""
    points = f"(pts (xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1}))"
    return (f'(zone (net 3) (net_name "GND") (layer "{layer}") {_uuid()} (hatch edge 0.5) (connect_pads (clearance 0.2)) (min_thickness 0.25) {form} '
            f'(fill yes) (polygon {points}) {f"""(filled_polygon (layer "{layer}") {points})""" if filled else ""})')


def copper_text(text: str, layer: str = "F.Cu", x: float = 170) -> str:
    return f'(gr_text "{text}" (at {x} 40) (layer "{layer}") {_uuid()} (effects (font (size 1 1) (thickness 0.15)) (justify right)))'


def opened(x: float) -> str:
    """The mask laid open from 0.05 mm beside the test point at ``x`` to 6 mm further right."""
    return f'(gr_rect (start {x + 0.55} 39) (end {x + 6} 41) (stroke (width 0) (type solid)) (fill yes) (layer "F.Mask") {_uuid()})'


def drawn(kind: str, x: float, shape: str, more: str = '(stroke (width 0) (type solid)) (fill yes) (net 3)') -> list[str]:
    return [tp(f"TP{int(x)}", x, 40), opened(x), f'({kind} {shape} {more} (layer "F.Cu") {_uuid()})']


# a round 1 mm test point at (x, y), a 1 x 1 pad at x + 1 + gap: the copper gap is ``gap``
CASES = [
    tp("TP1", 100, 40), part("R1", 101.28, 40, 3), part("R2", 100, 41.6, 3), seg(101, 40, 104, 40, 3),  # 0.28 and 0.6 mm to GND; R1's track starts on its pad
    tp("TP2", 110, 40), part("R3", 111.03, 40, 1),  # the reported case: 0.03 mm to a pad of its own net
    tp("TP3", 120, 40), part("R4", 121.6, 40, 3), part("R8", 120, 40, 3, layers='"B.Cu" "B.Mask"'),  # 0.6 mm and a pad on the other side: clear
    tp("TP4", 130, 40), via(131, 40, 3).replace("(net", "(tenting (front no) (back no)) (net"), via(130, 41, 3),  # 0.2 open, 0.2 covered
    tp("TP5", 140, 40), seg(141, 38, 141, 42, 3),  # a covered track at 0.375
    tp("TP6", 150, 40), part("R5", 151.15, 40, 1, more="(solder_mask_margin 0.05)"),  # 0.15 copper, 0.10 mask
    tp("TP7", 160, 40), part("R6", 161.25, 40, 1, more="(solder_mask_margin 0.1)"),  # 0.25 copper, 0.15 mask: only the opening is close
    tp("TP8", 170, 40), part("R7", 171.1, 40, 1, layers='"F.Cu"'),  # 0.1 to a pad under mask: no solder
    tp("X9", 180, 40),  # by its library id only
    tp("TP10", 190, 40, lib="Other:Pad"), seg(191, 38, 191, 42, 3),  # by its reference only; the track is laid open below
    '(gr_rect (start 190.8 39) (end 191.4 41) (stroke (width 0) (type solid)) (fill yes) (layer "F.Mask") (uuid "00000000-0000-4000-8000-0000000a0001"))',
]  # fmt: skip


def _rules(pcb: Path, text: str) -> None:
    pcb.with_suffix(".kicad_dru").write_text(text, encoding="utf-8")


@pytest.fixture(scope="module")
def cases(tmp_path_factory):
    pcb = board(tmp_path_factory.mktemp("tp"), *CASES)
    before = {p.name: p.read_bytes() for p in pcb.parent.iterdir()}
    out = testpoint_distance.check_testpoint_distances(pcb)
    assert {p.name: p.read_bytes() for p in pcb.parent.iterdir()} == before
    return pcb, out, {r["testpoint"]: r for r in out["rows"]}


def test_the_reported_case(cases) -> None:
    _pcb, out, rows = cases
    assert out["status"] == "findings", out
    assert out["testpoints_found"] == {"count": 10, "by_reference": 9, "by_library_id": 9, "by_both": 8}
    assert rows["TP2"]["result"] == "clear" and rows["TP2"]["nearest_pad"]["net"] != "VCC"  # its own net is no probe finding
    [note] = [n for n in out["solder_notes"] if n["testpoint"] == "TP2"]
    assert (note["part"], note["mask_between_mm"], note["copper_gap_mm"]) == ("R3", pytest.approx(0.03, abs=2e-4), pytest.approx(0.03, abs=1e-4))


def test_the_probe_distance_and_what_counts_as_exposed(cases) -> None:
    _pcb, _out, rows = cases
    near = rows["TP1"]["nearest_pad"]
    assert rows["TP1"]["result"] == "finding" and rows["TP1"]["under_probe_mm_count"] == 1
    assert (near["part"], near["net"], near["distance_mm"], near["distance_is"], near["exposed"]) == ("R1", "GND", 0.28, "exact", True)
    assert rows["TP3"]["result"] == "clear" and rows["TP3"]["nearest_pad"]["distance_mm"] == 0.6
    [bare] = rows["TP4"]["under_probe_mm"]  # the tented via beside it is as near and is none
    assert rows["TP4"]["result"] == "finding" and bare["kind"] == "via" and bare["at"] == [131, 40] and bare["distance_mm"] == pytest.approx(0.2, abs=1e-3)
    assert rows["TP5"]["result"] == "clear"
    assert rows["TP10"]["result"] == "finding" and rows["TP10"]["under_probe_mm"][0]["kind"] == "track"
    assert rows["TP10"]["found_by"] == ["reference"] and rows["X9"]["found_by"] == ["library_id"] and rows["X9"]["result"] == "clear"


def test_the_mask_opening_counts_for_solder(cases) -> None:
    _pcb, out, _rows = cases
    found = {n["testpoint"]: (n["mask_between_mm"], n["copper_gap_mm"]) for n in out["solder_notes"]}
    assert set(found) == {"TP2", "TP6", "TP7"}
    assert found["TP6"] == (pytest.approx(0.10, abs=5e-4), 0.15) and found["TP7"] == (pytest.approx(0.15, abs=5e-4), 0.25)
    assert out["solder_judged"] is True


def test_the_findings_on_pads_are_those_of_a_rule_in_kicad(cases, tmp_path) -> None:
    """The rule the Skill gives, word for word, on the same board."""
    _pcb, _out, rows = cases
    copy = board(tmp_path, *CASES)
    _rules(copy, RULE)
    hits = [v for v in kicad_cli.run_drc(copy)["violations"] if "test point probe" in v["description"]]
    assert ["actual 0.2800 mm" in v["description"] for v in hits] == [True] and "TP1" in str(hits[0]["items"])
    assert [n for n, r in rows.items() if any(u["kind"] == "pad" for u in r["under_probe_mm"])] == ["TP1"]
    skill = (Path(__file__).parents[1] / ".claude/skills/kicad-verification/SKILL.md").read_text(encoding="utf-8")
    assert " ".join(RULE.split("\n", 1)[1].split()) in " ".join(skill.split())


# KiCad loads it; the reader refuses an arc whose mid is not its middle
ODD = '(options (clearance outline) (anchor rect)) (primitives (gr_arc (start 1 0) (mid 0.9 0.43589) (end -1 0) (width 0.1)))'
TEXT = "(effects (font (size 1 1) (thickness 0.15)) {}) (border {}) (stroke (width 0.1) (type solid))"
LINE = '(stroke (width 0.2) (type solid)) (net 3)'
STACK = '(padstack (mode {}) {} (layer "B.Cu" (size 0.5))) (net'
# Copper that is no pad; where the mask is open beside the test point, KiCad plots it closer than 0.5 mm unless noted
BARE = {
    "TP20": ("finding", [tp("TP20", 20, 40), zone(15, 38, 24, 42)]),  # a stored fill of another net over the test point
    "TP30": ("finding", [tp("TP30", 30, 40), opened(30), via(31.3, 40, 3, size="1.2").replace("(net", STACK.format("custom", ""))]),
    "TP40": ("finding", [tp("TP40", 40, 40), opened(40), via(41.3, 40, 3, size="1.2").replace("(net", STACK.format("front_inner_back", '(layer "Inner" (size 0.5))'))]),
    "TP50": ("unknown", drawn("gr_poly", 50, "(pts (arc (start 52 38) (mid 50.8 40) (end 52 42)) (xy 53 42) (xy 53 38))")),
    "TP60": ("unknown", drawn("gr_poly", 60, "(pts (xy 60.8 39) (xy 62 39) (xy 62 41) (xy 60.8 41))", "(stroke (width 0) (type solid)) (net 3)")),
    "TP70": ("unknown", drawn("gr_text_box", 70, '"HI" (pts (xy 70.7 40) (xy 72 38.7) (xy 73.3 40) (xy 72 41.3)) (angle 45)', TEXT.format("", "yes"))),
    "TP80": ("unknown", drawn("gr_text_box", 80, '"WWWWWWWWWWWW" (start 93.1 39) (end 95.1 41)', TEXT.format("(justify right)", "no"))),
    "TP100": ("unknown", drawn("gr_line", 100, "(start 100.8 38) (end 100.8 42)", "(stroke (width 0) (type solid)) (net 3)")),
    "TP110": ("unknown", drawn("gr_line", 110, "(start 110 40.6) (end 110 44)", "(stroke (width 0.2) (type solid)) (net 3)")[::2]),  # covered, but it touches
    "TP120": ("clear", [tp("TP120", 120, 40), opened(120), seg(120, 40, 124, 40, 1)]),  # its own track, laid open
    "TP130": ("clear", drawn("gr_line", 130, "(start 131.2 38) (end 131.2 42)", "(stroke (width 0.2) (type solid)) (net 3)")),  # 0.6 mm
    "TP140": ("finding", [tp("TP140", 140, 40), opened(140), zone(141.1, 39, 143, 41, form="")]),  # 0.6 mm as stored, KiCad widens it by 0.125
    "TP150": ("clear", [tp("TP150", 150, 40), opened(150), part("Z1", 156, 40, 3)[:-1] + " " + zone(150.8, 39, 152, 41) + ")"]),  # in a footprint: KiCad does not plot it
    "TP200": ("unknown", [*drawn("gr_line", 200, "(start 200.9 39.5) (end 200.9 40.5)", LINE), zone(195, 38, 205, 42).replace('(net 3) (net_name "GND")', '(net 1) (net_name "VCC")')]),
    "TP210": ("unknown", [*drawn("gr_line", 210, "(start 210.9 39.5) (end 210.9 40.5)", LINE), seg(210.9, 38, 210.9, 42, 1)]),  # inside copper of the own net
    "TP220": ("unknown", [*drawn("gr_line", 220, "(start 221.0 39.8) (end 221.0 40.2)", LINE), part("R93", 221.4, 40, 1)]),
    "TP230": ("clear", [tp("TP230", 230, 40), opened(230), via(231.3, 40, 3, size="1.2").replace("(net", "(remove_unused_layers yes) (keep_end_layers no) (net")]),  # not flashed
    "TP160": ("finding", [part("TP160", 160, 40, 1, layers='"B.Cu" "B.Mask"'), part("R90", 161.3, 40, 3, layers='"B.Cu" "B.Mask"')]),
    "TP170": ("finding", [tp("TP170", 170, 40).replace('(net 1 "VCC")', ""), part("R91", 171.3, 40, 3).replace('(net 3 "GND")', "")]),  # neither has a net
    "TP180": ("unknown", [tp("TP180", 180, 40), part("R92", 181.3, 40, 3, more="(remove_unused_layers yes)", layers='"*.Cu" "*.Mask"')
                          .replace("smd rect", "thru_hole rect").replace("(size 1 1)", "(size 1 1) (drill 0.4)")]),  # KiCad need not flash it
    "TP190": ("finding", [part("TP190", 190, 40, 1, layers='"B.Cu" "B.Mask"'), opened(190).replace("F.Mask", "B.Mask"),
                          via(191.3, 40, 3, size="0.5").replace("(net", STACK.format("custom", "").replace("0.5", "1.2"))]),  # wider on the back
}  # fmt: skip


def test_copper_that_is_no_pad_is_never_clear_where_the_mask_is_open(tmp_path) -> None:
    out = testpoint_distance.check_testpoint_distances(board(tmp_path, *(node for _want, nodes in BARE.values() for node in nodes)), detail=True)
    rows = {r["testpoint"]: r for r in out["rows"]}
    assert {n: r["result"] for n, r in rows.items()} == {n: want for n, (want, _nodes) in BARE.items()}
    near = {n: (r["under_probe_mm"][0]["kind"], r["under_probe_mm"][0]["distance_mm"]) for n, r in rows.items() if r["under_probe_mm"]}
    want = {"TP20": ("zone", 0), "TP30": ("via", 0.2), "TP40": ("via", 0.2), "TP50": ("copper", 0.3), "TP60": ("copper", 0.3), "TP70": ("copper", 0.15), "TP80": ("copper", 0.213),
            "TP100": ("copper", 0.25), "TP140": ("zone", 0.475), "TP160": ("pad", 0.3), "TP170": ("pad", 0.3), "TP180": ("pad", 0.3), "TP200": ("copper", 0.3), "TP210": ("copper", 0.3), "TP220": ("copper", 0.4), "TP190": ("via", 0.2)}  # fmt: skip
    assert near == {n: (kind, pytest.approx(d, abs=0.006)) for n, (kind, d) in want.items()}
    assert out["unread"] == []


def test_a_via_that_ends_inside_the_board_is_not_on_the_other_side(tmp_path) -> None:
    root = write_layer.load(board(tmp_path))
    root.find("layers").children[1:1] = [parse_string('(1 "In1.Cu" signal)'), parse_string('(2 "In2.Cu" signal)')]
    root.append(parse_string(via(10, 10, 3).replace('"F.Cu" "B.Cu"', '"F.Cu" "In1.Cu"')))
    assert [o.layer for o in testpoint_distance._Board(root).others if o.kind == "via"] == ["F.Cu"]


def test_long_lists_say_that_they_are_cut(tmp_path, no_mask) -> None:
    pcb = board(tmp_path, tp("TP1", 100, 40), *(part(f"R{50 + i}", 101.2, 40, 3) for i in range(22)))
    short, full = (testpoint_distance.check_testpoint_distances(pcb, detail=d)["rows"][0] for d in (False, True))
    assert (len(short["under_probe_mm"]), short["under_probe_mm_count"], short["under_probe_mm_truncated"]) == (20, 22, True)
    assert len(full["under_probe_mm"]) == 22 and "under_probe_mm_truncated" not in full


CLEAR = [tp("TP1", 100, 40), part("R1", 101.6, 40, 3)]


@pytest.fixture
def no_mask(monkeypatch):
    """Openings without kicad-cli: none anywhere."""
    from shapely.geometry import MultiPolygon

    monkeypatch.setattr(gerber_openings, "read_openings", lambda _p, layers: dict.fromkeys(layers, MultiPolygon()))


def _only(pcb: Path) -> dict:
    out = testpoint_distance.check_testpoint_distances(pcb, ["TP1"])
    [row] = out["rows"]
    assert (out["status"] == "none_found") is (row["result"] == "clear")
    return row


@pytest.mark.parametrize("more, result", [
    ([], "clear"),
    (['(generated (uuid "00000000-0000-4000-8000-0000000a0002") (type tuning_pattern) (name "P") (layer "F.Cu") (last_netname "/A{slash}B") (members))'], "clear"),
    ([part("R2", 160, 40, 3, "custom", ODD)], "unknown"),  # a pad that is not measured, wherever it is
    ([part("R2", 160, 40, 1, "custom", ODD)], "clear"),  # of its own net: no matter for a probe
    ([part("R2", 101.2, 41.2, 3, "roundrect", "(chamfer_ratio 0.8) (chamfer top_left)")], "unknown"),  # only its box is closer than 0.5
    ([seg(110, 40, 112, 40, 3).replace("(width 0.25)", "")], "unknown"),
    ([via(110, 40, 3, size=None)], "unknown"),
    ([zone(150, 30, 160, 50, filled=False, layer="F.Mask")], "unknown"),  # KiCad plots no opening for it
    ([zone(150, 30, 160, 50, filled=False, layer="F.Mask").replace('(layer "F.Mask")', '(layers "*.Mask")')], "unknown"),
    ([zone(150, 30, 160, 50, filled=False, layer="F.Mask").replace('(layer "F.Mask")', '(layers "F&B.Mask")')], "unknown"),
    ([copper_text("${U1:NET_NAME(1)}")], "unknown"),  # KiCad looks the net up on a pad, which the plot of the drawings lacks
    ([copper_text("@{1 + 1}")], "unknown"),
    ([copper_text("${OWN}")], "unknown"),  # the project has no such variable
    ([copper_text("${U1:NET_NAME(1)}", "B.Cu")], "clear"),
    ([copper_text("{dollar}{U1:PIN_NAME(1)}")], "unknown"),  # KiCad reads the escape before the variable
    ([copper_text("${REFERENCE}")], "unknown"),  # it stands for nothing in a text of the board
    ([copper_text("~{RESET} 5V")], "clear"),  # an overbar
    ([f'(gr_line (start 170 38) (end 170 42) (stroke (width 0.2) (type solid)) (layer "F.Cu") (net "/A{{slash}}B") {_uuid()})'], "clear"),  # no text
    ([copper_text("${TITLE} ${LAYER}")], "clear"),
    ([copper_text("${TITLE}"), '(title_block (title "${U1:NET_NAME(1)}"))'], "unknown"),
    ([part("R2", 160, 40, 3)[:-1].replace('"Reference" "R2"', '"Reference" "${U1:NET_NAME(1)}"') + copper_text("${REFERENCE}").replace("(gr_text", "(fp_text user") + ")"], "unknown"),
    ([zone(150, 30, 160, 50, filled=False, layer="B.Mask")], "clear"),  # on the other side
])  # fmt: skip
def test_copper_that_is_not_measured_is_never_clear(tmp_path, no_mask, more, result) -> None:
    pcb = board(tmp_path, *CLEAR, *more)
    assert _only(pcb)["result"] == result
    out = testpoint_distance.check_testpoint_distances(pcb)
    assert out["solder_judged"] is (out["unread_count"] == 0)


def test_a_test_point_that_is_not_measured_is_unknown(tmp_path, no_mask) -> None:
    assert _only(board(tmp_path, part("TP1", 100, 40, 1, "custom", ODD)))["result"] == "unknown"


def test_openings_that_are_not_known_are_never_clear(tmp_path, monkeypatch) -> None:
    def broken(_path, _layers):
        raise gerber_openings.GerberError("cut off")

    monkeypatch.setattr(gerber_openings, "read_openings", broken)
    pcb = board(tmp_path, *CLEAR)
    assert "cut off" in str(_only(pcb)["not_measured"])
    monkeypatch.undo()
    _rules(pcb, '(version 1)\n(rule "m" (constraint solder_mask_expansion (opt 0.3mm)))\n')
    out = testpoint_distance.check_testpoint_distances(pcb)
    assert out["status"] == "incomplete" and out["solder_judged"] is False and "solder_mask_expansion" in out["incomplete_reasons"][0]


def test_a_zone_without_stored_fill_counts_by_its_outline_where_the_mask_is_open(tmp_path, monkeypatch) -> None:
    from shapely.geometry import MultiPolygon, Point, box

    pcb = board(tmp_path, *CLEAR, zone(90, 30, 130, 50, filled=False))
    for opening, result in ((box(100.6, 39, 100.8, 41), "unknown"), (box(120, 39, 121, 41), "clear"),
                            (Point(100, 40).buffer(0.5, quad_segs=64), "clear")):  # the test point's own opening: a fill keeps off its pad
        monkeypatch.setattr(gerber_openings, "read_openings", lambda _p, layers, o=opening: {**dict.fromkeys(layers, MultiPolygon()), "F.Mask": MultiPolygon([o])})
        assert _only(pcb)["result"] == result


def test_names_and_limits(tmp_path, no_mask) -> None:
    pcb = board(tmp_path, *CLEAR, part("R81", 140, 40, 1), tp("TP5", 120, 40), tp("TP5", 130, 40))
    out = testpoint_distance.check_testpoint_distances(pcb, ["TP1", "R81", "TP5", "TP77"])
    assert out["status"] == "incomplete" and out["testpoints_checked"] == 1
    assert {r["reference"]: r.get("code") for r in out["refused"]} == {"R81": None, "TP5": "ambiguous_reference", "TP77": None}
    assert len(out["refused"][1]["which"]) == 2
    assert testpoint_distance.check_testpoint_distances(pcb, probe_mm=0.7)["counts_by_kind"] == {"clear": 2, "finding": 1}
    for bad in ({"probe_mm": 0}, {"solder_mm": float("nan")}, {"testpoints": []}):
        assert testpoint_distance.check_testpoint_distances(pcb, **bad)["status"] == "error"
    assert testpoint_distance.check_testpoint_distances(tmp_path / "none.kicad_pcb")["status"] == "error"


def test_plotted_copper_that_no_token_explains_is_never_clear(tmp_path, monkeypatch) -> None:
    """The safety net under the readers: the plot of the board has copper that neither they nor the plot of the drawings know."""
    from shapely.geometry import MultiPolygon, box

    stray = MultiPolygon([box(100.8, 39, 101.2, 41)])
    monkeypatch.setattr(gerber_openings, "read_openings", lambda _p, layers: {
        layer: stray if layer == "F.Mask" or (layer == "F.Cu" and "F.Mask" in layers) else MultiPolygon() for layer in layers})
    row = _only(board(tmp_path, *CLEAR))
    assert row["result"] == "unknown" and [(u["kind"], u["distance_mm"]) for u in row["under_probe_mm"]] == [("copper", 0.3)]


@pytest.mark.parametrize("name, value, text, result", [
    ("OWN", "W" * 12, "${OWN}", "unknown"),
    ("OWN", "W", "${OWN}", "clear"),
    ("OWN", "${U1:NET_NAME(1)}", "${OWN}", "unknown"),
    ("OWN", "$", "${OWN}{U1:PIN_NAME(1)}", "unknown"),  # a variable only once the first one is replaced
    ("REFERENCE", "${U1:PIN_NAME(1)}", "${REFERENCE}", "unknown"),
    ("TITLE", "${U1:PIN_NAME(1)}", "${TITLE}", "unknown"),
    ("NET_NAME(1)", "W", "${NET_NAME(1)}", "unknown"),
])  # fmt: skip
def test_a_project_variable_is_drawn_as_the_project_says(tmp_path, name, value, text, result) -> None:
    """Inside a fill of the test point's own net only the plot of the drawings shows the text, and only its real length reaches the pad."""
    own = zone(90, 35, 120, 45).replace('(net 3) (net_name "GND")', '(net 1) (net_name "VCC")')
    pcb = board(tmp_path, tp("TP1", 100, 40), opened(100), own, copper_text(text, x=114.5))
    project = json.loads(pcb.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    write_layer.save_project({**project, "text_variables": {name: value}}, pcb.with_suffix(".kicad_pro"))
    row = _only(pcb)
    assert row["result"] == result
    assert ("drawn form is not proven" in str(row.get("not_measured"))) is ("$" in value or "(" in text)
    if value == "W" * 12:
        assert [u["kind"] for u in row["under_probe_mm"]] == ["copper"]
