"""report_mask_opening_distances (src/boardproof/mask_opening_distance.py; GitHub issue 740).

One board (``simple_led`` plus footprints, tracks, vias and drawings added through the write layer, its zones filled by
kicad-cli), one case per place, so that one run serves the cases. Board margin 0.05, no ``(tenting ...)`` in the setup.
Tracks are 0.25 wide. "Item n" is the acceptance item of the issue's comment 7. Distances are worked out by hand.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from kicad_tools.sexp import parse_string
from tests.test_alignment_offsets import _uuid, board, seg, via

from boardproof import kicad_cli, mask_opening_distance, write_layer

NET = {0: "", 1: '(net 1 "VCC")', 3: '(net 3 "GND")'}
FLAT = "(stroke (width 0) (type solid)) (fill yes)"
OPEN = "(tenting (front no) (back no))"
SHARED = "00000000-0000-4000-8000-0000000740aa"


def pad(ref: str, x: float, y: float, net: int = 1, more: str = "", shape: str = "rect", layers: str = '"F.Cu" "F.Mask"',
        size: str = "1 1", footprint: str = "") -> str:
    return (f'(footprint "T:P" (layer "F.Cu") {_uuid()} (at {x} {y}) {footprint} (property "Reference" "{ref}" (at 0 -3 0) (layer "F.Fab") {_uuid()}) '
            f'(pad "1" smd {shape} (at 0 0) (size {size}) (layers {layers}) {NET[net]} {more} {_uuid()}))')


def tented(x: float, y: float, net: int, token: str) -> str:
    return via(x, y, net).replace("(net", f"{token} (net")


def upright(x: float, y0: float = 38, y1: float = 42, net: int = 3) -> str:
    """A vertical track whose left edge is at ``x``."""
    return seg(x + 0.125, y0, x + 0.125, y1, net)


def zone(x0: float, y0: float, x1: float, y1: float, stored: bool = False) -> str:
    """A GND zone; without a stored fill (kicad-cli fills a board's zone, never a footprint's)."""
    points = f"(pts (xy {x0} {y0}) (xy {x1} {y0}) (xy {x1} {y1}) (xy {x0} {y1}))"
    return (f'(zone (net 3) (net_name "GND") (layer "F.Cu") {_uuid()} (hatch edge 0.5) (connect_pads (clearance 0.2)) (min_thickness 0.1) '
            f'(filled_areas_thickness no) (fill yes (thermal_gap 0.2) (thermal_bridge_width 0.2)) (polygon {points}) '
            f'{f"""(filled_polygon (layer "F.Cu") {points})""" if stored else ""})')


CELL = (f'(table_cell "HHHH" (start 180 38) (end 186 42) (margins 0.5 0.5 0.5 0.5) (span 1 1) (layer "F.Mask") {_uuid()} '
        '(effects (font (size 1 1) (thickness 0.3))))')
TABLE = ('(table (column_count 1) (layer "F.Mask") (border (external yes) (header yes) (stroke (width 0.1) (type solid))) '
         f'(separators (rows yes) (cols yes) (stroke (width 0.1) (type solid))) (column_widths 6) (row_heights 4) (cells {CELL}))')

CASES = [
    # item 1, 2, 3: vias at (x, 40), each with a GND track 0.03 from where an opening would be (radius 0.3 + 0.05)
    tented(20, 40, 1, OPEN), upright(20.38),
    tented(25, 40, 1, "(tenting (front yes) (back yes))"), upright(25.38),
    tented(30, 40, 1, ""), upright(30.38),  # no token anywhere: tented
    tented(35, 40, 1, "(tenting (front none) (back none))"), upright(35.38),
    tented(37, 40, 1, "(tenting none)"), upright(37.38),
    # item 5 and the margins: pad edge at x + 0.5, track left edge 0.33 right of the pad centre's edge
    pad("C1", 40, 40, more="(solder_mask_margin 0.2)"), seg(40.55, 41.05, 41.05, 40.55, 3).replace("(width 0.25)", "(width 0.05)"),
    pad("M1", 45, 40, footprint="(solder_mask_margin 0.1)"), upright(45.63),  # 0.63 - 0.5 - 0.1
    pad("M2", 47, 40, more="(solder_mask_margin 0)"), upright(47.63),  # 0 is not set: the board's 0.05
    # item 6: a mask-only rectangle from x 49 to 50
    f'(gr_rect (start 49 39) (end 50 41) {FLAT} (layer "F.Mask") {_uuid()})', upright(50.08),
    # item 7: a footprint's zone beside its own pad, whose opening reaches 0.3 beyond the copper
    pad("Z1", 60, 40, more="(solder_mask_margin 0.3)")[:-1] + " " + zone(60.7, 39, 62, 41, stored=True) + ")",
    # item 9: an arc bulging to x 71.2
    f'(gr_poly (pts (arc (start 70 38) (mid 71.2 40) (end 70 42)) (xy 69 42) (xy 69 38)) {FLAT} (layer "F.Mask") {_uuid()})', upright(71.28),
    # item 10: a hatched fill
    f'(gr_rect (start 80 37) (end 86 43) (stroke (width 0.1) (type solid)) (fill hatch) (layer "F.Mask") {_uuid()})', upright(86.15),
    # item 11: text, a rounded rectangle, a mask-only circle pad
    f'(gr_text "H H" (at 95 40) (layer "F.Mask") {_uuid()} (effects (font (size 2 2) (thickness 0.3))))', upright(94.9, 39.8, 40.2),
    f'(gr_rect (start 100 39) (end 102 41) {FLAT} (radius 0.8) (layer "F.Mask") {_uuid()})',
    seg(101.95, 41.09, 102.09, 40.95, 3).replace("(width 0.25)", "(width 0.02)"),
    pad("P1", 110, 40, shape="circle", layers='"F.Mask"', size="2 2"), seg(110.8, 41.0, 111.0, 40.8, 3).replace("(width 0.25)", "(width 0.05)"),
    # item 12: netless via and its netless track; a second netless track with the same uuid, 0.1 from the opening
    tented(120, 40, 0, OPEN), f'(segment (start 120 40) (end 122 40) (width 0.25) (layer "F.Cu") (uuid "{SHARED}"))',
    f'(segment (start 119.425 38) (end 119.425 42) (width 0.25) (layer "F.Cu") (uuid "{SHARED}"))',
    # the back side, and a track and an arc with a mask opening of their own (0.125 + 0.05 from their centre line)
    pad("B1", 130, 40, layers='"B.Cu" "B.Mask"'), upright(130.58).replace('"F.Cu"', '"B.Cu"'),
    seg(140, 38, 140, 42, 1).replace('(layer "F.Cu")', '(layers "F.Cu" "F.Mask")'), upright(140.205),
    f'(arc (start 150 38) (mid 152 40) (end 150 42) (width 0.25) (layers "F.Cu" "F.Mask") (net 1) {_uuid()})', upright(152.205),
    # item 8
    TABLE, upright(186.15),
]  # fmt: skip


def _setup(pcb: Path, *tokens: str) -> None:
    root = write_layer.load(pcb)
    setup = next(c for c in root.children if c.name == "setup")
    names = [parse_string(t) for t in tokens]
    setup.children = [*names, *[c for c in setup.children if c.name not in {n.name for n in names} | {"tenting"}]]
    write_layer.save(root, pcb)


def make(path: Path, nodes: list[str], *setup: str) -> Path:
    pcb = board(path, *nodes)
    _setup(pcb, "(pad_to_mask_clearance 0.05)", *setup)
    return pcb


@pytest.fixture(scope="module")
def cases(tmp_path_factory):
    pcb = make(tmp_path_factory.mktemp("mask"), CASES)
    kicad_cli.refill_and_save(pcb, 60)
    before = {p.name: p.read_bytes() for p in pcb.parent.iterdir() if p.is_file()}
    out = mask_opening_distance.report_mask_opening_distances(pcb, min_mm=0.1, detail=True)
    assert {p.name: p.read_bytes() for p in pcb.parent.iterdir() if p.is_file()} == before
    return pcb, out


def rows_at(out: dict, x: float, reach: float = 2.0) -> list[dict]:
    return [r for r in out["rows"] if r["layer"] == "F.Mask" and abs(r["opening"]["at"][0] - x) < reach]


def only(out: dict, x: float, reach: float = 2.0) -> dict:
    [row] = rows_at(out, x, reach)
    return row


def near(value: float) -> object:
    return pytest.approx(value, abs=0.006)


def test_margins_and_the_board_is_only_read(cases) -> None:
    _pcb, out = cases
    assert out["status"] == "findings" and out["coverage_complete"] is True and out["unread"] == [], out["unread"]
    footprint, zero = only(out, 45, 0.5), only(out, 47, 0.5)
    assert (footprint["margin_mm"], footprint["distance_to_opening_mm"], footprint["distance_to_copper_mm"]) == (0.1, near(0.03), near(0.13))
    assert (zero["margin_mm"], zero["distance_to_opening_mm"], zero["distance_to_copper_mm"]) == (0.05, near(0.08), near(0.13))
    assert footprint["below_min"] is True and footprint["opening"]["reference"] == "M1" and footprint["net"] == "VCC"


def test_the_back_side_and_tracks_with_an_opening(cases) -> None:
    out = cases[1]
    [back] = [r for r in out["rows"] if r["layer"] == "B.Mask" and abs(r["opening"]["at"][0] - 130) < 0.5]
    assert (back["opening"]["reference"], back["distance_to_opening_mm"], back["distance_to_copper_mm"]) == ("B1", near(0.03), near(0.08))
    for x, kind in ((140, "track"), (150, "arc")):
        row = only(out, x, 0.5)
        assert (row["opening"]["kind"], row["distance_to_opening_mm"], row["distance_to_copper_mm"]) == (kind, near(0.03), near(0.08))


def test_item_5_a_grown_rectangle_has_round_corners(cases) -> None:
    row = only(cases[1], 40, 0.5)
    # the line x + y = 81.6 from the corner's centre (40.5, 40.5): 0.424 - 0.2 - 0.025; sharp corners would give 0.116
    assert (row["distance_to_opening_mm"], row["distance_to_copper_mm"], row["bare"]) == (near(0.199), near(0.399), False)


def test_items_1_2_3_vias(cases) -> None:
    out = cases[1]
    assert only(out, 20, 0.5)["distance_to_opening_mm"] == near(0.03) and only(out, 20, 0.5)["opening"]["kind"] == "via"
    assert [rows_at(out, x, 0.5) for x in (25, 30, 35, 37)] == [[], [], [], []]


def test_items_1_and_3_under_a_setup_that_leaves_vias_open(tmp_path: Path) -> None:
    pcb = make(tmp_path, [CASES[2], CASES[3], CASES[6], CASES[7], CASES[8], CASES[9]], "(tenting (front no) (back no))")
    out = mask_opening_distance.report_mask_opening_distances(pcb)
    assert out["status"] == "measured" and out["unread"] == [], out
    assert sorted(r["opening"]["at"][0] for r in out["rows"] if r["layer"] == "F.Mask" and r["opening"]["kind"] == "via") == [35, 37]


def test_item_4_kicad_reports_the_untented_via(tmp_path: Path) -> None:
    pcb = make(tmp_path, [CASES[0], CASES[1]])
    project = json.loads(pcb.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    project["board"]["design_settings"]["rules"]["solder_mask_to_copper_clearance"] = 0.1
    write_layer.save_project(project, pcb.with_suffix(".kicad_pro"))
    hits = [v for v in kicad_cli.run_drc(pcb)["violations"] if v["type"] == "solder_mask_bridge"]
    assert any("Via" in str(v["items"]) for v in hits), hits


def test_items_6_8_9_10_11_drawings_as_plotted(cases) -> None:
    out = cases[1]
    assert only(out, 49.5, 1)["distance_to_opening_mm"] == near(0.08)  # KiCad widens no mask-only drawing
    assert only(out, 70, 1.5)["distance_to_opening_mm"] == near(0.08)  # the arc, not its chord
    assert only(out, 80.5, 6)["distance_to_opening_mm"] == near(0.1)  # the hatched fill's outline, 0.05 beyond 86
    assert only(out, 101, 1.5)["distance_to_opening_mm"] == near(0.35) and only(out, 101, 1.5)["bare"] is False
    assert only(out, 110, 1.5)["distance_to_opening_mm"] == near(0.248)  # a circle, not its box
    text = [r for r in rows_at(out, 95, 3.5) if r["copper"]["kind"] == "track"]
    assert text and not any(r["bare"] for r in text) and min(r["distance_to_opening_mm"] for r in text) == near(0.938)
    table = [r for r in rows_at(out, 183, 3.5) if r["opening"]["kind"] == "drawing"]
    assert min(r["distance_to_opening_mm"] for r in table) == near(0.1)  # the border: 0.05 beyond 186
    assert all(r["distance_to_copper_mm"] is None and r["net"] == "" for r in table)


def test_item_7_a_zone_inside_a_footprint_is_compared(cases) -> None:
    [row] = [r for r in rows_at(cases[1], 60, 0.5) if r["bare"]]
    assert row["copper"]["kind"] == "zone" and row["distance_to_copper_mm"] == near(0.2)


def test_item_12_own_copper_and_a_shared_uuid(cases) -> None:
    row = only(cases[1], 120, 0.5)
    assert row["copper"]["uuid"] == SHARED and row["bare"] is False and row["distance_to_opening_mm"] == near(0.1)


def test_what_is_not_read_or_not_proven_is_incomplete(tmp_path: Path, monkeypatch) -> None:
    pcb = make(tmp_path, [pad("M1", 45, 40, footprint="(solder_mask_margin 0.1)"), upright(46)])
    report = mask_opening_distance.report_mask_opening_distances
    assert report(pcb)["status"] == "measured"
    for margin, words in ((0.0, "lack"), (0.3, "does not plot")):  # a reader that is wrong, either way
        monkeypatch.setattr(mask_opening_distance, "effective_mask_margin", lambda *_n, m=margin: m)
        out = report(pcb, min_mm=0.01)
        assert out["status"] == "incomplete" and any(words in u["reason"] and abs(u["at"][0] - 45) < 1 for u in out["unread"]), out["unread"]
    monkeypatch.undo()
    monkeypatch.setattr(mask_opening_distance, "_drawings_alone", mask_opening_distance._without_drawings)
    drawn = make(tmp_path / "d", [f'(gr_rect (start 49 39) (end 50 41) {FLAT} (layer "F.Mask") {_uuid()})'])
    assert any("whole board is open" in u["reason"] for u in report(drawn)["unread"])
    monkeypatch.undo()
    write_layer.save_bytes(b'(version 1)\n(rule "m" (constraint solder_mask_expansion (opt 0.1mm)))\n',
                           pcb.with_suffix(".kicad_dru"), verify=lambda _p: [])
    out = report(pcb)
    assert out["status"] == "incomplete" and "solder_mask_expansion" in out["unread"][0]["reason"]


def test_a_copper_drawing_with_a_net(tmp_path: Path) -> None:
    netted = f'(gr_rect (start 30 20) (end 31 21) {FLAT} (net 3) (layer "F.Cu") {_uuid()})'
    out = mask_opening_distance.report_mask_opening_distances(make(tmp_path, [netted]), min_mm=0.1)
    reasons = " | ".join(u["reason"] for u in out["unread"])
    assert out["status"] == "incomplete" and "copper drawing with a net" in reasons, out


def test_copper_that_only_a_refill_has_is_measured(tmp_path: Path) -> None:
    """The fill keeps the clearance round a via that is gone: less than 1 mm2, so verify_board's comparison passes it."""
    probe = f'(gr_rect (start 147.9 92.9) (end 148.1 93.1) {FLAT} (layer "F.Mask") {_uuid()})'
    pcb = make(tmp_path, [zone(137, 89, 160, 97), tented(148, 93, 1, ""), probe])
    kicad_cli.refill_and_save(pcb, 60)
    root = write_layer.load(pcb)
    root.children = [c for c in root.children if not (not c.is_atom and c.name == "via")]
    write_layer.save(root, pcb)
    out = mask_opening_distance.report_mask_opening_distances(pcb, min_mm=0.1)
    assert out["status"] == "findings" and out["unread"] == [], out
    [row] = [r for r in out["rows"] if r["bare"] and abs(r["opening"]["at"][0] - 148) < 0.2]
    assert row["copper"]["net"] == "GND" and "refill" in row["copper"]["note"]


def test_a_mask_zone_whose_fill_is_short_of_its_outline_is_incomplete(tmp_path: Path) -> None:
    """The mask zone's stored fill ends at x 51, its outline at 54, next to the track: kicad-cli cannot refill it."""
    outline = "(pts (xy 49 39) (xy 54 39) (xy 54 41) (xy 49 41))"
    mask_zone = (f'(zone (net 0) (net_name "") (layer "F.Mask") {_uuid()} (hatch edge 0.5) (connect_pads (clearance 0.2)) (min_thickness 0.1) '
                 f'(filled_areas_thickness no) (fill yes (thermal_gap 0.2) (thermal_bridge_width 0.2)) (polygon {outline}) '
                 '(filled_polygon (layer "F.Mask") (pts (xy 49 39) (xy 51 39) (xy 51 41) (xy 49 41))))')
    out = mask_opening_distance.report_mask_opening_distances(make(tmp_path, [mask_zone, upright(54.05)]), min_mm=0.1)
    assert out["status"] == "incomplete" and ["refills no mask zone" in u["reason"] for u in out["unread"]] == [True], out


def test_a_legacy_module_and_a_footprint_zone_without_a_fill_are_incomplete(tmp_path: Path) -> None:
    pcb = make(tmp_path, [pad("M1", 45, 40), upright(46), pad("Z1", 60, 40)[:-1] + " " + zone(60.7, 39, 62, 41) + ")"])
    root = write_layer.load(pcb)
    next(c for c in root.children if c.name == "footprint" and "M1" in str(c.to_string())).name = "module"
    write_layer.save(root, pcb)
    out = mask_opening_distance.report_mask_opening_distances(pcb, min_mm=0.01)
    reasons = " | ".join(u["reason"] for u in out["unread"])
    assert out["status"] == "incomplete" and "(module ...) node is not read" in reasons and "without a stored fill" in reasons, out


def test_an_opening_or_a_copper_item_that_cannot_be_read_is_incomplete(tmp_path: Path, monkeypatch) -> None:
    arc = f'(arc (start 150 38) (mid 152 40) (end 150 42) (width 0.25) (layers "F.Cu" "F.Mask") (net 1) {_uuid()})'
    pcb = make(tmp_path, [pad("M1", 45, 40), tented(20, 40, 1, OPEN), arc])

    def broken(*_args: object) -> None:
        raise ValueError("broken reader")

    # (what is broken, the kinds that must be named): an opening of a pad, a via, an arc; then the copper reader
    for module, name, kinds in (
        (mask_opening_distance.raw_geometry, "side_copper", {"pad"}),
        (mask_opening_distance.via_tenting, "covers", {"via"}),
        (mask_opening_distance, "effective_mask_margin", {"pad", "via", "arc"}),
        (mask_opening_distance.testpoint_distance._Board, "_track_or_via", {"via", "arc"}),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(module, name, broken)
            out = mask_opening_distance.report_mask_opening_distances(pcb, detail=True)
        named = {u["kind"] for u in out["unread"] if "broken reader" in u["reason"]}
        assert out["status"] == "incomplete" and kinds <= named, (name, out["unread"])


def test_a_refill_that_saves_nothing_is_incomplete(tmp_path: Path, monkeypatch) -> None:
    from boardproof import verify_board

    monkeypatch.setattr(verify_board, "kicad_refill_in_place", lambda *_a, **_k: {})
    out = mask_opening_distance.report_mask_opening_distances(make(tmp_path, [zone(20, 20, 24, 24)]))
    assert out["status"] == "incomplete" and "saved nothing" in out["reason"], out


def test_what_the_refilled_board_does_not_read_is_named(tmp_path: Path, monkeypatch) -> None:
    pcb = make(tmp_path, [pad("M1", 45, 40), upright(46)])
    odd = parse_string('(segment (start 1 1) (end 2 2) (width 0.25) (layer "In9.Cu") (net 3) (uuid "00000000-0000-4000-8000-0000000740bb"))')

    def refilled(_src: Path, root: object) -> object:
        return type(root)(name=root.name, children=[*root.children, odd])

    monkeypatch.setattr(mask_opening_distance, "_refilled", refilled)
    out = mask_opening_distance.report_mask_opening_distances(pcb)
    assert out["status"] == "incomplete" and [u["uuid"][-6:] for u in out["unread"]] == ["0740bb"], out


def test_a_board_with_variants_is_read(tmp_path: Path) -> None:
    pcb = make(tmp_path, ['(variants (variant (name "A")))', pad("M1", 45, 40), upright(46)])
    out = mask_opening_distance.report_mask_opening_distances(pcb)
    assert out["status"] == "measured" and out["unread"] == [], out


def test_a_footprint_via_is_not_read() -> None:
    root = parse_string('(kicad_pcb (footprint "T:V" (property "Reference" "V1") (via (at 0 0) (size 0.6))))')
    board_ = SimpleNamespace(footprints=[c for c in root.children if c.name == "footprint"])
    _openings, unread = mask_opening_distance._read_openings(root, board_)
    assert ["inside a footprint" in u["reason"] for u in unread] == [True]


def test_a_via_whose_tenting_is_not_read_is_measured_as_open_and_incomplete() -> None:
    root = parse_string('(kicad_pcb (setup (tenting (front maybe))) (via (at 1 2) (size 0.6) (layers "F.Cu" "B.Cu") (net 0)))')
    openings, unread = mask_opening_distance._read_openings(root, SimpleNamespace(footprints=[], table={0: ""}, stack=["F.Cu", "B.Cu"]))
    assert [len(openings[side]) for side in mask_opening_distance.SIDES] == [1, 1]
    assert [u["kind"] for u in unread] == ["via", "via"] and all("counted as open" in u["reason"] for u in unread)


def test_each_side_of_a_via_is_asked_for_itself() -> None:
    root = parse_string('(kicad_pcb (via (at 1 2) (size 0.6) (layers "F.Cu" "B.Cu") (tenting (front yes) (back no)) (net 0)))')
    openings, unread = mask_opening_distance._read_openings(root, SimpleNamespace(footprints=[], table={0: ""}, stack=["F.Cu", "B.Cu"]))
    assert unread == [] and [len(openings[side]) for side in ("F.Cu", "B.Cu")] == [0, 1]


def test_the_old_plot_option_opens_the_vias(tmp_path: Path) -> None:
    """Issue 779: without it the read openings differ from KiCad's plot."""
    pcb = make(tmp_path, [CASES[4], CASES[5]], "(pcbplotparams (viasonmask yes))")
    out = mask_opening_distance.report_mask_opening_distances(pcb, min_mm=0.1)
    assert out["status"] == "findings" and out["unread"] == [], out
    assert sorted(r["opening"]["at"][0] for r in out["rows"] if r["opening"]["kind"] == "via") == [30]


def test_copper_that_only_touches_an_opening_is_not_bare(tmp_path: Path) -> None:
    rect = f'(gr_rect (start 49 39) (end 50 41) {FLAT} (layer "F.Mask") {_uuid()})'
    out = mask_opening_distance.report_mask_opening_distances(make(tmp_path, [rect, upright(50)]))
    [row] = [r for r in out["rows"] if abs(r["opening"]["at"][0] - 49.5) < 1]
    assert (row["bare"], row["distance_to_opening_mm"]) == (False, 0.0)


@pytest.mark.parametrize("kw", [{"min_mm": 0}, {"min_mm": float("nan")}, {"min_mm": True}, {"detail": "yes"}])
def test_bad_arguments(tmp_path: Path, kw: dict) -> None:
    pcb = tmp_path / "x.kicad_pcb"
    pcb.touch()
    assert mask_opening_distance.report_mask_opening_distances(pcb, **kw)["status"] == "error"
    assert mask_opening_distance.report_mask_opening_distances(tmp_path / "none.kicad_pcb")["status"] == "error"
