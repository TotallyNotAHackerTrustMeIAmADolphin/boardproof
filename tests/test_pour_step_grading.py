"""The pour step's use of its grades, measured with the real kicad-cli (issue 596).

The tests of ``tests/test_pour_step.py`` that reach the end of the step mostly grade with an invented,
always clean report, so a grade that is ignored went unnoticed. Here every grade, refill and connectivity
run is kicad-cli's own. Injected are only the router's output and, where a test says so, one fault in the
files the step then grades.
"""

from __future__ import annotations

import json
from pathlib import Path

from boardproof import pour_step, write_layer
from boardproof import verify_board as gate
from tests.test_pour_step import FULL, PARITY, _propose, add_nodes, build_board, make_fake_router, project_hashes

F_CU_POUR = {"net_id": 3, "net": "GND", "layer": "F.Cu", "polygon": FULL}

_SEGMENT = ('(segment (start {0} {1}) (end {2} {3}) (width 0.25) (layer "F.Cu") (net {4}) '
            '(uuid "00000000-0000-4000-8000-0000000059{5:02d}"))')


def _confirm(board: Path, baseline: dict, out: Path, router) -> dict:
    token = _propose(board, out, {"GND": "F.Cu"})
    return pour_step.confirm_pour_step(board, token, baseline=baseline, router=router, **PARITY)


def _change_the_rules(pcb: Path) -> None:
    """The project beside ``pcb`` gets another minimum clearance: its rules are no longer the pinned ones."""
    project = pcb.with_suffix(".kicad_pro")
    data = json.loads(project.read_text(encoding="utf-8"))
    data["board"]["design_settings"]["rules"]["min_clearance"] = 0.05
    write_layer.save_project(data, project)


def describe(entry: dict) -> tuple:
    """A finding without its uuids: pads without one get a new uuid on every run."""
    return entry.get("type") or "", entry.get("net") or "", sorted(i["description"] for i in entry["items"])


def test_a_grade_that_is_incomplete_or_not_the_accepted_one_never_pours(tmp_path, monkeypatch):
    """One board, one pour that reaches every GND pad, and a fault in the files of one grade at a time. Without a
    fault the same step pours (``test_real_router_pour_is_graded_then_carried_onto_a_new_revision``).

    The same project bytes are graded once: the source, which the step never writes to, and the sound candidate."""
    board = build_board(tmp_path / "proj")
    baseline, before = gate.snapshot_rules(board), project_hashes(board)
    real_grade, real_copy, known = gate.verify_board, pour_step.input_prep._copy_project, {}

    def grade(pcb, **kwargs):
        key = tuple(project_hashes(Path(pcb)).items())
        if key not in known:
            known[key] = real_grade(pcb, **kwargs)
        return known[key]

    monkeypatch.setattr(gate, "verify_board", grade)
    pour = make_fake_router(zones=[F_CU_POUR])

    def refused(name: str, router=pour) -> dict:
        (tmp_path / name).mkdir()
        result = _confirm(board, baseline, tmp_path / name / "o", router)
        assert list((tmp_path / name).iterdir()) == []  # no revision, no temporary one
        assert project_hashes(board) == before
        return result

    # 1. The router rewrote the project beside its candidate: that grade is under other rules, so it is no evidence.
    def router(script, args, *, output_pcb, **kwargs):
        run = pour(script, args, output_pcb=output_pcb, **kwargs)
        _change_the_rules(Path(output_pcb))
        return run

    result = refused("candidate", router)
    assert result["status"] == "incomplete", result
    assert result["reason"].startswith("the candidate's grade is incomplete: rules changed since pinning")

    # 2. The copy that becomes the revision carries another project file; the candidate is sound.
    def copy_with_other_rules(*args, **kwargs):
        copied = real_copy(*args, **kwargs)
        _change_the_rules(copied)
        return copied

    with monkeypatch.context() as patch:
        patch.setattr(pour_step.input_prep, "_copy_project", copy_with_other_rules)
        result = refused("revision")
    assert result["status"] == "incomplete", result
    assert result["reason"].startswith("the carried revision's grade is incomplete: rules changed since pinning")
    assert result["candidate_grade"]["incomplete_reasons"] == []

    # 3. After its reload check the revision gets one more track. The pour still passes the fill and connectivity
    #    checks, so only the comparison of the two grades refuses it. One track is too thin and joins nothing
    #    new (a violation more, the same open items), the other joins two VCC pads (an open item less, no violation).
    def lists(result: dict, key: str) -> list:
        return [sorted(map(describe, result[grade][key])) for grade in ("candidate_grade", "revision_grade")]

    for name, track, differs, equal in (
        ("violation", _SEGMENT.format(140, 95, 143, 95, 3, 1).replace("(width 0.25)", "(width 0.01)"), "violations", "unconnected"),
        ("open", _SEGMENT.format(147.5, 85.5, 149.05, 92, 1, 2), "unconnected", "violations"),
    ):
        def grade_a_changed_revision(pcb, track=track, **kwargs):
            if Path(pcb).parent.name.startswith(".o.tmp-"):
                add_nodes(Path(pcb), [track])
            return grade(pcb, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(gate, "verify_board", grade_a_changed_revision)
            result = refused(name)
        assert result["status"] == "rejected", result
        assert "grades differently from the candidate" in result["reason"]
        assert result["revision_grade"]["incomplete_reasons"] == []
        candidate, revision = lists(result, differs)
        assert candidate != revision
        candidate, revision = lists(result, equal)
        assert candidate == revision


def test_fill_islands_joined_only_by_a_pad_are_incomplete(tmp_path):
    """A rule area without copper pour cuts the F.Cu fill in two; only D1 pad 1, which sticks out of it on both
    sides, joins the halves. A GND copper line in each half makes it an item KiCad lists (a lone fill
    island is not). Every grade is free of GND items and every pad would be proven, so only the control
    run (no pad attached) sees that the fill is in two pieces."""
    board = build_board(tmp_path / "proj")
    strip = [(154.43, 77.0), (155.03, 77.0), (155.03, 98.0), (154.43, 98.0)]
    add_nodes(board, [
        '(zone (net 0) (net_name "") (layer "F.Cu") (uuid "00000000-0000-4000-8000-000000005900") '
        "(hatch edge 0.5) (connect_pads (clearance 0)) (min_thickness 0.1) "
        "(keepout (tracks allowed) (vias allowed) (pads allowed) (copperpour not_allowed) (footprints allowed)) "
        "(fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) "
        f"(polygon (pts {' '.join(f'(xy {x} {y})' for x, y in strip)})))",
        *(f'(gr_line (start {x} 80) (end {x + 1} 80) (stroke (width 0.25) (type solid)) (layer "F.Cu") (net 3) '
          f'(uuid "00000000-0000-4000-8000-000000005{x}"))' for x in (138, 158)),
    ])
    result = _confirm(board, gate.snapshot_rules(board), tmp_path / "o", make_fake_router(zones=[F_CU_POUR]))
    assert result["status"] == "incomplete", result
    assert "with no pad attached" in result["reason"]
    assert result["connectivity"]["positions_verified"] is True
    assert not [u for u in result["revision_grade"]["unconnected"] if u["net"] == "GND"]
    assert not (tmp_path / "o").exists()


def test_a_pour_whose_via_cuts_another_nets_copper_is_rejected(tmp_path):
    """The board joins two VCC pads by a narrow VCC zone on B.Cu; a GND via the router adds with the pour
    cuts through it. The candidate then has an open VCC connection the original did not have."""
    board = build_board(tmp_path / "proj")
    add_nodes(board, [
        # VCC: J1 pad 1 (through-hole) and a VCC via with a track to R1 pad 1, joined by a 1 mm strip on B.Cu
        '(via (at 146 86.23) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1) '
        '(uuid "00000000-0000-4000-8000-000000005910"))',
        _SEGMENT.format(146, 86.23, 147.5, 85.5, 1, 11),
        '(zone (net 1) (net_name "VCC") (layer "B.Cu") (uuid "00000000-0000-4000-8000-000000005912") '
        "(hatch edge 0.5) (connect_pads yes (clearance 0.2)) (min_thickness 0.1) "
        "(fill yes (thermal_gap 0.2) (thermal_bridge_width 0.2)) "
        "(polygon (pts (xy 140.5 85.83) (xy 146.5 85.83) (xy 146.5 86.63) (xy 140.5 86.63))))",
    ])

    def add_the_via(board_):
        from kicad_tools.sexp import parse_string

        board_._sexp.append(parse_string(
            '(via (at 143.5 86.23) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 3) '
            '(uuid "00000000-0000-4000-8000-000000005913"))'
        ))

    result = _confirm(
        board, gate.snapshot_rules(board), tmp_path / "o", make_fake_router(zones=[F_CU_POUR], edit=add_the_via)
    )
    assert result["status"] == "rejected", result
    assert "introduced an unconnected item on net VCC" in result["reason"]
    assert "plane net" not in result["reason"] and "violation" not in result["reason"]  # the open item alone refuses
    assert not (tmp_path / "o").exists()
