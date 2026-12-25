"""propose/confirm_pad_stitching_vias (GitHub issue 488), with real kicad-cli.

Board: the simple_led fixture of test_testpoint_placement (outline 136..161 x 77.5..97.5) with GND pours and single-pad SMD parts
added through the write layer. Its GND through-hole pads (J1 at 141,88.8 and D1 at 154.7,87.5) are the layer changes it starts with.
"""

from __future__ import annotations

import inspect
import math
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import kicad_cli, raw_geometry, write_layer
from boardproof import pad_stitching_vias as psv
from tests.test_testpoint_placement import board as plain_board
from tests.test_testpoint_placement import keepout, pour, seg, tp, uid

BOTH = (pour("GND", "F.Cu"), pour("GND", "B.Cu"))
SPOT = (147.5, 80.0)  # more than 10 mm from both through-hole pads


def board(tmp_path: Path, *extra, four_layers: bool = False, **kw) -> Path:
    """The fixture board with ``extra``; its zones have no stored fill, because the proposal makes KiCad's own on a scratch copy."""
    pcb = plain_board(tmp_path, **kw)
    root = write_layer.load(pcb)
    for n in (2, 1) if four_layers else ():
        root.find("layers").children.insert(1, parse_string(f'({n} "In{n}.Cu" signal)'))
    for text in extra:
        for one in [text] if isinstance(text, str) else text:
            root.append(parse_string(one))
    write_layer.save(root, pcb)
    return pcb


def smd(ref: str, net: str = "GND", at=SPOT, **kw) -> str:
    return tp(ref, net, at, lib="Test:OnePad", **kw)


def propose(pcb: Path, tmp_path: Path, **kw) -> dict:
    return psv.propose_pad_stitching_vias(pcb, output_dir=tmp_path / "out", **kw)


def files(folder: Path) -> dict[Path, bytes]:
    return {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_the_limit_decides_what_is_near(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BOTH, smd("U1"))
    far = propose(pcb, tmp_path, max_path_mm=15)
    assert far["status"] == "nothing_to_do"
    [row] = far["near_a_layer_change"]
    straight = min(math.dist(SPOT, (141, 88.8)), math.dist(SPOT, (154.7, 87.5)))
    assert straight - 2.5 < row["path_mm"] < straight * 1.1
    assert propose(pcb, tmp_path, max_path_mm=row["path_mm"] - 0.5)["status"] == "proposed"


def test_a_pad_without_fill_on_its_own_layer_is_listed_not_dropped(tmp_path: Path) -> None:
    pcb = board(tmp_path, pour("GND", "B.Cu"), smd("U1"))
    found = propose(pcb, tmp_path)
    assert found["status"] == "incomplete" and found["revision_token"] is None, found
    [row] = found["without_via"]
    assert row["pad"] == "U1.1" and "on F.Cu has the whole via in stored fill" in row["reason"]


def test_the_whole_via_lies_in_the_fill_on_the_pads_own_layer(tmp_path: Path) -> None:
    """A track leads from the pad to a small pour: a via on the track would be nearer, but it is not in fill."""
    pcb = board(tmp_path, pour("GND", "B.Cu"), pour("GND", "F.Cu", (150, 78.5, 154, 82)), seg("GND", SPOT, (151, 80)), smd("U1"))
    [via] = propose(pcb, tmp_path)["vias"]
    assert 150.0 <= via["x"] - via["size"] / 2 < 150.2


def test_a_pad_without_fill_on_another_layer_is_listed(tmp_path: Path) -> None:
    [row] = propose(board(tmp_path, pour("GND", "F.Cu"), smd("U1")), tmp_path)["without_via"]
    assert "no other layer has stored fill" in row["reason"]


def test_a_rule_area_that_forbids_vias_is_kept_free(tmp_path: Path) -> None:
    area = keepout((140, 78, 156, 86), "vias", "B.Cu")
    found = propose(board(tmp_path, *BOTH, smd("U1"), area), tmp_path)
    assert found["status"] == "incomplete" and "rule-area" in found["without_via"][0]["reason"], found


def test_a_dangling_via_is_no_layer_change(tmp_path: Path) -> None:
    lone = f'(via (at 149 80) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 3) (uuid "{uid("lone")}"))'
    pcb = board(tmp_path, pour("GND", "F.Cu"), smd("U1"), lone, seg("GND", (138, 95), (142, 95), layer="B.Cu"))
    assert propose(pcb, tmp_path)["without_via"], "a via that meets nothing on B.Cu leads nowhere"
    joined = board(tmp_path / "b", pour("GND", "F.Cu"), smd("U1"), lone, seg("GND", (149, 80), (154.7, 87.5), layer="B.Cu"))
    assert propose(joined, tmp_path / "b")["status"] == "nothing_to_do"


@pytest.mark.parametrize(("tokens", "outer", "inner"), [
    ("", True, True), ("(remove_unused_layers no)", True, True), ("(remove_unused_layers yes)", False, False), ("(remove_unused_layers)", False, False),
    ("(remove_unused_layers yes) (keep_end_layers yes)", True, False), ("(padstack (mode front_inner_back))", False, False)])
def test_a_ring_kicad_may_not_flash_is_no_copper(tokens: str, outer: bool, inner: bool) -> None:
    via = parse_string(f'(via (at 1 1) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") {tokens} (net 3))')
    assert (psv._flashed(via, "F.Cu"), psv._flashed(via, "In1.Cu")) == (outer, inner)


def test_an_unflashed_via_is_no_layer_change(tmp_path: Path) -> None:
    lone = f'(via (at 149 80) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") {{}} (net 3) (uuid "{uid("lone")}"))'
    for tokens, status in (("", "nothing_to_do"), ("(remove_unused_layers yes) (keep_end_layers no)", "proposed")):
        pcb = board(tmp_path / status, *BOTH, smd("U1"), lone.format(tokens))
        assert propose(pcb, tmp_path / status)["status"] == status


def test_fill_that_connects_no_pads_holds_no_via(tmp_path: Path) -> None:
    off = pour("GND", "B.Cu").replace("(connect_pads (", "(connect_pads no (")
    [row] = propose(board(tmp_path, pour("GND", "F.Cu"), off, smd("U1")), tmp_path)["without_via"]
    assert "no other layer has stored fill" in row["reason"]


def test_a_project_that_changes_while_it_is_read_gives_no_token(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BOTH, smd("U1"))

    def fill(copy):
        kicad_cli.refill_and_save(copy)
        root = write_layer.load(pcb)
        root.append(parse_string(smd("U9", at=(150, 95))))
        write_layer.save(root, pcb)
    found = propose(pcb, tmp_path, fill=fill)
    assert found["status"] == "incomplete" and found["revision_token"] is None and "changed while" in found["reason"]


def test_an_old_stored_fill_does_not_decide(tmp_path: Path) -> None:
    """The board stores a fill that covers the foreign ring; KiCad's own fill of the scratch copy does not."""
    pcb = board(tmp_path, *BOTH, smd("U1", at=(144.3, 88.8)), seg("OTHER", (146, 85), (146, 92), (142.6, 92), (142.6, 85), (146, 85)))
    root = write_layer.load(pcb)
    for zone in [n for n in root.children if not n.is_atom and n.name == "zone"]:
        layer = str(zone.find("layer").values[0])
        zone.append(parse_string(f'(filled_polygon (layer "{layer}") (pts (xy 137 78.5) (xy 160 78.5) (xy 160 96.5) (xy 137 96.5)))'))
    write_layer.save(root, pcb)
    assert [v["for_pad"] for v in propose(pcb, tmp_path)["vias"]] == ["U1.1"]


def test_pads_and_exclude_pads_choose(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BOTH, smd("U1"), smd("U2", at=(147.5, 95.0)))
    assert [v["for_pad"] for v in propose(pcb, tmp_path, pads=["U2"])["vias"]] == ["U2.1"]
    found = propose(pcb, tmp_path, exclude_pads=["U2.1"], pads=["U1.1", "U2", "R9"])
    assert [v["for_pad"] for v in found["vias"]] == ["U1.1"] and found["not_found"] == ["R9"]


def test_a_pad_whose_outline_is_not_proven_is_listed(tmp_path: Path) -> None:
    part = smd("U1").replace(' smd circle (at 0 0) (size 1.0 1.0)', ' smd roundrect (at 0 0) (size 1.0 1.0) (roundrect_rratio 0) (chamfer_ratio 0.3) (chamfer top_left)')
    assert "chamfer" in part
    [row] = propose(board(tmp_path, *BOTH, part), tmp_path)["without_via"]
    assert "outline" in row["reason"]


@pytest.mark.parametrize("key", ["min_via_diameter", "min_through_hole_diameter", "min_via_annular_width"])
def test_a_via_size_below_the_board_minimum_is_named_before_the_confirm(tmp_path: Path, key: str) -> None:
    found = propose(board(tmp_path, *BOTH, smd("U1"), rules={key: 0.9}), tmp_path)
    assert found["status"] == "incomplete" and f"{key} of 0.9" in found["without_via"][0]["reason"]


def test_a_pad_the_measure_cannot_take_is_listed(tmp_path: Path) -> None:
    two = smd("U1").replace('"F.Cu" "F.Mask"', '"F.Cu" "B.Cu" "F.Mask"')
    assert '"B.Cu"' in two
    pcb = board(tmp_path, *BOTH, two, smd("U2", at=(147.55, 95.05), size=0.06))
    rows = {r["pad"]: r["reason"] for r in propose(pcb, tmp_path)["without_via"]}
    assert "more than one layer" in rows["U1.1"] and "grid lies on it" in rows["U2.1"]


def test_a_connector_pad_is_an_smd_pad(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BOTH, smd("U1").replace('(pad "1" smd ', '(pad "1" connect '))
    assert [v["for_pad"] for v in propose(pcb, tmp_path)["vias"]] == ["U1.1"]


def test_a_pad_that_cannot_be_matched_stops_the_proposal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(psv.tpp.placement_anchor, "read_parts", lambda _root, **_kw: [])
    found = propose(board(tmp_path, *BOTH, smd("U1")), tmp_path)
    assert found["status"] == "incomplete" and "could not be matched" in found["reason"]


def test_a_name_that_matches_nothing_is_never_nothing_to_do(tmp_path: Path) -> None:
    found = propose(board(tmp_path, *BOTH, smd("U1", at=(144.3, 88.8))), tmp_path, pads=["U1", "R9"])
    assert found["status"] == "incomplete" and found["not_found"] == ["R9"] and found["near_a_layer_change"]


def test_a_later_via_can_serve_a_pad_that_got_none(tmp_path: Path) -> None:
    """Vias are allowed in one small window only: its centre is too far for U1 to choose, its edge is near enough to serve U1."""
    walls = [keepout(box, "vias", "B.Cu") for box in ((140, 78, 149.28, 84), (149.97, 78, 156, 84), (149.28, 78, 149.97, 79.6), (149.28, 80.4, 149.97, 84))]
    found = propose(board(tmp_path, *BOTH, smd("U1"), smd("U2", at=(150.8, 80.0)), *walls), tmp_path, max_path_mm=1.9)
    assert [v["for_pad"] for v in found["vias"]] == ["U2.1"], found
    assert [r["pad"] for r in found["served_by_a_planned_via"]] == ["U1.1"] and not found["without_via"]


@pytest.mark.parametrize("bad", [{"max_path_mm": 0}, {"max_path_mm": math.nan}, {"max_path_mm": True}, {"max_path_mm": 21}, {"nets": []}, {"pads": "U1"}, {"exclude_pads": [1]}])
def test_bad_arguments_are_refused(tmp_path: Path, bad: dict) -> None:
    pcb = board(tmp_path, smd("U1"))
    assert propose(pcb, tmp_path, **bad)["status"] == "error"


def test_a_board_without_its_project_file_is_refused(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BOTH, smd("U1"))
    pcb.with_suffix(".kicad_pro").unlink()
    assert propose(pcb, tmp_path)["code"] == "project_file_missing"


def test_a_refill_that_fails_is_incomplete(tmp_path: Path) -> None:
    def broken(_pcb):
        raise RuntimeError("kicad-cli is gone")
    found = propose(board(tmp_path, *BOTH, smd("U1")), tmp_path, fill=broken)
    assert found["status"] == "incomplete" and found["revision_token"] is None and "kicad-cli is gone" in found["reason"]


# --------------------------------------------------------------------------- the confirm refuses


@pytest.fixture(scope="module")
def proposed(tmp_path_factory) -> tuple[Path, dict]:
    """One board and its proposal for every refusal: a refused confirm keeps the token."""
    folder = tmp_path_factory.mktemp("proposed")
    pcb = board(folder, *BOTH, smd("U1"))
    return pcb, propose(pcb, folder)


def _after(hook, real):
    """``real``, and ``hook`` on the copy after its second call: the one that sees the vias."""
    calls = []

    def run(pcb):
        out = real(pcb)
        calls.append(pcb)
        return hook(pcb, out) if len(calls) == 2 else out
    return run


def _edit(change):
    def hook(pcb, out):
        root = write_layer.load(pcb)
        change(root)
        write_layer.save(root, pcb)
        return out
    return {"fill": _after(hook, kicad_cli.refill_and_save)}


def _report(change):
    return {"drc": _after(lambda _pcb, report: change(report), kicad_cli.run_drc)}


def _via(root):
    return next(n for n in root.children if not n.is_atom and n.name == "via")


def _moved(root):
    write_layer.set_number(_via(root).find("at"), 0, 150.0)


def _wrong(token, value):
    return lambda root: write_layer.set_number(_via(root).find(token), 0, value)


def _extra(root):
    root.append(parse_string(f'(via (at 140 80) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "GND") (uuid "{uid("extra")}"))'))


def _gnd(root, layer):
    return next(n for n in root.children if not n.is_atom and n.name == "zone" and n.find("filled_polygon") is not None
                and str(n.find("filled_polygon").find("layer").values[0]) == layer)


def _shrunk(root):
    """A second piece of fill far from the pad: the way of the pad stays, the area drops."""
    zone = _gnd(root, "B.Cu")
    pts = zone.find("filled_polygon").find("pts")
    top = max(range(len(pts.children)), key=lambda i: float(pts.children[i].values[1]) + float(pts.children[i].values[0]))
    pts.children.pop(top)


def _unfilled(root):
    zone = _gnd(root, "F.Cu")
    for fill in zone.find_all("filled_polygon"):
        zone.children.remove(fill)


ERROR = {"type": "clearance", "severity": "error", "description": "new", "items": [{"uuid": "x", "description": "via", "pos": {"x": 1, "y": 2}}]}


def _open(report):
    pad = {"uuid": uid("U1/p"), "description": "pad", "pos": {"x": 1, "y": 1}}
    return report | {"unconnected_items": [*report["unconnected_items"], *[{"type": "unconnected_items", "severity": "error", "description": "u", "items": [pad, pad]}] * 9]}


@pytest.mark.parametrize(("seam", "reason"), [
    (_edit(_moved), "do not read back"),
    (_edit(_wrong("size", 0.7)), "do not read back"),
    (_edit(_wrong("drill", 0.2)), "do not read back"),
    (_edit(_extra), "do not read back"),
    (_edit(_unfilled), "still have no layer change"),
    (_edit(_shrunk), "shrank"),
    (_report(lambda r: r | {"violations": [*r["violations"], ERROR]}), "new error-level DRC"),
    (_report(_open), "unconnected items rose"),
], ids=["moved", "size", "drill", "extra-via", "no-path", "shrunk", "drc-error", "unconnected"])
def test_a_confirm_whose_copy_is_not_the_plan_writes_nothing(proposed: tuple, seam: dict, reason: str) -> None:
    pcb, found = proposed
    source = pcb.read_bytes()
    done = psv.confirm_pad_stitching_vias(pcb, found["revision_token"], **seam)
    assert done["ok"] is False and done["code"] == "write_not_verified" and reason in done["reason"], done
    assert pcb.read_bytes() == source and not Path(found["output_pcb"]).parent.exists()


@pytest.mark.parametrize("change", [{"x": 147.9}, {"size": 0.7}, {"drill": 0.2}, {"layers": ["B.Cu", "F.Cu"]}, {"net": "VCC"}], ids=str)
def test_a_via_written_other_than_planned_is_refused(proposed: tuple, monkeypatch: pytest.MonkeyPatch, change: dict) -> None:
    """Without the refill, so that nothing but the written token differs."""
    pcb, found = proposed
    source, real = pcb.read_bytes(), psv._via_node

    def corrupted(via, net, uid):
        node = real(via | {k: v for k, v in change.items() if k != "net"}, net, uid)
        if "net" in change:
            table = raw_geometry.net_table(write_layer.load(pcb))
            node.children[node.children.index(node.find("net"))] = parse_string(f"(net {next(n for n, name in table.items() if name == change['net'])})")
        return node
    monkeypatch.setattr(psv, "_via_node", corrupted)
    done = psv.confirm_pad_stitching_vias(pcb, found["revision_token"], fill=lambda _pcb: None, drc=lambda _pcb: {"violations": [], "unconnected_items": [], "ignored_checks": []})
    assert done["ok"] is False and done["code"] == "write_not_verified" and "1 item(s) do not read back" in done["reason"], done
    assert pcb.read_bytes() == source and not Path(found["output_pcb"]).parent.exists()


def test_a_new_via_that_dangles_is_refused(proposed: tuple) -> None:
    pcb, found = proposed

    def dangling(copy, report):
        new = raw_geometry.direct_uuid(_via(write_layer.load(copy)))
        return report | {"violations": [*report["violations"], {"type": "via_dangling", "severity": "warning", "description": "d",
                                                                "items": [{"uuid": new, "description": "via", "pos": {"x": 1, "y": 1}}]}]}
    done = psv.confirm_pad_stitching_vias(pcb, found["revision_token"], drc=_after(dangling, kicad_cli.run_drc))
    assert done["ok"] is False and "dangle" in done["reason"], done


def _muted(change):
    return {"drc": lambda pcb: change(kicad_cli.run_drc(pcb))}


def test_only_the_named_checks_may_be_ignored() -> None:
    """Every check of kicad-cli 10.0.9 a via can break refuses when ignored, but for the five the tool text names."""
    can_break = {"annular_width", "clearance", "copper_edge_clearance", "creepage", "drill_out_of_range", "hole_clearance", "hole_to_hole", "holes_co_located", "items_not_allowed",
                 "padstack", "padstack_invalid", "shorting_items", "solder_mask_bridge", "starved_thermal", "too_many_vias", "unconnected_items", "via_dangling", "via_diameter"}
    assert not can_break & psv._MAY_BE_IGNORED
    named = {"connection_width", "copper_sliver", "isolated_copper", "silk_over_copper", "track_not_centered_on_via"}
    assert named <= psv._MAY_BE_IGNORED and all(n in psv.CHECK_SENTENCE for n in named)


def _many_dangling(report):
    one = {"type": "via_dangling", "severity": "warning", "description": "d", "items": [{"uuid": "x", "description": "via", "pos": {"x": 1, "y": 1}}]}
    return report | {"violations": [*report["violations"], *[one] * 199]}


@pytest.mark.parametrize(("seam", "reason"), [
    (_muted(lambda r: r | {"ignored_checks": [*r["ignored_checks"], {"key": "hole_to_hole"}]}), "ignores DRC checks a new via can break, or that this tool does not know, so they did not run: hole_to_hole"),
    (_muted(_many_dangling), "stops listing via_dangling"),
    (_muted(lambda r: r | {"ignored_checks": [{"key": "a_check_of_tomorrow"}]}), "a_check_of_tomorrow"),
    (_muted(lambda r: {k: v for k, v in r.items() if k != "ignored_checks"}), "does not say which checks"),
    (_muted(lambda r: r | {"violations": None}), "unreadable"),
], ids=["muted", "cut-list", "unknown", "no-list", "no-violations"])
def test_a_drc_that_proves_nothing_writes_nothing(proposed: tuple, seam: dict, reason: str) -> None:
    pcb, found = proposed
    done = psv.confirm_pad_stitching_vias(pcb, found["revision_token"], **seam)
    assert done["status"] == "incomplete" and reason in done["reason"], done
    assert not Path(found["output_pcb"]).parent.exists()


def test_a_changed_board_is_refused(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BOTH, smd("U1"))
    found = propose(pcb, tmp_path)
    root = write_layer.load(pcb)
    root.append(parse_string(smd("U7", at=(150, 95))))
    write_layer.save(root, pcb)
    done = psv.confirm_pad_stitching_vias(pcb, found["revision_token"])
    assert done["status"] == "error" and "changed since the proposal" in done["reason"], done


def test_the_tools_expose_no_seam() -> None:
    from boardproof.toolsets import routing

    text = inspect.getsource(routing)
    for name in ("propose_pad_stitching_vias", "confirm_pad_stitching_vias"):
        body = text.split(f"def {name}(")[1].split("mcp.add_tool")[0]
        assert "fill=" not in body and "drc=" not in body


def _shrunk_on(net: str, *, other_grows: bool = False):
    """The largest fill of ``net`` on B.Cu loses a corner; with ``other_grows`` its smallest zone there gets its own fill a second time."""
    def edit(root):
        table = raw_geometry.net_table(root)
        zones = sorted((n for n in root.children if not n.is_atom and n.name == "zone" and n.find("filled_polygon") is not None
                        and str(n.find("layer").values[0]) == "B.Cu" and raw_geometry.net_name(n, table) == net),
                       key=lambda n: len(write_layer.serialise(n)))
        pts = zones[-1].find("filled_polygon").find("pts")
        pts.children.pop(max(range(len(pts.children)), key=lambda i: sum(float(v) for v in pts.children[i].values)))
        if other_grows:
            assert len(zones) == 2
            zones[0].append(parse_string(write_layer.serialise(zones[0].find("filled_polygon"))))
    return edit


def _second_zone(net: str) -> str:
    """A small zone of ``net`` on B.Cu with the uuid of the GND zone there."""
    return pour(net, "B.Cu", (138, 92, 142, 96)).replace(uid(f"zone{net}B.Cu"), uid("zoneGNDB.Cu")).replace("(hatch", "(priority 1) (hatch")


@pytest.mark.parametrize("order", [1, -1])
def test_a_shrunk_fill_is_seen_when_a_zone_of_another_net_has_the_same_uuid(tmp_path: Path, order: int) -> None:
    pcb = board(tmp_path, *[*BOTH, _second_zone("VCC")][::order], smd("U1"))
    found = propose(pcb, tmp_path)
    done = psv.confirm_pad_stitching_vias(pcb, found["revision_token"], **_edit(_shrunk_on("GND")))
    assert done["status"] != "stitched" and "shrank" in done["reason"], done
    done = psv.confirm_pad_stitching_vias(pcb, found["revision_token"], **_edit(_shrunk_on("VCC")))  # listed, as without a shared uuid
    assert done["status"] == "stitched", done
    [row] = [r for r in done["fill_area_change"] if r["net"] == "VCC"]
    assert row["zone"] == uid("zoneGNDB.Cu") and row["layer"] == "B.Cu" and row["change_mm2"] < 0


def test_a_loss_of_fill_is_not_made_up_for_by_a_zone_with_the_same_uuid(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BOTH, _second_zone("GND"), smd("U1"))
    found = propose(pcb, tmp_path)
    done = psv.confirm_pad_stitching_vias(pcb, found["revision_token"], **_edit(_shrunk_on("GND", other_grows=True)))
    assert done["status"] != "stitched" and "shrank" in done["reason"], done


@pytest.mark.parametrize(("net", "status"), [("GND", "error"), ("VCC", "stitched")])
def test_zones_that_cannot_be_told_apart_are_refused_on_a_stitched_net_only(tmp_path: Path, net: str, status: str) -> None:
    box = (138, 92, 142, 96)
    twins = [pour(net, "B.Cu", box).replace("(clearance 0.3)", f"(clearance {c})").replace(uid(f"zone{net}B.Cu"), uid("twins")).replace("(hatch", "(priority 1) (hatch")
             for c in (0.3, 0.8)]
    pcb = board(tmp_path, *BOTH, *twins, smd("U1"))
    found = propose(pcb, tmp_path)

    def fill(copy):
        kicad_cli.refill_and_save(copy)
        root = write_layer.load(copy)
        stitched = any(not n.is_atom and n.name == "via" for n in root.children)
        both = [n for n in root.children if not n.is_atom and n.name == "zone" and raw_geometry.direct_uuid(n) == uid("twins")]
        for zone, width in zip(both, (3, 5) if stitched else (4, 2), strict=True):
            _set_fill(zone, width)
        write_layer.save(root, copy)
    done = psv.confirm_pad_stitching_vias(pcb, found["revision_token"], fill=fill, drc=lambda _p: {"violations": [], "unconnected_items": [], "ignored_checks": []})
    assert done["status"] == status, done
    if net == "GND":
        assert done["code"] == "write_not_verified" and "cannot be told apart" in done["reason"], done
    else:
        [row] = [r for r in done["fill_area_change"] if r["net"] == "VCC"]
        assert row == {"net": "VCC", "layer": "B.Cu", "zone": uid("twins"), "change_mm2": 2.0, "loss_possible": True}


def _set_fill(zone, width: float) -> None:
    for old in zone.find_all("filled_polygon"):
        zone.children.remove(old)
    zone.append(parse_string(f'(filled_polygon (layer "B.Cu") (pts (xy 138 92) (xy {138 + width} 92) (xy {138 + width} 93) (xy 138 93)))'))
