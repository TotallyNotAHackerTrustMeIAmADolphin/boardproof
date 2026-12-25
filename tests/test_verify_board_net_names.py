"""``verify_board`` names the net of an open link as the board file does, and says when it cannot (issue 605).

The rule for reading a report item is ``report_nets.BoardNets`` (tests/test_report_nets.py); here it is seen through the gate,
with the real kicad-cli unless a test needs a report KiCad does not write.
"""

from __future__ import annotations

import importlib.util
import shutil
from pathlib import Path

import pytest

from boardproof import checkpoint, kicad_cli, net_groups, rung_runner, via_reduction, write_layer
from boardproof import footprint_library_update as flu
from boardproof import verify_board as gate
from tests.test_report_nets import _board

PROJECT = Path(__file__).parent / "fixtures" / "verify_pass_base" / "verify_pass_base.kicad_pro"
ALIKE = ["A{slash}B", "A/B"]


def _grade(pcb: Path, **kw) -> dict:
    return gate.verify_board(pcb, parity="not_applicable", parity_reason="fixture", **kw)


def _without_pad_uuids(pcb: Path) -> Path:
    root = write_layer.load(pcb)
    for footprint in root.find_all("footprint"):
        for pad in footprint.find_all("pad"):
            pad.children[:] = [c for c in pad.children if c.is_atom or c.name != "uuid"]
    write_layer.save(root, pcb)
    return pcb


def _joined(pcb: Path, row: int) -> Path:
    """The two pads of one net of ``_board`` joined by a track."""
    root = write_layer.load(pcb)
    net = root.find_all("footprint")[2 * row].find("pad").find("net").values[0]
    y = 10 + 3 * row
    root.append(write_layer.SExp.list(
        "segment", write_layer.SExp.list("start", 10, y), write_layer.SExp.list("end", 20, y), write_layer.SExp.list("width", 0.25),
        write_layer.SExp.list("layer", write_layer.string("F.Cu")), write_layer.SExp.list("net", write_layer.string(net)),
        write_layer.SExp.list("uuid", write_layer.string("00000000-0000-4000-8000-ffffffffffff"))))
    write_layer.save(root, pcb)
    return pcb


def test_the_gate_gives_the_names_of_the_board_file(tmp_path: Path) -> None:
    names = ["A{slash}GND", "I[J", "D[0]", "VCC", *ALIKE]  # the last two print alike: the pads' uuids tell them apart
    result = _grade(_board(tmp_path / "b.kicad_pcb", names))
    assert result["verdict"] == "FAIL"
    assert sorted(u["net"] for u in result["unconnected"]) == sorted(names)
    assert not any("net_uncertain" in u for u in result["unconnected"])
    assert not any("net could not be determined" in r for r in result["incomplete_reasons"])


def test_the_gate_says_when_two_nets_print_alike_and_no_uuid_tells_them_apart(tmp_path: Path) -> None:
    result = _grade(_without_pad_uuids(_board(tmp_path / "b.kicad_pcb", [*ALIKE, "C{slash}D"])))
    assert result["verdict"] == "FAIL"
    rows = [(u["net"], u.get("net_uncertain", False)) for u in result["unconnected"]]
    assert sorted(rows, key=str) == [("C{slash}D", False), (None, True), (None, True)], rows
    assert any("net could not be determined for 2 unconnected item(s)" in r for r in result["incomplete_reasons"])


def test_links_of_nets_that_cannot_be_told_stay_apart_across_runs(tmp_path: Path) -> None:
    """Two pads on both sides of one place: a run that lists one link and a run that lists the other are two links."""
    pcb = _board(tmp_path / "b.kicad_pcb", ["VCC"])
    where = {"x": 1.0, "y": 1.0}
    runs = [{"violations": [], "schematic_parity": [], "ignored_checks": [], "unconnected_items": [
        {"type": "unconnected_items", "severity": "error", "items": [{"uuid": "x", "description": f"Pad 1 [{n}] of R1", "pos": where}]}]}
        for n in ("P", "Q", "Q")]

    def drc(*_a, **_k) -> dict:
        return runs.pop(0)

    result = _grade(pcb, drc=drc)
    assert result["verdict"] == "FAIL" and result["unstable"] is True
    assert [u["net"] for u in result["unconnected"]] == [None, None]


def _tracks_of_another_net(tmp_path: Path, extra: list[tuple[int, str]]) -> dict:
    """The gate on two pads of GND, each with a track that the file puts on VCC, and ``extra`` tracks (x, uuid) of VCC elsewhere."""
    pcb = _board(tmp_path / "b.kicad_pcb", ["GND", "VCC"])
    root = write_layer.load(pcb)
    ends = "00000000-0000-4000-8000-ffffffffff"
    for x, to, y, uid in [(10, 13, 10, ends + "10"), (20, 17, 10, ends + "20"), *((x, x + 1, 40, uid) for x, uid in extra)]:
        root.append(write_layer.SExp.list(
            "segment", write_layer.SExp.list("start", x, y), write_layer.SExp.list("end", to, y),
            write_layer.SExp.list("width", 0.25), write_layer.SExp.list("layer", write_layer.string("F.Cu")),
            write_layer.SExp.list("net", write_layer.string("VCC")), write_layer.SExp.list("uuid", write_layer.string(uid))))
    write_layer.save(root, pcb)
    return _grade(pcb)


def _link_of_tracks(result: dict) -> dict:
    return next(u for u in result["unconnected"] if all("Track" in i["description"] and "[GND]" in i["description"] for i in u["items"]))


def test_a_uuid_whose_net_kicad_changes_does_not_name_the_net(tmp_path: Path) -> None:
    """The file puts a track on VCC that touches a pad of GND: KiCad counts it on GND, and so does the gate."""
    result = _tracks_of_another_net(tmp_path, [])
    assert len(result["net_differences"]) == 2, result["net_differences"]
    assert _link_of_tracks(result)["net"] == "GND"


def test_no_uuid_names_a_net_when_kicads_nets_were_not_compared(tmp_path: Path) -> None:
    twice = "00000000-0000-4000-8000-eeeeeeeeeeee"
    result = _tracks_of_another_net(tmp_path, [(30, twice), (40, twice)])
    assert result["net_propagation_checked"] is False and result["net_differences"] == []
    assert _link_of_tracks(result)["net"] == "GND"


def test_a_link_only_the_stored_fill_shows_has_the_name_of_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _board(tmp_path / "b.kicad_pcb", ["A{slash}GND"])
    clean = {"violations": [], "schematic_parity": [], "ignored_checks": [], "unconnected_items": []}
    link = {"type": "unconnected_items", "severity": "error", "items": [{"uuid": "x", "description": "Pad 1 [A/GND] of R1", "pos": {"x": 1.0, "y": 1.0}}]}
    monkeypatch.setattr(gate, "stored_fill_report", lambda _p: {"status": "present", "problems": [], "zones": [{"filled_layers": ["F.Cu"]}]})
    monkeypatch.setattr(gate, "stored_fill_comparison", lambda *_a, **_k: {"status": "matches"})
    result = _grade(pcb, drc=lambda _p, *, refill_zones, **_k: clean if refill_zones else {**clean, "unconnected_items": [link]})
    assert [(u["net"], u.get("stored_fill_only")) for u in result["unconnected"]] == [("A{slash}GND", True)]


def test_a_board_whose_nets_cannot_be_read_names_no_net_and_never_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from boardproof import report_nets

    def broken(*_a, **_k):
        raise ValueError("no net form")

    monkeypatch.setattr(report_nets.BoardNets, "of_board", broken)
    result = _grade(_board(tmp_path / "b.kicad_pcb", ["VCC"]))
    assert result["verdict"] == "FAIL" and [(u["net"], u["net_uncertain"]) for u in result["unconnected"]] == [(None, True)]
    assert any("no net form" in n for n in result["notes"]), result["notes"]


# --- the two comparisons ---------------------------------------------------------------------------------------------


def _swapped(tmp_path: Path, uuids: bool) -> list[Path]:
    """Two boards: on the first only A{slash}B is open, on the second only A/B. Both reports print one open link of ``[A/B]``."""
    sides = []
    for name, joined in (("before", 1), ("after", 0)):
        (tmp_path / name).mkdir()
        shutil.copyfile(PROJECT, tmp_path / name / "b.kicad_pro")
        pcb = _joined(_board(tmp_path / name / "b.kicad_pcb", ALIKE), joined)
        sides.append(pcb if uuids else _without_pad_uuids(pcb))
    return sides


@pytest.mark.parametrize("uuids", [True, False], ids=["told-apart", "refused"])
def test_via_reduction_keeps_nets_apart_that_print_alike(tmp_path: Path, uuids: bool) -> None:
    grades = [_grade(p, baseline=gate.snapshot_rules(p)) for p in _swapped(tmp_path, uuids)]
    assert [len(g["unconnected"]) for g in grades] == [1, 1]
    worse = via_reduction._worse(*grades)
    if uuids:
        assert worse == ["unconnected items on net A/B: 0 -> 1"]
    else:
        assert any("net could not be determined" in w for w in worse), worse


@pytest.mark.parametrize("uuids", [True, False], ids=["told-apart", "refused"])
def test_the_library_update_keeps_nets_apart_that_print_alike(tmp_path: Path, uuids: bool) -> None:
    sides = _swapped(tmp_path, uuids)
    roots = [write_layer.load(p) for p in sides]
    reports = [kicad_cli.run_drc(p, refill_zones=False) for p in sides]
    if not uuids:
        with pytest.raises(checkpoint.NotVerified, match="unconnected items of the DRC report are unreadable"):
            flu._open_links(reports[0], sides[0], roots[0])
        return
    links = [flu._open_links(r, p, root) for r, p, root in zip(reports, sides, roots, strict=True)]
    assert [{n: g.links for n, g in side.items()} for side in links] == [{"A{slash}B": 1}, {"A/B": 1}]
    with pytest.raises(checkpoint.NotVerified, match="A/B 0 before, 1 after"):
        net_groups.refuse_opened(*links, sides[1].name)


# --- the readers of unconnected[].net --------------------------------------------------------------------------------


def _eval(name: str):
    path = Path(__file__).parents[1] / "evals" / "rung2" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_net_names_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_readers_take_a_link_without_a_known_net() -> None:
    links = [{"net": n, "items": []} for n in (None, "GND", None)]
    assert rung_runner._unconnected_net_names({"unconnected": links}) == ["GND"]
    graded = {k: [] for k in ("incomplete_reasons", "violations", "warnings")}
    graded |= {"verdict": "FAIL", "unstable": False, "list_complete": True, "runs": 3, "unconnected": links}
    want = {"GND": 1, "(net not known)": 2}
    assert _eval("measure_input_floor").summarize(graded)["unconnected_per_net"] == want
    assert _eval("record_first_batch").per_net(links) == want
