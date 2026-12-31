"""propose_stitching_vias / confirm_stitching_vias (GitHub issue 296) on the island board of test_zone_islands (real kicad-cli)."""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import checkpoint, drc_compare, kicad_cli, stitching_vias as sv, write_layer, zone_islands
from tests.test_zone_islands import _pour, island_board

ZONE_B = "00000000-0000-4000-8000-0000000000e2"


def _propose(tmp_path: Path) -> tuple[Path, dict, bytes]:
    pcb = island_board(tmp_path)
    proposal = sv.propose_stitching_vias(pcb, ["GND"], output_dir=tmp_path / "out")
    assert proposal["status"] == "proposed", proposal
    return pcb, proposal, pcb.read_bytes()


def _second(hook):
    """A seam wrapper that calls ``hook`` on the copy after the second real call (the one after the vias)."""
    calls = []

    def run(pcb, real):
        out = real(pcb)
        calls.append(pcb)
        if len(calls) == 2:
            out = hook(pcb, out)
        return out
    return calls, run


def _refused(tmp_path: Path, pcb: Path, before: bytes, done: dict, reason: str) -> None:
    assert done["ok"] is False and done["code"] == "write_not_verified", done
    assert reason in done["reason"], done
    assert pcb.read_bytes() == before
    assert not (tmp_path / "out").exists()


def test_propose_lists_the_via_and_writes_nothing(tmp_path: Path) -> None:
    pcb, proposal, before = _propose(tmp_path)
    [via] = proposal["vias"]
    assert via["net"] == "GND" and via["area_layer"] == "B.Cu" and 145 < via["x"] < 153 and 81 < via["y"] < 91
    assert via["layers"] == ["F.Cu", "B.Cu"] and via["size"] == 0.6 and via["drill"] == 0.3
    assert pcb.read_bytes() == before and not (tmp_path / "out").exists()


def test_confirm_places_the_via_refills_and_the_area_is_gone(tmp_path: Path) -> None:
    pcb, proposal, before = _propose(tmp_path)
    done = sv.confirm_stitching_vias(pcb, proposal["revision_token"])
    assert done["status"] == "stitched", done
    assert pcb.read_bytes() == before
    out = Path(done["output_pcb"])
    [via] = [n for n in write_layer.load(out).children if not n.is_atom and n.name == "via"]
    assert [float(v) for v in via.find("at").values] == [proposal["vias"][0]["x"], proposal["vias"][0]["y"]]
    assert any(k.startswith(ZONE_B) and g > 30 for k, g in done["fill_area_gained_mm2"].items()), done
    assert zone_islands.find_cut_off_zone_areas(out, ["GND"])["status"] == "none_found"
    assert "not a routing or done claim" in done["note"]
    assert sv.confirm_stitching_vias(pcb, proposal["revision_token"])["status"] == "error"  # single use


def test_nothing_to_do_without_a_cut_off_area(tmp_path: Path) -> None:
    result = sv.propose_stitching_vias(island_board(tmp_path, ring=None), ["GND"])
    assert result["status"] == "nothing_to_do" and result["revision_token"] is None


def test_a_via_that_does_not_read_back_exactly_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb, proposal, before = _propose(tmp_path)
    real = sv._via_node
    monkeypatch.setattr(sv, "_via_node", lambda v, net, uid: real(v | {"x": v["x"] + 0.01}, net, uid))
    _refused(tmp_path, pcb, before, sv.confirm_stitching_vias(pcb, proposal["revision_token"]), "do not read back")


@pytest.mark.parametrize("field", ["size", "drill", "layers", "net"])
def test_each_via_token_is_compared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    pcb, proposal, before = _propose(tmp_path)
    real_read = sv._read_via
    wrong = {"size": 0.7, "drill": 0.2, "layers": ["B.Cu", "F.Cu"], "net": "VCC"}[field]
    monkeypatch.setattr(sv, "_read_via", lambda node, table: real_read(node, table) | {field: wrong})
    _refused(tmp_path, pcb, before, sv.confirm_stitching_vias(pcb, proposal["revision_token"]), "do not read back")


def test_an_extra_via_is_refused(tmp_path: Path) -> None:
    pcb, proposal, before = _propose(tmp_path)

    def extra(copy, out):
        root = write_layer.load(copy)
        root.append(parse_string('(via (at 140 80) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "GND") (uuid "00000000-0000-4000-8000-00000000abcd"))'))
        write_layer.save(root, copy)
        return out
    _calls, run = _second(extra)
    done = sv.confirm_stitching_vias(pcb, proposal["revision_token"], fill=lambda p: run(p, kicad_cli.refill_and_save))
    _refused(tmp_path, pcb, before, done, "via count")


def test_a_shrunk_fill_area_is_refused(tmp_path: Path) -> None:
    pcb, proposal, before = _propose(tmp_path)

    def shrink(copy, out):
        root = write_layer.load(copy)
        zone = next(n for n in root.children if not n.is_atom and n.name == "zone")
        zone.children.remove(zone.find_all("filled_polygon")[-1])
        write_layer.save(root, copy)
        return out
    _calls, run = _second(shrink)
    done = sv.confirm_stitching_vias(pcb, proposal["revision_token"], fill=lambda p: run(p, kicad_cli.refill_and_save))
    _refused(tmp_path, pcb, before, done, "shrank")


def test_a_loss_of_fill_is_not_made_up_for_by_a_zone_with_the_same_uuid(tmp_path: Path) -> None:
    small = _pour("B.Cu", 2).replace("(hatch", "(priority 1) (hatch")
    for corner, moved in (("160 79", "142 79"), ("160 96", "142 84"), ("137 96", "137 84")):
        small = small.replace(f"(xy {corner})", f"(xy {moved})")
    pcb = island_board(tmp_path, extra=(small,))
    proposal = sv.propose_stitching_vias(pcb, ["GND"], output_dir=tmp_path / "out")

    def shrink(copy, out):  # the via itself gives the large zone the area inside the ring
        root = write_layer.load(copy)
        little = min((n for n in root.children if not n.is_atom and n.name == "zone" and str(n.find("uuid").values[0]) == ZONE_B),
                     key=lambda n: len(write_layer.serialise(n)))
        little.find("filled_polygon").find("pts").children.pop()
        write_layer.save(root, copy)
        return out
    _calls, run = _second(shrink)
    before = pcb.read_bytes()
    done = sv.confirm_stitching_vias(pcb, proposal["revision_token"], fill=lambda p: run(p, kicad_cli.refill_and_save))
    _refused(tmp_path, pcb, before, done, "shrank")


def _drc_with(hook):
    _calls, run = _second(hook)
    return lambda p: run(p, kicad_cli.run_drc)


def test_a_new_drc_error_is_refused(tmp_path: Path) -> None:
    pcb, proposal, before = _propose(tmp_path)
    error = {"type": "clearance", "severity": "error", "description": "new", "items": [{"description": "via", "pos": {"x": 1, "y": 2}}]}
    drc = _drc_with(lambda copy, r: r | {"violations": [*r.get("violations", []), error]})
    _refused(tmp_path, pcb, before, sv.confirm_stitching_vias(pcb, proposal["revision_token"], drc=drc), "new error-level DRC")


def test_a_moved_drc_error_counts_as_new_and_a_warning_does_not(tmp_path: Path) -> None:
    item = [{"description": "via", "pos": {"x": 1, "y": 2}}]
    old = {"violations": [{"type": "clearance", "severity": "error", "description": "d", "items": item}]}
    moved = {"violations": [{"type": "clearance", "severity": "error", "description": "d", "items": [{"description": "via", "pos": {"x": 1, "y": 2.1}}]}]}
    warn = {"violations": [*old["violations"], {"type": "clearance", "severity": "warning", "description": "d", "items": item}]}
    pcb = island_board(tmp_path)

    def errors(report: dict) -> dict:
        return sv._measure(pcb, lambda _p: report | {"unconnected_items": []})["errors"]

    assert drc_compare.new_findings(errors(old), errors(moved), "b")
    assert not drc_compare.new_findings(errors(old), errors(warn), "b")
    with pytest.raises(checkpoint.NotVerified, match="unreadable"):
        drc_compare.new_findings(errors(old), errors({"violations": [{"severity": "error", "items": [{"description": "x"}]}]}), "b")


def test_more_unconnected_items_on_a_net_are_refused(tmp_path: Path) -> None:
    pcb, proposal, before = _propose(tmp_path)
    pair = {"type": "unconnected_items", "severity": "error", "description": "u",
            "items": [{"uuid": ZONE_B, "description": "zone", "pos": {"x": 1, "y": 1}}, {"uuid": ZONE_B, "description": "zone", "pos": {"x": 2, "y": 2}}]}
    drc = _drc_with(lambda copy, r: r | {"unconnected_items": [*r.get("unconnected_items", []), pair]})
    _refused(tmp_path, pcb, before, sv.confirm_stitching_vias(pcb, proposal["revision_token"], drc=drc), "unconnected items rose")


def test_fill_area_is_per_zone_and_layer() -> None:
    root = parse_string(
        '(kicad_pcb (zone (uuid "z") (filled_polygon (layer "F.Cu") (pts (xy 0 0) (xy 2 0) (xy 2 3) (xy 0 3)))'
        ' (filled_polygon (layer "F.Cu") (pts (xy 0 0) (xy 1 0) (xy 1 1))) (filled_polygon (layer "B.Cu") (pts (xy 0 0) (xy 1 0) (xy 1 1) (xy 0 1)))))')
    assert sv._fill_areas(root) == {"z F.Cu": 6.5, "z B.Cu": 1.0}


def _fills(*zones: tuple[float, int]) -> sv._Fills:
    """Zones with one uuid and net: the width of the fill (1 mm high; 0: none) and the priority of each."""
    return sv._zone_fills(parse_string("(kicad_pcb " + "".join(
        f'(zone (net "GND") (layer "F.Cu") (uuid "z") (priority {p}) (polygon (pts (xy 0 0) (xy 9 0) (xy 9 9)))'
        + (f' (filled_polygon (layer "F.Cu") (pts (xy 0 0) (xy {n} 0) (xy {n} 1) (xy 0 1)))' if n else "") + ")" for n, p in zones) + ")"))


@pytest.mark.parametrize(("before", "after", "rows"), [
    ([(5, 1), (4, 2)], [(8, 2), (4.5, 1)], [(5, 4.5, False), (4, 8, False)]),  # told apart by the priority
    ([(5, 1), (4, 1)], [(4, 1), (5, 1)], []),  # the same fills in another order
    ([(5, 1), (4, 1)], [(5, 1), (3, 1)], [(4, 3, False)]),
    ([(5, 1), (4, 1)], [(4.5, 1), (8, 1)], [(9, 12.5, True)]),  # 5 to 4.5 and 4 to 8, or 5 to 8 and 4 to 4.5
    ([(5, 1), (4, 1)], [(9.5, 1)], [(9, 9.5, True)]),  # one lost all its fill
    ([(5, 1), (0, 1)], [(0, 1), (6, 1)], [(5, 6, True)]),  # the one without fill is a zone too
    ([(5, 1), (0, 1)], [(5, 1), (3, 1)], [(0, 3, False)]),  # the first is there as before
    ([(5, 1), (4, 1)], [(6, 1), (7, 1)], [(9, 13, False)]),  # neither can have lost
], ids=["told-apart", "order", "one-shrank", "overtaken", "one-gone", "one-empty", "one-filled", "both-grew"])
def test_zones_that_share_a_uuid_are_compared_each_on_its_own(before: list, after: list, rows: list) -> None:
    assert [(c["before"], c["after"], c["loss_possible"]) for c in sv._fill_changes(_fills(*before), _fills(*after))] == rows


@pytest.mark.parametrize("emptied", [False, True], ids=["overtaken", "emptied"])
def test_zones_that_cannot_be_told_apart_are_refused_when_one_may_have_lost_fill(tmp_path: Path, emptied: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sv, "shared_uuid_refusal_of", lambda *_a: None)  # the DRC here is a fake; KiCad's names the twins (issue 901)
    pcb = island_board(tmp_path, extra=(_pour("B.Cu", 2).replace("(clearance 0.5)", "(clearance 0.8)"),))
    proposal = sv.propose_stitching_vias(pcb, ["GND"], output_dir=tmp_path / "out")
    before = pcb.read_bytes()

    widths = ((100, None), (None, 120)) if emptied else ((5, 4), (4.5, 8))
    calls = []

    def fill(copy):
        root = write_layer.load(copy)
        twins = [n for n in root.children if not n.is_atom and n.name == "zone" and str(n.find("uuid").values[0]) == ZONE_B]
        for zone, width in zip(twins, widths[len(calls)], strict=True):
            for old in zone.find_all("filled_polygon"):
                zone.children.remove(old)
            if width:
                zone.append(parse_string(f'(filled_polygon (layer "B.Cu") (pts (xy 0 0) (xy {width} 0) (xy {width} 1) (xy 0 1)))'))
        calls.append(copy)
        write_layer.save(root, copy)
    done = sv.confirm_stitching_vias(pcb, proposal["revision_token"], fill=fill,
                                     drc=lambda _p: {"violations": [], "unconnected_items": []})
    _refused(tmp_path, pcb, before, done, "cannot be told apart")


def test_a_layer_without_fill_before_is_not_listed_as_gained(tmp_path: Path) -> None:
    pcb, proposal, _before = _propose(tmp_path)
    fills = []

    def fill(copy):
        root = write_layer.load(copy)
        front = next(n for n in root.children if not n.is_atom and n.name == "zone")
        if not fills:
            fills.append(front.find("filled_polygon"))
            front.children.remove(fills[0])
        else:
            front.append(fills[0])
        write_layer.save(root, copy)
    done = sv.confirm_stitching_vias(pcb, proposal["revision_token"], fill=fill, drc=lambda _p: {"violations": [], "unconnected_items": []})
    assert done["status"] == "stitched" and done["fill_area_gained_mm2"] == {}, done


def test_tools_are_registered_without_a_seam() -> None:
    import inspect

    from boardproof.toolsets import verification

    src = inspect.getsource(verification)
    assert "def confirm_stitching_vias(pcb_path: str, revision_token: str)" in src
    assert "fill=" not in src.split("def confirm_stitching_vias")[1].split("mcp.add_tool")[0]


def test_a_missing_violations_list_is_refused(tmp_path: Path) -> None:
    pcb = island_board(tmp_path)
    for bad in ({}, {"violations": None}, {"violations": "x"}):
        with pytest.raises(checkpoint.NotVerified, match="unreadable"):
            sv._measure(pcb, lambda _p, bad=bad: bad | {"unconnected_items": []})


def test_a_list_kicad_cut_is_refused_before_and_after(tmp_path: Path) -> None:
    pcb, proposal, before = _propose(tmp_path)
    many = [{"type": "drill_out_of_range", "severity": "error", "description": "d", "items": [{"description": f"via {i}", "pos": {"x": i, "y": 2}}]} for i in range(199)]
    for drc in (lambda p: kicad_cli.run_drc(p) | {"violations": many}, _drc_with(lambda copy, r: r | {"violations": many})):
        done = sv.confirm_stitching_vias(pcb, proposal["revision_token"], drc=drc)
        assert done["status"] == "incomplete" and "drill_out_of_range at 199" in done["reason"], done
        assert pcb.read_bytes() == before and not (tmp_path / "out").exists()


def test_a_board_with_a_net_table_gets_the_numbered_net_token(tmp_path: Path) -> None:
    """_write on the unrefilled fixture, which is in the KiCad 9 form (a top-level (net N "name") table), so the via
    gets (net N); the refill stub does nothing, so kicad-cli does not convert it to the KiCad 10 form."""
    pcb = island_board(tmp_path, refill=False)
    assert '(net 3 "GND")' in pcb.read_text(encoding="utf-8")
    vias = [{"x": 149.0, "y": 86.0, "size": 0.6, "drill": 0.3, "layers": ["F.Cu", "B.Cu"], "net": "GND"}]
    stub = {"violations": [], "unconnected_items": []}
    state = sv._write(pcb, {"vias": vias}, tmp_path / "copy", lambda p: None, lambda p: stub)
    [via] = [n for n in write_layer.load(state["pcb"]).children if not n.is_atom and n.name == "via"]
    assert write_layer.serialise(via.find("net"), compact=True) == "(net 3)"
