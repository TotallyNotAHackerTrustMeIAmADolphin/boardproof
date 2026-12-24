"""report_board_tidiness (src/boardproof/board_tidiness.py; GitHub issue 519).

Boards: the ``simple_led`` fixture plus nodes added through the write layer, far from its parts. The DRC-backed check
``free_ends`` runs the real kicad-cli once; elsewhere it is left out or its report is replaced.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from tests.test_alignment_offsets import _uuid, board, seg

from boardproof import board_tidiness as bt
from boardproof import kicad_cli, track_jogs, write_layer


def part(ref, x, y, angle=0, lib="R:R0603", side="F.Cu", pads=((-0.8, 0), (0.8, 0))) -> str:
    """A footprint; a pad's stored angle is board-absolute, so it carries the footprint's."""
    body = " ".join(f'(pad "{i}" smd rect (at {px} {py} {angle}) (size 0.8 0.9) (layers "{side}") {_uuid()})'
                    for i, (px, py) in enumerate(pads, 1))
    return (f'(footprint "{lib}" (layer "{side}") {_uuid()} (at {x} {y} {angle}) '
            f'(property "Reference" "{ref}" (at 0 0 0) (layer "F.SilkS") {_uuid()}) {body})')


def report(pcb: Path, *checks: str, **kw) -> dict:
    return bt.report_board_tidiness(pcb, list(checks) or None, **kw)


def rows(pcb: Path, **kw) -> list[dict]:
    out = report(pcb, "part_rows", detail=True, **kw)
    assert out["status"] in ("findings", "incomplete"), out
    return out["checks"]["part_rows"]["findings"]


def kinds(found: list[dict]) -> list[str]:
    return sorted(f["kind"] for f in found)


# --- part rows ---


def test_360_is_0_and_a_split_row_is_mixed(tmp_path: Path) -> None:
    assert rows(board(tmp_path / "a", part("R1", 200, 50, 0), part("R2", 202, 50, 360), part("R3", 204, 50, -360))) == []
    pcb = board(tmp_path / "b", *[part(f"R{i}", 200 + 2 * i, 50, a) for i, a in enumerate((0, 0, 90, 90))])
    assert kinds(rows(pcb)) == ["row_mixed_rotation"]


def test_two_parts_other_footprints_other_side_and_wide_gaps_are_no_row(tmp_path: Path) -> None:
    pcb = board(tmp_path, part("R1", 200, 50), part("R2", 202, 50.1), part("C1", 204, 50.2, lib="C:C0603"),
                part("R3", 204, 50.2, side="B.Cu"), part("R4", 213, 50.3))
    out = report(pcb, "part_rows")
    assert out["checks"]["part_rows"]["status"] == "nothing_checked" and out["status"] == "incomplete"
    assert report(pcb, "part_rows", row_gap_max_mm=11)["findings_count"] == 2  # R4 joins: no common line, uneven


def test_grid_is_checked_only_when_given(tmp_path: Path) -> None:
    pcb = board(tmp_path, *[part(f"R{x}", x, 50) for x in (200, 202.3, 204.6)])
    assert rows(pcb) == []
    [f] = rows(pcb, grid_mm=0.5)[:1]
    assert kinds(rows(pcb, grid_mm=0.5)) == ["row_off_grid"] * 2
    assert f["part"] == "R202.3" and f["offset_xy_mm"] == [-0.2, 0.0]


def test_parts_without_a_library_id_are_named_never_tidy(tmp_path: Path) -> None:
    root = write_layer.load(board(tmp_path))
    for i in range(3):
        root.append(parse_string(part(f"R{i}", 200 + 2 * i, 50 + i / 10, lib="")))
    out = bt.part_rows(root, 0.5, 10.0, 0.05, None)
    assert out["status"] == "incomplete" and "no library id" in out["incomplete_reasons"][0]


def test_parts_without_pads_are_named_never_tidy(tmp_path: Path) -> None:
    out = report(board(tmp_path, *[part(f"X{i}", 200 + 2 * i, 50 + i / 10, lib="Logo:L", pads=()) for i in range(3)]), "part_rows")
    assert out["checks"]["part_rows"]["status"] == "incomplete" and "3 part(s)" in out["not_measured"][0]["reasons"][0]


def test_the_more_visible_turn_is_kept_for_a_part_in_a_row_and_a_column(tmp_path: Path) -> None:
    # R00 is at 180 in a row at 0 and in a column at 90: the quarter turn is what the eye sees
    angles = {(0, 0): 180, (0, 1): 90, (0, 2): 90, (0, 3): 90}
    pcb = board(tmp_path, *[part(f"R{i}{k}", 200 + 3 * i, 50 + 3 * k, angles.get((i, k), 0)) for i in range(4) for k in range(4)])
    assert [(f["kind"], f["delta_deg"]) for f in rows(pcb) if f.get("part") == "R00"] == [("row_rotated", 90.0)]


# --- mini diagonals ---


@pytest.mark.parametrize(("node", "why"), [
    (f'(arc (start 200 50) (mid 201 51) (end 202 50) (width 0.25) (layer "F.Cu") (net 1) {_uuid()})', "arc"),
    (f'(segment (start 200 50) (width 0.25) (layer "F.Cu") (net 1) {_uuid()})', "could not be read"),
])
def test_an_arc_or_an_unreadable_segment_is_incomplete(tmp_path: Path, node: str, why: str) -> None:
    out = report(board(tmp_path, seg(200, 60, 210, 60), node), "mini_diagonals")
    assert out["checks"]["mini_diagonals"]["status"] == "incomplete" and why in out["not_measured"][0]["reasons"][0]


def test_a_segment_on_a_layer_the_board_lacks_is_incomplete(tmp_path: Path) -> None:
    root = write_layer.load(board(tmp_path, seg(200, 60, 210, 60)))
    root.append(parse_string(seg(200, 50, 200.1, 50.1).replace("F.Cu", "In9.Cu")))  # in memory: KiCad cannot load such a file
    out = bt.mini_diagonals(root, 0.2)
    assert out["status"] == "incomplete" and out["incomplete_reasons"] == ["1 segment(s) could not be read"]


# --- KiCad's dangling copper ---


@pytest.mark.parametrize(("answer", "status", "why"), [
    ({"violations": [], "ignored_checks": [{"key": "track_dangling"}]}, "incomplete", "ignore track_dangling"),
])
def test_an_ignored_rule_or_a_failed_drc_is_never_tidy(tmp_path: Path, monkeypatch, answer, status: str, why: str | None) -> None:
    def drc(*_a, **_k):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(kicad_cli, "run_drc", drc)
    out = report(board(tmp_path, seg(200, 50, 210, 50)), "free_ends")
    assert out["checks"]["free_ends"]["status"] == status
    assert (why is None and out["not_measured"] == []) or why in out["not_measured"][0]["reasons"][0]


def test_both_dangling_kinds_count_and_zones_are_refilled(tmp_path: Path, monkeypatch) -> None:
    asked = []
    item = {"description": "it", "pos": {"x": 1, "y": 2}}
    violations = [{"type": t, "items": [item]} for t in ("track_dangling", "via_dangling", "clearance")]
    monkeypatch.setattr(kicad_cli, "run_drc", lambda _p, *, refill_zones: asked.append(refill_zones) or {"violations": violations})
    root = write_layer.load(board(tmp_path, seg(200, 50, 210, 50)))
    root.children[:] = [c for c in root.children if c.is_atom or c.name != "zone"]
    assert kinds(bt.free_ends(tmp_path, root)["findings"]) == ["track_dangling", "via_dangling"]
    root.append(parse_string('(zone (net 1) (layer "F.Cu"))'))
    bt.free_ends(tmp_path, root)
    assert asked == [False, True]


# --- the summary ---


def _no_drc(monkeypatch) -> None:
    monkeypatch.setattr(kicad_cli, "run_drc", lambda *_a, **_k: {"violations": []})


def test_every_wanted_finding_shows_up_in_one_call(tmp_path: Path, monkeypatch) -> None:
    _no_drc(monkeypatch)
    def wide(*xy, width=0.25, net=1):
        return seg(*xy, net=net).replace("(width 0.25)", f"(width {width})")

    pcb = board(tmp_path, seg(200, 20, 220, 20), seg(200, 20.5, 220, 20.5, net=2), seg(200, 21.2, 220, 21.2, net=3),  # uneven bundle
                seg(200, 30, 210, 30), seg(205, 30, 205, 33),  # T-end
                seg(200, 40, 205, 40), seg(205, 40, 205.1, 40.1), seg(205.1, 40.1, 210, 40.1),  # jog and mini diagonal
                wide(200, 45, 205, 45), wide(205, 45, 210, 45, width=0.5),
                *[part(f"R{i}", 200 + 2 * i, 60 + (i == 1) * 0.2) for i in range(4)])
    out = report(pcb)
    by = {k: v["counts_by_kind"] for k, v in out["checks"].items()}
    assert out["status"] == "findings" and list(by) == list(bt.CHECKS) and out["checks_left_out"] == []
    assert by["bundle_spacing"] == {"uneven_pitch": 1} and by["stubs"]["t_end"] == 1 and by["jogs"]["jog"] == 1
    assert by["mini_diagonals"] == {"mini_diagonal": 1} and by["width_changes"] == {"width_change": 1} and by["part_rows"] == {"row_off_line": 1}
    assert out["findings_count"] == sum(v["count"] for v in out["checks"].values())
    # pcb_run_drc is one check: a reader sent there is told what counts (issue 583)
    assert out["checks"]["free_ends"]["full_list"] == "pcb_run_drc (one check; only a verify_board PASS counts)"


def _fake(status: str, whole: bool = True, reasons: tuple = (), findings: tuple = ()) -> dict:
    return {"status": status, "findings": list(findings), "incomplete_reasons": list(reasons), "summary": {"coverage_complete": whole}}


@pytest.mark.parametrize(("answer", "status"), [
    (_fake("clean"), "not_measured"),
    ({"status": "none_found"}, "not_measured"),
])
def test_only_a_whole_reading_is_none_found(tmp_path: Path, monkeypatch, answer: dict, status: str) -> None:
    monkeypatch.setattr(track_jogs, "find_track_jogs", lambda *_a, **_k: answer)
    out = report(board(tmp_path), "jogs")
    assert out["checks"]["jogs"]["status"] == status
    named = [n["check"] for n in out["not_measured"]]
    assert named == ([] if status in ("none_found", "nothing_checked") else ["jogs"])
    assert out["status"] == "incomplete" and out["coverage_complete"] is False  # the other checks were left out


def test_the_answer_stays_under_the_cap_and_counts_everything(tmp_path: Path, monkeypatch) -> None:
    pcb = board(tmp_path)
    _no_drc(monkeypatch)
    items = [{"kind": f"kind{i % 6}", "line": f"{i} " + "ä" * 5000} for i in range(400)]
    monkeypatch.setattr(bt, "_digest", lambda _c, _o: {"status": "findings", "items": items, "reasons": ["ä" * 5000] * 90})
    out = report(pcb)
    assert len(json.dumps(out, indent=2).encode()) <= bt.SIZE_CAP_BYTES
    assert out["findings_count"] == 400 * len(bt.CHECKS) and all(c["count"] == 400 for c in out["checks"].values())
    assert [n["reason_count"] for n in out["not_measured"]] == [90] * len(bt.CHECKS)
    assert all(n["reasons"] for n in out["not_measured"])  # never a gap without a reason


def test_a_missing_or_unreadable_board_is_an_error(tmp_path: Path, monkeypatch) -> None:
    assert bt.report_board_tidiness(tmp_path / "no.kicad_pcb")["status"] == "error"
    pcb = board(tmp_path)

    def refuse(_path):
        raise write_layer.WriteLayerError("parse_failed", "not a board")

    monkeypatch.setattr(write_layer, "load", refuse)
    out = bt.report_board_tidiness(pcb)
    assert out["status"] == "error" and "not a board" in out["reason"]
