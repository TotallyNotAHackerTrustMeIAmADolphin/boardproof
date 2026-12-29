"""``width_paths`` of confirm_zone_outline_edits and confirm_testpoint_placement: a power path that the write made
narrower is named in the answer (GitHub issue 666). The comparison itself is tested in tests/test_copper_width_compare.py.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from boardproof import checkpoint, copper_width_compare as cmp, testpoint_placement as tpp, zone_outline_edit as zo
from tests.test_copper_width import ENDS, GND, VCC, board, seg, smd, stub_refill, tht
from tests.test_copper_width_compare import ARC, TRACK
from tests.test_zone_fill_pieces import zone

PATHS = {"nets": ["VCC"], "pads": ["J1.1", "J2.1"]}
CAP = 10**9


def lane(tmp_path: Path, *more: str) -> Path:
    """A 10 mm VCC lane between two pads with a solid connection. Its zone has no stored fill: the source is stale."""
    ends = [smd(ref, x, 80).replace("(size 1.0 1.0)", "(size 1.0 1.0) (zone_connect 2)") for ref, x in (("J1", 100), ("J2", 120))]
    return board(tmp_path, *ends, zone(net=(VCC, "VCC"), outline=(92, 75, 128, 85)), *more)


def narrower(answer: dict) -> dict:
    found = answer["copper_width"]
    assert found["status"] == "measured" and found["counts_by_kind"] == {"narrower": 1}, found
    [path] = found["paths"]
    return path


def test_an_outline_edit_names_the_path_it_narrows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub_refill(monkeypatch)  # the comparison's own second refill only: both fills it compares are KiCad's
    pcb = lane(tmp_path)
    [node] = zo._read_zones(zo.write_layer.load(pcb))
    cut = {"uuid": node["uuid"], "cut_rect": {"x": 109, "y": 75, "width": 2, "height": 3}}
    token = zo.propose_zone_outline_edits(pcb, [cut], output_dir=tmp_path / "out")["revision_token"]
    refused = zo.confirm_zone_outline_edits(pcb, token, {"nets": []})
    assert refused["status"] == "error" and refused["reason"].startswith("width_paths: nets") and not (tmp_path / "out").exists()
    source = pcb.read_bytes()
    done = zo.confirm_zone_outline_edits(pcb, token, PATHS)  # the refusal kept the token
    assert done["status"] == "edited", done
    path = narrower(done)
    assert path["before_mm"] == pytest.approx(10, abs=0.1) and path["difference_mm"] == pytest.approx(-3, abs=0.1)
    assert abs(path["place"]["x_mm"] - 110) < 2 and pcb.read_bytes() == source


def test_a_test_point_placed_in_a_lane_names_the_path_it_narrows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub_refill(monkeypatch)  # the comparison's own second refill only: both fills it compares are KiCad's
    under = seg((109, 80), (111, 80), 1.0, layer="B.Cu", net=GND)
    pcb = lane(tmp_path, under, tht("TP1", 110, 95, net=(GND, "GND")))
    found = tpp.propose_testpoint_placement(pcb, ["TP1"], output_dir=tmp_path / "out")
    assert found["status"] == "proposed", found
    refused = tpp.confirm_testpoint_placement(pcb, found["revision_token"], {"nets": ["VCC"], "pads": ["J1.1"]})
    assert refused["status"] == "error" and refused["reason"].startswith("width_paths: pads") and not (tmp_path / "out").exists()
    done = tpp.confirm_testpoint_placement(pcb, found["revision_token"], PATHS)
    assert done["status"] == "placed", done
    path = narrower(done)
    assert path["difference_mm"] < -4 and (path["near"][0]["item"], path["near"][0]["same_before"]) == ("pad TP1.1", False)


@pytest.mark.parametrize(("given", "reason"), [
    (["VCC"], "must be an object"), ({"nets": ["VCC"], "pad": ["J1.1", "J2.1"]}, "did you mean 'pads'"), ({"pads": ["J1.1", "J2.1"]}, "nets must be")])
def test_paths_that_cannot_be_used_are_refused_by_name(given: object, reason: str) -> None:
    assert reason in cmp.width_paths_problem(given)


def test_the_tool_text_sends_a_failed_comparison_to_a_refilled_source() -> None:
    """The refilled copy is gone after the call, and compare_copper_width does not measure a stale fill."""
    assert "ask compare_copper_width with a copy of the source whose zones were refilled" in cmp.WIDTH_PATHS_SENTENCE


def proposal_token(src: Path) -> str:
    """A token as the server issues one (it ends in the code fingerprint since issue 723): never written by hand."""
    with checkpoint.reading():  # a token is issued only for a project hashed before it was read (issue 772)
        checkpoint.mark_read(src)
        return checkpoint.Pending(clock=time.monotonic).issue(src, {})


def widths(src: Path, revision: Path, fill=lambda pcb: None, paths: dict | None = PATHS) -> dict:
    return cmp.revision_widths(src, proposal_token(src), revision, paths, fill, max_bytes=CAP)


def test_no_paths_ask_for_nothing_and_what_is_not_measured_is_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub_refill(monkeypatch)
    src, revision = board(tmp_path / "a", *ENDS, TRACK), board(tmp_path / "b", *ENDS, TRACK, ARC)
    assert cmp.width_paths_problem(None) is None and widths(src, revision, paths=None) == {}
    found = widths(src, revision)["copper_width"]
    assert found["status"] == "incomplete" and found["counts_by_kind"] == {"unknown": 1}


def test_a_failed_refill_or_a_source_that_changed_is_an_error_in_copper_width_only(tmp_path: Path) -> None:
    src, revision = board(tmp_path / "a", *ENDS, TRACK), board(tmp_path / "b", *ENDS, TRACK)

    def broken(pcb: Path) -> None:
        raise RuntimeError("no kicad-cli")

    failed = widths(src, revision, broken)["copper_width"]
    assert failed["status"] == "error" and "no kicad-cli" in failed["reason"] and "paths" not in failed
    token = proposal_token(src)
    malformed = cmp.revision_widths(src, token.rsplit("-", 1)[0], revision, PATHS, lambda pcb: None, max_bytes=CAP)["copper_width"]
    assert malformed["status"] == "error" and "token is malformed" in malformed["reason"]
    src.write_bytes(src.read_bytes() + b"\n")
    changed = cmp.revision_widths(src, token, revision, PATHS, lambda pcb: None, max_bytes=CAP)["copper_width"]
    assert changed["status"] == "error" and "changed during the call" in changed["reason"]
