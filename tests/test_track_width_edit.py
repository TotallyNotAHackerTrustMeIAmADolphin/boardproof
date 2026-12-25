"""Issue 668 (and 494): set the width of named tracks (propose_track_width_edits, applied by confirm_track_edit).

Board: ``simple_led`` (two copper layers, class width 0.25 mm) with VCC tracks added through the write layer. ``poured`` has
GND pours that kicad-cli filled. The refill and DRC of the dry run are a stub except where KiCad's answer is the point.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import board_rules, changed_copper, copper_width_compare, dru, kicad_cli, net_groups, track_edit as te, track_widening, write_layer
from boardproof import track_width_edit as tw
from tests._fixture_copy import copy_fixture
from tests.test_net_check_writers import _tools
from tests.test_orphan_footprints import _cli
from tests.test_zone_islands import island_board

needs_kicad = pytest.mark.skipif(not _cli(), reason="kicad-cli not installed")
U = "00000000-0000-4000-8000-0000000006{:02d}"
BOARD_MIN = 0.2  # KiCad's default: the project states none
J1, R1 = (141, 86.23), (147.5, 85.5)  # the VCC pads
WINDOW = {"net": "VCC", "layer": "F.Cu", "x_min": 140, "y_min": 85, "x_max": 148, "y_max": 87, "expected": 1}


def _seg(n: int, a, b, layer: str = "F.Cu", net: str = "1", width: float = 0.25, more: str = "") -> str:
    return f'(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width {width}) (layer "{layer}") {more} (net {net}) (uuid "{U.format(n)}"))'


ARC = f'(arc (start 150 92) (mid 151 93) (end 152 92) (width 0.4) (layer "F.Cu") (net 3) (uuid "{U.format(3)}"))'


def _append(pcb: Path, *texts: str) -> None:
    root = write_layer.load(pcb)
    for text in texts:
        root.append(parse_string(text))
    write_layer.save(root, pcb)


@pytest.fixture()
def board(tmp_path: Path) -> Path:
    pcb = island_board(tmp_path, ring=None, front=False, refill=False, extra=(_seg(1, J1, R1), _seg(2, (144, 92), (146, 92), "B.Cu"), ARC))
    root = write_layer.load(pcb)
    root.children[:] = [c for c in root.children if c.is_atom or c.name != "zone"]
    write_layer.save(root, pcb)
    return pcb


@pytest.fixture(scope="module")
def filled(tmp_path_factory) -> Path:
    """Two VCC tracks on B.Cu end just below the top edge of the GND pour there, and one on F.Cu joins J1 and R1."""
    walls = [_seg(n, (x, 80.3), (x, 95.6), "B.Cu") for n, x in ((11, 147), (12, 139))]
    return island_board(tmp_path_factory.mktemp("filled"), ring=None, extra=(_seg(1, J1, R1), *walls))


@pytest.fixture()
def poured(filled: Path, tmp_path: Path) -> Path:
    copy_fixture(filled.parent, tmp_path / "poured")
    return tmp_path / "poured" / filled.name


def _clean(pcb: Path, **_kw) -> dict:
    return {"violations": [], "unconnected_items": [], "ignored_checks": []}


def _propose(pcb: Path, *edits: dict, fill=_clean) -> dict:
    return tw.propose_track_width_edits(pcb, list(edits), fill=fill)


def _by_uuid(width: float, *numbers: int) -> dict:
    return {"width_mm": width, "uuids": [U.format(n) for n in numbers]}


def _widths(pcb: Path | str) -> dict[str, float]:
    return {te.uuid(n): float(n.find("width").values[0]) for n in write_layer.load(Path(pcb)).children if not n.is_atom and n.name in ("segment", "arc")}


def _change(pcb: Path, change) -> None:
    root = write_layer.load(pcb)
    change(root)
    write_layer.save(root, pcb)


def _rules(monkeypatch, text: str, loaded: bool | None = True) -> None:
    monkeypatch.setattr(board_rules, "_rules_text", lambda _pcb: (f"(version 1)\n{text}\n", None))
    monkeypatch.setattr(dru, "load_probe", lambda *_a, **_kw: {"loaded": loaded, "reason": "a stub"})


def test_widths_are_set_by_uuid_and_by_window_and_nothing_else_changes(board: Path) -> None:
    before = board.read_bytes()
    proposal = _propose(board, {"width_mm": 0.8, **WINDOW}, _by_uuid(0.3, 3))
    assert proposal["status"] == "proposed" and board.read_bytes() == before, proposal
    assert [(r["uuid"], r["from_width_mm"], r["to_width_mm"], r["minimum_mm"]) for r in proposal["changed"]] == [
        (U.format(1), 0.25, 0.8, BOARD_MIN), (U.format(3), 0.4, 0.3, BOARD_MIN)]
    done = te.confirm_track_edit(board, proposal["revision_token"])
    assert (done["status"], done["widths_set"], done["changed_uuids"], done["refill_needed"]) == ("edited", 2, [U.format(1), U.format(3)], False), done
    assert _widths(done["output_pcb"]) == {U.format(1): 0.8, U.format(2): 0.25, U.format(3): 0.3} and board.read_bytes() == before
    assert changed_copper.check_changed_copper(done["output_pcb"], confirm_result=done)["summary"]["changed_items"] == 2


REFUSED = {
    "unknown uuid": (_by_uuid(0.5, 9), "no track has the uuid"),
    "wrong count": ({"width_mm": 0.5, **WINDOW, "expected": 2}, "expected 2 track(s) of VCC on F.Cu and found 1"),
    "an empty window": ({"width_mm": 0.5, **WINDOW, "net": "NONE", "expected": 0}, ".expected 0 names no track"),
    "half a window": ({"width_mm": 0.5, "net": "VCC"}, "by either uuids, or all of"),
    "both names": ({**_by_uuid(0.5, 1), **WINDOW}, "by either uuids, or all of"),
    "beyond KiCad": (_by_uuid(1e7, 1), ".width_mm 10000000.0 is not between"),
    "below the class": (_by_uuid(0.2, 1), "0.2 mm is narrower than the class width, which DRC does not report (0.25 mm, net class Default)"),
    "named twice": ({"width_mm": 0.5, "uuids": [U.format(2)]}, "is named twice (also in edits[0])"),
}


@pytest.mark.parametrize("case", REFUSED)
def test_a_bad_edit_refuses_the_whole_call(board: Path, case: str) -> None:
    edit, words = REFUSED[case]
    proposal = _propose(board, _by_uuid(0.5, 2), edit)
    assert proposal["status"] == "refused" and proposal["revision_token"] is None and words in proposal["reason"], proposal


def test_a_locked_track_a_group_member_and_no_change(board: Path) -> None:
    _append(board, _seg(5, (144, 94), (146, 94), more="(locked yes)"), f'(group "g" (uuid "{U.format(6)}") (members "{U.format(2)}"))')
    assert "is locked" in _propose(board, _by_uuid(0.5, 5))["reason"]
    assert "a group member" in _propose(board, _by_uuid(0.5, 2))["reason"]
    assert _propose(board, _by_uuid(0.25, 1))["status"] == "nothing_to_do"


def test_a_neck_below_the_class_width_needs_its_word_and_lifts_nothing_else(board: Path, monkeypatch) -> None:
    wide = _by_uuid(0.2, 2)
    proposal = _propose(board, _by_uuid(0.2, 1) | {"below_class_width": True})
    assert proposal["status"] == "proposed" and "below the width of their net class" in proposal["note"], proposal
    assert (proposal["changed"][0]["below_class_width"], proposal["changed"][0]["class_width_mm"]) == (True, 0.25)
    assert "narrower than the class width" in _propose(board, _by_uuid(0.2, 1) | {"below_class_width": True}, wide)["reason"]  # that edit's tracks only
    below = _propose(board, _by_uuid(BOARD_MIN - 0.01, 1) | {"below_class_width": True})
    assert below["status"] == "refused" and "of the board minimum (min_track_width)" in below["reason"], below
    _rules(monkeypatch, '(rule "wide" (constraint track_width (min 0.22mm)))')
    assert "of the custom rule 'wide'" in _propose(board, _by_uuid(0.2, 1) | {"below_class_width": True})["reason"]


def test_the_board_minimum_counts_where_it_is_the_largest(board: Path, monkeypatch) -> None:
    monkeypatch.setattr(board_rules, "_constraint_before", lambda _data, key: (0.45, "file") if key == "min_track_width" else (None, "file"))
    assert "below the 0.45 mm of the board minimum" in _propose(board, _by_uuid(0.4, 1))["reason"]
    assert _propose(board, _by_uuid(0.45, 1))["changed"][0]["minimum_mm"] == 0.45


VCC = "A.NetName == 'VCC'"
RULES = {
    "holds": (f'(rule "wide" (constraint track_width (min 0.6mm)) (condition "{VCC}"))', "refused", "below the 0.6 mm of the custom rule 'wide'"),
    "too wide": (f'(rule "slim" (constraint track_width (max 0.4mm)) (condition "{VCC}"))', "refused", "above the 0.4 mm of the custom rule 'slim'"),
    "may hold": (f'(rule "wide" (constraint track_width (min 0.6mm)) (condition "A.Type == \'Track\' && {VCC}"))', "incomplete", "at least 0.6 mm"),
    "names B": ('(rule "wide" (constraint track_width (min 0.6mm)) (condition "B.NetName != \'GND\'"))', "incomplete", "at least 0.6 mm"),
    "may hold and is met": (f'(rule "wide" (constraint track_width (min 0.3mm)) (condition "A.Type == \'Track\' && {VCC}"))', "proposed", ""),
    "another net": ('(rule "wide" (constraint track_width (min 0.6mm)) (condition "A.NetName == \'GND\'"))', "proposed", ""),
    "another layer": ('(rule "wide" (layer "B.Cu") (constraint track_width (min 0.6mm)))', "proposed", ""),
    "outer layers": ('(rule "wide" (layer outer) (constraint track_width (min 0.6mm)))', "refused", "below the 0.6 mm"),
    "inner layers": ('(rule "wide" (layer inner) (constraint track_width (min 0.6mm)))', "proposed", ""),
    "not parsed": ('(rule "wide" (constraint track_width (min 0.6mm))', "incomplete", ".kicad_dru is not readable"),
}


@pytest.mark.parametrize("case", RULES)
def test_a_custom_rule_limits_the_width_or_leaves_it_unresolved(board: Path, monkeypatch, case: str) -> None:
    rule, status, words = RULES[case]
    _rules(monkeypatch, rule)
    proposal = _propose(board, _by_uuid(0.5, 1))
    assert proposal["status"] == status and words in proposal.get("reason", ""), proposal
    assert (proposal["revision_token"] is None) == (status != "proposed")


def test_rules_or_classes_that_are_not_known_make_it_incomplete(board: Path, monkeypatch) -> None:
    with monkeypatch.context() as patch:
        _rules(patch, f'(rule "wide" (constraint track_width (min 0.1mm)) (condition "{VCC}"))', loaded=None)
        assert "not known to load in KiCad" in _propose(board, _by_uuid(0.5, 1))["reason"]
    board.with_suffix(".kicad_pro").unlink()
    proposal = _propose(board, _by_uuid(0.5, 1))
    assert proposal["status"] == "incomplete" and "net classes are not known" in proposal["reason"], proposal


@pytest.mark.parametrize("fault", ["fails", "clearance", "tracks_crossing"])
def test_no_proof_gives_no_token(board: Path, fault: str) -> None:
    def broken(pcb, **_kw):
        if fault == "fails":
            raise kicad_cli.KicadCliError("no report")
        return _clean(pcb) | {"ignored_checks": [{"key": fault}]}

    proposal = _propose(board, _by_uuid(0.5, 1), fill=broken)
    assert proposal["status"] == "incomplete" and proposal["revision_token"] is None, proposal


HIDDEN = {
    "every pair": ('(rule "h" (severity ignore) (constraint clearance (min 0.2mm)))', "incomplete"),
    "excluded": ('(rule "h" (severity exclusion) (constraint edge_clearance (min 0.2mm)))', "incomplete"),
    "the pour's own net": ('(rule "h" (severity ignore) (constraint min_resolved_spokes 2) (condition "A.NetName == \'GND\' && B.NetName == \'GND\'"))', "incomplete"),
    "silkscreen": ('(rule "h" (severity ignore) (constraint silk_clearance (min 0.2mm)))', "proposed"),
}


@pytest.mark.parametrize("case", HIDDEN)
def test_a_rule_that_hides_copper_findings_leaves_nothing_proven(board: Path, monkeypatch, case: str) -> None:
    rule, status = HIDDEN[case]
    _rules(monkeypatch, rule)
    proposal = _propose(board, _by_uuid(0.5, 1))
    assert proposal["status"] == status and (status == "proposed" or "rule 'h' hides" in proposal["reason"]), proposal


def test_the_kinds_a_hiding_rule_may_have_are_frozen() -> None:
    """An addition is safe only when neither a track's width nor the zone fill round it can break the kind."""
    assert tw._NOT_WIDTH == {"silk_clearance", "text_height", "text_thickness", "courtyard_clearance", "hole_size", "hole_to_hole", "via_diameter", "annular_width",
                             "length", "skew", "via_count", "solder_mask_expansion", "solder_paste_abs_margin", "solder_paste_rel_margin"}


def test_a_net_elsewhere_that_cannot_be_classed_does_not_matter(board: Path, monkeypatch) -> None:
    real = board_rules._netclass_chain

    def chain(data, net):
        if net == "LED_ANODE":
            raise board_rules.UnsupportedNetclassPattern(net, "pattern", "a stub")
        return real(data, net)

    monkeypatch.setattr(board_rules, "_netclass_chain", chain)
    assert _propose(board, _by_uuid(0.5, 1))["status"] == "proposed"


def test_a_class_width_nobody_states_or_nobody_can_tell_is_incomplete(board: Path, monkeypatch) -> None:
    monkeypatch.setattr(board_rules, "_net_value", lambda *_a: (None, None))
    proposal = _propose(board, _by_uuid(0.5, 1))
    assert proposal["status"] == "incomplete" and "no net class states a track_width" in proposal["reason"], proposal

    def unsupported(*_a):
        raise board_rules.UnsupportedNetclassPattern("a", "pattern", "a stub")

    monkeypatch.setattr(board_rules, "_net_value", unsupported)
    assert "the net class of VCC is not known" in _propose(board, _by_uuid(0.5, 1))["reason"]


def test_a_rules_file_that_is_no_text_is_incomplete(board: Path, monkeypatch) -> None:
    monkeypatch.setattr(board_rules, "_rules_text", lambda _pcb: (None, "not UTF-8"))
    proposal = _propose(board, _by_uuid(0.5, 1))
    assert proposal["status"] == "incomplete" and "custom rules are not known: not UTF-8" in proposal["reason"], proposal


def test_a_board_that_changes_during_the_dry_run_gets_no_token(board: Path) -> None:
    def moving(pcb, **_kw):
        _change(board, lambda root: write_layer.set_number(next(n for n in root.children if te.uuid(n) == U.format(2)).find("end"), 0, 147))
        return _clean(pcb)

    proposal = _propose(board, _by_uuid(0.5, 1), fill=moving)
    assert proposal["status"] == "incomplete" and proposal["revision_token"] is None and "changed while" in proposal["reason"], proposal


def test_a_copper_finding_counts_as_a_warning_too(board: Path) -> None:
    def fill(pcb, **_kw):
        found = {"type": "clearance", "severity": "warning", "description": "Clearance", "items": [{"uuid": U.format(1), "description": "Track", "pos": {"x": 1, "y": 1}}]}
        return _clean(pcb) | {"violations": [found] if "after" in Path(pcb).parts else []}

    proposal = _propose(board, _by_uuid(0.5, 1), fill=fill)
    assert proposal["status"] == "refused" and "clearance" in proposal["reason"], proposal


def test_an_open_link_is_listed_with_a_warning(board: Path, monkeypatch) -> None:
    row = {"net": "GND", "before": 0, "after": 1, "text": "a pair"}
    monkeypatch.setattr(net_groups, "opened", lambda *_a: [row])
    proposal = _propose(board, _by_uuid(0.5, 1))
    assert proposal["status"] == "proposed" and proposal["cut_off"] == [row] and "may open one, on GND" in proposal["note"], proposal


@pytest.mark.parametrize("answer", [{"status": "error", "reason": "over the cap"}, {"status": "incomplete", "incomplete_reasons": ["over the cap"], "paths": []}])
def test_a_neck_that_cannot_be_measured_is_said(board: Path, monkeypatch, answer: dict) -> None:
    monkeypatch.setattr(copper_width_compare, "compare_copper_width", lambda *_a, **_kw: answer)
    proposal = _propose(board, _by_uuid(0.3, 3))
    assert proposal["necks"]["status"] == "incomplete" and "over the cap" in proposal["necks"]["incomplete_reasons"][0], proposal
    assert "Not every path of the narrowed nets could be measured" in proposal["note"]


def test_necks_says_when_nothing_was_measured(board: Path) -> None:
    assert _propose(board, _by_uuid(0.5, 1))["necks"]["status"] == "nothing_checked"
    _append(board, _seg(9, (144, 94), (146, 94), net="0", width=0.5))
    necks = _propose(board, _by_uuid(0.3, 9))["necks"]
    assert necks["status"] == "incomplete" and "has no net" in necks["incomplete_reasons"][0], necks


def test_a_uuid_that_cannot_tell_items_apart_is_not_used(board: Path) -> None:
    _append(board, f'(gr_line (start 1 1) (end 2 2) (stroke (width 0.2) (type solid)) (layer "F.SilkS") (uuid "{U.format(1)}"))')
    assert "shares its uuid with another item" in _propose(board, _by_uuid(0.5, 1))["reason"]
    zone = '(zone (net 3) (net_name "GND") (layer "B.Cu") {} (hatch edge 0.5) (connect_pads (clearance 0.5)) (min_thickness 0.25) (fill yes) (polygon (pts (xy 137 79) (xy 140 79) (xy 140 82))))'
    _append(board, zone.format(""))
    assert "a copper zone has no uuid" in _propose(board, _by_uuid(0.5, 2))["reason"]
    _change(board, lambda root: root.children.pop())
    _append(board, *[zone.format(f'(uuid "{U.format(20)}")')] * 2)
    assert "shares it with another" in _propose(board, _by_uuid(0.5, 2))["reason"]


@needs_kicad
def test_a_new_clearance_error_refuses_and_an_eased_one_does_not(board: Path) -> None:
    _append(board, _seg(7, (144, 92.55), (146, 92.55), "B.Cu", "3", width=0.6))  # 0.125 mm from track 2, class clearance 0.2
    kicad_cli.resave(board)
    worse = _propose(board, _by_uuid(0.3, 2), fill=None)
    assert worse["status"] == "refused" and "clearance" in worse["reason"], worse
    assert _propose(board, _by_uuid(0.45, 7), fill=None)["status"] == "proposed"


@needs_kicad
def test_a_track_in_a_foreign_pour_is_widened_and_the_fill_gives_way(poured: Path) -> None:
    """Issue 494: propose_track_widening finds no room against the stored fill, a refill makes it."""
    assert track_widening.propose_track_widening(poured, ["VCC"], 0.8, 0.55)["status"] == "nothing_to_do"
    proposal = _propose(poured, _by_uuid(0.8, 1), fill=None)
    assert proposal["status"] == "proposed" and proposal["cut_fills"] == [] and proposal["cut_off"] == [] and proposal["necks"]["paths"] == [], proposal
    done = _tools()["confirm_track_edit"](str(poured), proposal["revision_token"])
    assert done["status"] == "edited" and done["refill_needed"] is True and "propose_zone_refill" in done["note"], done
    assert _widths(done["output_pcb"])[U.format(1)] == 0.8


@needs_kicad
def test_a_fill_cut_in_two_or_dropped_is_named(poured: Path) -> None:
    proposal = _propose(poured, _by_uuid(1.2, 11, 12), fill=None)
    assert proposal["status"] == "proposed", proposal
    [cut] = proposal["cut_fills"]
    assert (cut["net"], cut["layer"]) == ("GND", "B.Cu") and len(cut["pieces"]) == 3, cut
    dropped = [p for p in cut["pieces"] if not p["kept"]]  # left of track 12, no GND pad there: no DRC finding tells it
    assert len(dropped) == 1 and dropped[0]["at"][0] < 139 and "into pieces" in proposal["note"], cut


@needs_kicad
def test_a_neck_is_named(board: Path) -> None:
    root = write_layer.load(board)
    write_layer.set_number(next(n for n in root.children if te.uuid(n) == U.format(1)).find("width"), 0, 0.6)
    write_layer.save(root, board)
    kicad_cli.resave(board)  # KiCad gives the pads of this old file the uuids the open links go by
    necks = _propose(board, _by_uuid(0.57, 1), fill=None)["necks"]  # 0.03 mm: below the default tolerance of the comparison
    [path] = necks["paths"]
    assert necks["status"] == "measured" and path["change"] == "narrower" and path["pads"] == ["J1.1", "R1.1"], necks
    assert path["before_mm"] == pytest.approx(0.6, abs=0.01) and path["after_mm"] == pytest.approx(0.57, abs=0.01)


@pytest.mark.parametrize("fault", ["another width", "another track too"])
def test_the_self_check_fires_on_a_corrupted_write(board: Path, monkeypatch, fault: str) -> None:
    proposal = _propose(board, _by_uuid(0.5, 1))
    real = te._apply

    def corrupt(root, plan):
        real(root, plan)
        hit = U.format(1 if fault == "another width" else 2)
        write_layer.set_number(next(n for n in root.children if te.uuid(n) == hit).find("width"), 0, 0.51)

    monkeypatch.setattr(te, "_apply", corrupt)
    done = te.confirm_track_edit(board, proposal["revision_token"])
    assert done["ok"] is False and done["code"] == "write_not_verified" and not Path(proposal["output_pcb"]).exists(), done
