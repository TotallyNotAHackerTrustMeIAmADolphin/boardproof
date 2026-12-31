"""Copper that a drawing or a footprint zone touches is never called redundant or removed (issue 900).

Fixtures are the ``simple_led`` helpers of the single tools' tests plus copper drawings, texts and zones added through the
write layer. kicad-cli runs for real only where KiCad's own dangling verdict is the point.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string as t_parse

from boardproof import board_tidiness, bundle_pitch, copper_edge, dangling_copper, jog_straightening as js, redundant_copper
from boardproof import track_edit as te, track_end_snaps as ts, via_reduction as vr, write_layer
from tests import _copper_drawings as cd
from tests.test_jog_straightening import chain
from tests.test_orphan_footprints import _cli
from tests.test_track_end_snaps import board
from tests.test_track_jogs import seg

needs_cli = pytest.mark.skipif(not _cli(), reason="kicad-cli not installed")


def line(a: tuple, b: tuple, tag: str = "L", stroke: str = "(stroke (width 0.25) (type solid))") -> str:
    return f'(gr_line (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) {stroke} (layer "F.Cu") (uuid "{cd.uid(tag)}"))'


def text(x: float, y: float) -> str:
    return f'(gr_text "IIII" (at {x} {y} 0) (layer "F.Cu") (uuid "{cd.uid("tx")}") {cd.FONT})'


def fp_zone(x: float, y: float) -> str:
    box = f"(pts (xy {x - 1} {y - 1}) (xy {x + 1} {y - 1}) (xy {x + 1} {y + 1}) (xy {x - 1} {y + 1}))"
    zone = (f'(zone (net 0) (net_name "") (layer "F.Cu") (uuid "{cd.uid("fz")}") (hatch edge 0.5) (connect_pads (clearance 0.5))'
            f' (min_thickness 0.25) (fill yes) (polygon {box}) (filled_polygon (layer "F.Cu") {box}))')
    return cd.footprint(zone, x, y, ref="Z1")


UNREAD = line((150, 95), (152, 95), tag="nowidth", stroke="")  # no width: read_drawings cannot read it
STUB = seg(140, 80, 145, 80)  # touches nothing on VCC but what the case adds at (145, 80)


@needs_cli
@pytest.mark.parametrize(("holder", "words", "status"), [
    (fp_zone(146, 80), f"zone {cd.uid('fz')}", "nothing_to_do"),
    (text(145, 80), f"gr_text {cd.uid('tx')}", "incomplete"),
])
def test_dangling_removal_keeps_what_copper_touches(tmp_path: Path, holder: str, words: str, status: str) -> None:
    found = dangling_copper.propose_dangling_copper_removal(board(tmp_path, STUB, holder), output_dir=tmp_path / "out")
    assert found["status"] == status and found["revision_token"] is None, found
    [kept] = found["kept"]
    assert words in kept["reason"] and ("not decided" in kept["reason"]) == (status == "incomplete"), kept


@needs_cli
def test_dangling_removal_with_an_unreadable_drawing_removes_nothing(tmp_path: Path) -> None:
    found = dangling_copper.propose_dangling_copper_removal(board(tmp_path, STUB, UNREAD), output_dir=tmp_path / "out")
    assert found["status"] == "incomplete" and found["dangling_removed"] == [], found
    assert cd.uid("nowidth") in found["reason"] and "not decided" in found["kept"][0]["reason"]


PAD = (141.0, 86.23)  # J1 pad 1 (VCC)
DEAD_END = (seg(147.5, 85.5, *PAD), seg(*PAD, 141.5, 86.23))  # a stub inside the pad with a free end off its centre


def test_redundant_copper_leaves_out_what_a_drawing_touches(tmp_path: Path) -> None:
    pcb = board(tmp_path, *DEAD_END, line((141.5, 86.23), (141.5, 90)))
    found = redundant_copper.find_redundant_copper(pcb, detail=True)
    assert found["status"] == "none_found" and found["findings"] == [], found
    assert {r["kind"] for r in found["drawing_held"]} == {"dead_end_in_pad", "t_end"}
    assert all(cd.uid("L") in r["reason"] for r in found["drawing_held"])


def test_redundant_copper_is_not_decided_beside_an_unreadable_drawing(tmp_path: Path) -> None:
    pcb = board(tmp_path, *DEAD_END, UNREAD)
    found = redundant_copper.find_redundant_copper(pcb, detail=True)
    assert found["status"] == "incomplete" and found["findings"] == [] and found["summary"]["coverage_complete"] is False, found
    assert cd.uid("nowidth") in " ".join(found["incomplete_reasons"])
    stubs = board_tidiness.report_board_tidiness(pcb, checks=["stubs"])["checks"]["stubs"]
    assert stubs["status"] == "incomplete", stubs


@needs_cli
def test_the_free_end_check_does_not_list_what_copper_touches(tmp_path: Path) -> None:
    found = board_tidiness.report_board_tidiness(board(tmp_path, STUB, fp_zone(146, 80)), checks=["free_ends"])
    assert found["checks"]["free_ends"]["count"] == 0 and found["status"] == "incomplete", found
    assert cd.uid("fz") in str(found["not_measured"])


def test_jog_straightening_leaves_a_jog_a_drawing_touches(tmp_path: Path) -> None:
    pcb = board(tmp_path, *chain(), line((145.25, 83.25), (146.5, 82)))
    found = js.propose_jog_straightening(pcb, output_dir=tmp_path / "out")
    assert found["status"] == "nothing_to_do", found
    [row] = found["not_straightened"]
    assert cd.uid("L") in row["reason"], row


def test_end_snaps_leave_a_track_a_drawing_touches(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 147, 80), line((146, 80), (146, 79)))
    found = ts.propose_track_end_snaps(pcb, output_dir=tmp_path / "out")
    assert found["status"] == "nothing_to_do", found
    [row] = found["not_snapped"]
    assert cd.uid("L") in row["reason"], row


def test_explicit_edits_name_the_drawing_at_the_copper_they_change(tmp_path: Path) -> None:
    pcb = board(tmp_path, STUB, line((143, 80), (143, 82)))
    window = {"net": "VCC", "layer": "F.Cu", "x_min": 139, "y_min": 79, "x_max": 146, "y_max": 81, "expected": 1}
    cleared = te.propose_track_window_clear(pcb, [window], output_dir=tmp_path / "a")
    moved = te.propose_track_end_moves(pcb, [{"net": "VCC", "layer": "F.Cu", "from": [145, 80], "to": [144, 80]}],
                                       output_dir=tmp_path / "b")
    for found in (cleared, moved):
        assert found["status"] == "proposed", found
        [row] = found["drawing_contacts"]
        assert cd.uid("L") in row["reason"], row
    clear = board(tmp_path / "clear", STUB)
    assert "drawing_contacts" not in te.propose_track_window_clear(clear, [window], output_dir=tmp_path / "c")


@needs_cli
def test_bundle_pitch_names_the_drawing_too(tmp_path: Path) -> None:
    from tests import test_bundle_pitch as t

    pcb = t.board.__wrapped__(tmp_path)
    root = write_layer.load(pcb)
    root.append(t_parse(line((5, 10.4), (5, 9.9))))
    write_layer.save(root, pcb)
    found = bundle_pitch.propose_bundle_pitch(pcb, t._spec(0.6), tmp_path / "out")
    assert any(cd.uid("L") in r["reason"] for r in found["drawing_contacts"]), found


def test_via_reduction_skips_a_net_a_drawing_touches(tmp_path: Path) -> None:
    from tests import test_via_reduction as t

    pcb = t._board(tmp_path)
    root = write_layer.load(pcb)
    track = next(n for n in root.children if not n.is_atom and n.name == "segment" and str(n.find("layer").values[0]) == "F.Cu"
                 and "VCC" in vr.net_name(n, vr.net_table(root)))
    a = te.xy(track, "start")
    root.append(t_parse(line(a, (a[0], a[1] - 1))))
    write_layer.save(root, pcb)
    found = t._propose(pcb, t._router([]), nets=["VCC"])
    [row] = found["nets"]
    assert row["status"] == "skipped" and cd.uid("L") in row["reason"], found


def test_a_contact_is_read_by_layer_distance_and_footprint_zone_outline(tmp_path: Path) -> None:
    outline = fp_zone(146, 80).replace('(filled_polygon (layer "F.Cu")', '(filled_polygon (layer "F.SilkS")')
    pcb = board(tmp_path, outline)
    contacts = copper_edge.DrawingContacts(write_layer.load(pcb))
    assert "not decided" in contacts.line("F.Cu", [(140, 80), (145, 80)], 0.125)  # only the outline is known
    assert contacts.line("F.Cu", [(140, 80), (144.8, 80)], 0.125) is None
    assert contacts.line("B.Cu", [(140, 80), (145, 80)], 0.125) is None
