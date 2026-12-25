"""One test point that KiCad's DRC faults no longer stops the others (issue 579, confirm_testpoint_placement), with real kicad-cli."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from tests.test_testpoint_placement import SIGNAL, _ready, _refused, at, board, part, propose, seg, tp, uid

from boardproof import kicad_cli, write_layer
from boardproof import testpoint_placement as tpp

SHORT = seg("OTHER", (148, 94), (148.2, 94))  # room for one test point
# a silkscreen line of TP2 that reaches the bare pad of U9, 2.5 mm away, outside both courtyards
LINE = f'(fp_line (start 1.2 0) (end 2.6 0) (stroke (width 0.15) (type solid)) (layer "F.SilkS") (uuid "{uid("line")}"))'
BARE = part("U9", (151, 94), f'(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask") (uuid "{uid("U9/p")}"))'
            f' (fp_rect (start -0.6 -0.6) (end 0.6 0.6) (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd") (uuid "{uid("U9/c")}"))')


def silk_board(tmp_path: Path, *extra) -> Path:
    pcb = board(tmp_path, SIGNAL, SHORT, BARE, *extra)
    pro = pcb.with_suffix(".kicad_pro")
    data = json.loads(pro.read_text(encoding="utf-8"))
    data["board"]["design_settings"].setdefault("rule_severities", {})["silk_over_copper"] = "error"
    write_layer.save_project(data, pro)
    return pcb


def test_only_the_test_point_a_silkscreen_error_names_stays(tmp_path: Path) -> None:
    pcb = silk_board(tmp_path, tp("TP1", "SIG"), tp("TP2", "OTHER", (205, 60), more=LINE))
    source = pcb.read_bytes()
    found = propose(pcb, tmp_path)
    assert [m["reference"] for m in found["moves"]] == ["TP1", "TP2"], found
    done = tpp.confirm_testpoint_placement(pcb, found["revision_token"])
    assert done["status"] == "placed" and [m["reference"] for m in done["placed"]] == ["TP1"], done
    [row] = done["without_room"]
    assert (row["reference"], row["net"], row["uuid"], row["findings"][0]["type"]) == ("TP2", "OTHER", uid("TP2"), "silk_over_copper")
    out = Path(done["output_pcb"])
    assert at(out, "TP2") == (205, 60) and list(at(out, "TP1")) == found["moves"][0]["to"]
    assert not [v for v in kicad_cli.run_drc(out)["violations"] if v["type"] == "silk_over_copper"]
    assert pcb.read_bytes() == source


def test_when_every_test_point_is_named_nothing_is_written(tmp_path: Path) -> None:
    pcb = silk_board(tmp_path, tp("TP2", "OTHER", more=LINE))
    source = pcb.read_bytes()
    done = tpp.confirm_testpoint_placement(pcb, propose(pcb, tmp_path)["revision_token"])
    assert (done["ok"], done["code"]) == (False, "write_not_verified") and "every test point that was left" in done["reason"], done
    assert "leave_out" not in done and not (tmp_path / "out").exists() and pcb.read_bytes() == source


@pytest.fixture
def swapped(tmp_path: Path) -> tuple[Path, dict]:
    """TP2 (faulted) stands beside the only place of TP3, in its courtyard; TP1 has nothing to do with either."""
    pcb = silk_board(tmp_path, seg("LED_ANODE", (143, 94), (143.2, 94)), tp("TP1", "SIG"), tp("TP2", "OTHER", (143.1, 95), more=LINE), tp("TP3", "LED_ANODE", (210, 60)))
    found = propose(pcb, tmp_path)
    assert sorted(m["reference"] for m in found["moves"]) == ["TP1", "TP2", "TP3"], found
    return pcb, found


def test_a_test_point_whose_new_place_stays_taken_is_left_out_too(tmp_path: Path, swapped) -> None:
    pcb, found = swapped
    done = tpp.confirm_testpoint_placement(pcb, found["revision_token"])
    assert done["status"] == "placed" and [m["reference"] for m in done["placed"]] == ["TP1"], done
    assert [r["reference"] for r in done["without_room"]] == ["TP2", "TP3"]
    assert "no longer free" in done["without_room"][1]["reason"] and at(Path(done["output_pcb"]), "TP3") == (210, 60)


def test_a_source_that_changes_between_two_rounds_is_refused(tmp_path: Path, swapped) -> None:
    pcb, found = swapped
    runs = []

    def drc(path: Path) -> dict:
        runs.append(path)
        if len(runs) == 2:
            root = write_layer.load(pcb)
            root.append(parse_string(SIGNAL[0].replace("(net 4)", '(net "SIG")').replace(uid("SIG(138, 80)(150, 80)F.Cu"), uid("late"))))
            write_layer.save(root, pcb)
        return kicad_cli.run_drc(path)
    done = tpp.confirm_testpoint_placement(pcb, found["revision_token"], drc=drc)
    assert done["status"] == "error" and "changed since the proposal" in done["reason"] and not (tmp_path / "out").exists(), done
    assert [r["reference"] for r in done["left_out_before"]] == ["TP2"]


def test_who_a_finding_names(tmp_path: Path) -> None:
    root = write_layer.load(board(tmp_path, tp("TP1", "SIG"), tp("TP2", "SIG", (210, 60), more=LINE), tp("TP3", "SIG", (220, 60))))
    moves = [{"uuid": uid("TP1"), "via_uuid": uid("v"), "track_uuid": uid("t")}, {"uuid": uid("TP2")}]

    def named(*findings: list[str], **more) -> list[str]:
        new = [{"type": "t", "description": "d", "items": [{"uuid": uid(tag), "description": tag} for tag in tags], **more} for tags in findings]
        return list(tpp._named_by(new, root, moves))
    assert named(["TP1/p"]) == named(["v", "x"]) == named(["t"]) == named(["TP1/r"]) == [uid("TP1")]
    assert named(["TP1", "line"]) == [uid("TP2")]  # one of two is enough
    assert named(["TP1"], ["TP1", "line"]) == named(["TP1", "line"], ["TP1"]) == [uid("TP1")]
    assert named(["TP3/p"]) == named(["x"]) == named(["TP1/p"], shared_uuid=True) == []


def test_the_via_and_the_track_of_a_plan_are_checked_where_they_stand(tmp_path: Path) -> None:
    via = f'(via (at 142 94) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 4) (uuid "{uid("v")}"))'
    track = seg("SIG", (140.8, 94), (142, 94))
    for i, (extra, fits) in enumerate([([], True), ([tp("TP2", "SIG", (142.9, 94))], False), ([seg("OTHER", (141.2, 90), (141.2, 93.7))], False)]):
        pcb = board(tmp_path / str(i), tp("TP1", "SIG", (140.8, 94)), via, track, *extra)
        here = tpp._Board(pcb, write_layer.load(pcb))
        [one] = [here.testpoint(p, {})[0] for p in here.parts if p.reference == "TP1"]
        assert here.via_fits(one, uid("v"), uid("SIG(140.8, 94)(142, 94)F.Cu")) is fits, i


def test_a_via_that_does_not_fit_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb, found, before = _ready(tmp_path)
    monkeypatch.setattr(tpp._Board, "via_fits", lambda *_a: False)
    done = tpp.confirm_testpoint_placement(pcb, found["revision_token"])
    _refused(tmp_path, pcb, before, done, "do not fit")
    assert [m["item"] for m in done["mismatches"]["items"]] == ["TP2"]


@pytest.mark.parametrize("while_moved", [True, False])
def test_a_finding_that_names_no_moved_test_point_beside_one_that_does(tmp_path: Path, while_moved: bool) -> None:
    pcb = silk_board(tmp_path, tp("TP1", "SIG"), tp("TP2", "OTHER", (205, 60), more=LINE))
    other = {"type": "starved_thermal", "severity": "error", "description": "d", "items": [{"uuid": uid("U9/p"), "description": "pad", "pos": {"x": 151, "y": 94}}]}
    runs = []

    def drc(path: Path) -> dict:
        runs.append(path)
        report = kicad_cli.run_drc(path)
        moved = at(path, "TP1") != (200, 60) and (at(path, "TP2") != (205, 60) or not while_moved)
        return report | {"violations": [*report["violations"], *([other] if moved else [])]}
    done = tpp.confirm_testpoint_placement(pcb, propose(pcb, tmp_path)["revision_token"], drc=drc)
    assert len(runs) == 4
    if while_moved:  # it went with TP2
        assert done["status"] == "placed" and [r["reference"] for r in done["without_room"]] == ["TP2"], done
    else:
        assert done["code"] == "write_not_verified" and "None of them names a moved test point" in done["reason"] and not (tmp_path / "out").exists(), done
        assert [r["reference"] for r in done["left_out_before"]] == ["TP2"]


def test_a_finding_on_a_shared_uuid_leaves_nobody_out_and_says_why(tmp_path: Path) -> None:
    twin = seg("VCC", (140, 91), (142, 91))[0].replace(uid("VCC(140, 91)(142, 91)F.Cu"), uid("U9/p"))
    pcb = silk_board(tmp_path, twin, tp("TP1", "SIG"), tp("TP2", "OTHER", (205, 60), more=LINE))
    source = pcb.read_bytes()
    done = tpp.confirm_testpoint_placement(pcb, propose(pcb, tmp_path)["revision_token"])
    assert done["code"] == "write_not_verified" and "two items of the board share" in done["reason"], done
    assert "names a moved" not in done["reason"] and "nobody is left out for such a finding" in done["reason"]
    assert pcb.read_bytes() == source and not (tmp_path / "out").exists()
