"""Two board items with one uuid: none is judged through the other one's data, and none is hidden (issue 606).

KiCad keeps a repeated uuid when it saves and may write the zones in another order, so neither the uuid alone nor the
place in the file tells the zones apart. Fills, refills and verdicts come from the real kicad-cli unless a test gives a refill.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import changed_copper, dangling_copper, drc_compare, kicad_cli, pour_step, write_layer
from boardproof import schematic_import as si
from boardproof import verify_board as gate
from boardproof import zone_refill as zr
from boardproof.report_nets import BoardNets
from boardproof.toolsets import manufacturing as mf
from boardproof.net_groups import pairs_per_net
from tests import test_testpoint_placement as tps
from tests._fixture_copy import copy_fixture
from tests.test_zone_outline_edit import VCC, A, B, _board, _zone

PASS_BASE = Path(__file__).parent / "fixtures" / "verify_pass_base"
LEFT, RIGHT = (139.5, 88.3, 143, 92), (144, 92, 147, 95)  # two free places on B.Cu of verify_pass_base
FRONT = '(layer "F.Cu")'


def _small(name: str, box: tuple, uid: str = A, **kw) -> str:
    return _zone(uid, box, name=name, **kw).replace('(net 3) (net_name "GND")', '(net "GND")')


def _pass_board(tmp_path: Path, *zones: str) -> Path:
    """verify_pass_base with ``zones`` added, refilled and saved by KiCad."""
    copy_fixture(PASS_BASE, tmp_path / "board")
    pcb = tmp_path / "board" / "verify_pass_base.kicad_pcb"
    root = write_layer.load(pcb)
    for text in zones:
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    kicad_cli.refill_and_save(pcb)
    return pcb


def _cut(pcb: Path, name: str, layer: str = "B.Cu") -> None:
    """The stored fill of the first zone called ``name`` on ``layer`` cut to a triangle."""
    root = write_layer.load(pcb)
    zone = next(z for z in root.children if z.name == "zone" and z.find("layer").values == [layer]
                and z.find("name") is not None and z.find("name").values == [name])
    pts = zone.find("filled_polygon").find("pts")
    pts.children[:] = pts.children[:3]
    write_layer.save(root, pcb)


def _compare(pcb: Path, refill=gate.kicad_refill_in_place) -> tuple[str, list[tuple[str, str]], list[dict]]:
    report = gate.stored_fill_report(pcb)
    summary = gate.stored_fill_comparison(pcb, report, refill)
    zones = [z for z in report["zones"] if z["name"]]  # the board's own zone has no name
    return summary["status"], [(z["name"], z["comparison"]) for z in zones], zones


def _verdict(pcb: Path) -> dict:
    pinned = gate.pin_baseline_file(pcb)
    return gate.verify_board(pcb, parity="not_applicable", parity_reason="fixture", baseline_path=pinned["baseline_path"])


# --- the gate and the export -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("cut", ["first", "second"])
def test_a_wrong_fill_beside_a_zone_with_the_same_uuid_never_passes(tmp_path: Path, cut: str) -> None:
    pcb = _pass_board(tmp_path, _small("first", LEFT), _small("second", RIGHT))
    _cut(pcb, cut)
    result = _verdict(pcb)
    assert result["verdict"] == "FAIL", (result["verdict"], result["stored_fill"])
    [finding] = result["stored_fill"]["findings"]  # the healthy zone is not blamed for the other one's fill
    assert f"zone {cut} " in finding
    out = tmp_path / "out"
    refused = mf.export_manufacturing_package(pcb, out)
    assert refused["status"] == "refused" and not out.exists(), refused
    assert [z["zone"] for z in refused["stale_zones"]] == [cut]
    assert gate.REPAIR_IN_KICAD in refused["reason"]  # the refill tool does not take this board ...
    assert zr.propose_zone_refill(pcb, output_dir=tmp_path / "rev")["status"] == "blocked"
    kicad_cli.refill_and_save(pcb)  # ... and what the text names repairs it, although the uuid stays shared
    assert _compare(pcb)[0] == "matches"
    assert mf._unconfirmed_fill(pcb) is None


def test_healthy_zones_with_one_uuid_pass(tmp_path: Path) -> None:
    pcb = _pass_board(tmp_path, _small("first", LEFT), _small("second", RIGHT))
    result = _verdict(pcb)
    assert result["verdict"] == "PASS", (result["incomplete_reasons"], result["stored_fill"])


def test_zones_kicad_saves_in_another_order_are_still_told_apart(tmp_path: Path) -> None:
    """KiCad writes the F.Cu zone first. The file under test holds them the other way round."""
    pcb = _pass_board(tmp_path, _small("same", LEFT), _small("same", LEFT, layer=FRONT))
    root = write_layer.load(pcb)
    zones = [z for z in root.children if z.name == "zone" and z.find("name") is not None]
    assert [z.find("layer").values for z in zones] == [["F.Cu"], ["B.Cu"]]
    root.children.remove(zones[0])
    root.children.append(zones[0])
    write_layer.save(root, pcb)
    assert _compare(pcb)[0] == "matches"
    _cut(pcb, "same", "F.Cu")
    assert _compare(pcb)[1] == [("same", "matches"), ("same", "stale")]


# --- what cannot be told apart ---------------------------------------------------------------------------------------


def _fills(pcb: Path) -> list:
    return [z for z in write_layer.load(pcb).children if z.name == "zone" and z.find("name") is not None]


def test_two_equal_zones_are_compared_when_their_refilled_fills_are_equal_too(tmp_path: Path) -> None:
    pcb = _pass_board(tmp_path, _small("same", LEFT), _small("same", LEFT))
    assert _compare(pcb)[1] == [("same", "matches"), ("same", "matches")]
    _cut(pcb, "same")
    assert _compare(pcb)[1] == [("same", "stale"), ("same", "matches")]


def _edit_after_refill(change):
    """KiCad's refill, then ``change`` on the refilled copy's tree."""
    def refill(scratch: Path) -> None:
        kicad_cli.refill_and_save(scratch)
        root = write_layer.load(scratch)
        change(root, [z for z in root.children if z.name == "zone" and z.find("name") is not None])
        write_layer.save(root, scratch)
    return refill


def _swap_fill(_root, zones) -> None:
    pts = zones[1].find("filled_polygon").find("pts")
    pts.children[:] = pts.children[:3]


@pytest.mark.parametrize(("second", "change", "why"), [
    (("same", LEFT), _swap_fill, "cannot be told apart"),  # equal zones with different fills: whose is whose?
    (("other", RIGHT), lambda root, zones: root.children.remove(zones[1]), "1 after the refill"),
    (("other", RIGHT), lambda root, zones: root.children.append(parse_string(_small("same", LEFT))), "3 after the refill"),
    (("same", LEFT), lambda root, zones: write_layer.set_number(zones[0].find("polygon").find("pts").children[0], 0, 139.6), "writes name"),  # the one left cannot answer for both
], ids=["different-fills", "one-lost", "one-more", "one-of-two-equal-moved"])
def test_a_zone_that_cannot_be_told_from_another_is_not_compared(tmp_path: Path, second: tuple, change, why: str) -> None:
    pcb = _pass_board(tmp_path, _small("same", LEFT), _small(*second))
    status, zones, rows = _compare(pcb, _edit_after_refill(change))
    assert status == "partly_compared" and {c for _n, c in zones} == {"not_compared"}, rows
    assert all(why in " ".join(z["differences"]) for z in rows), rows


def test_a_refilled_copy_with_a_second_zone_of_the_uuid_compares_nothing(tmp_path: Path) -> None:
    pcb = _pass_board(tmp_path, _small("same", LEFT))
    more = _edit_after_refill(lambda root, zones: root.children.append(parse_string(_small("other", RIGHT))))
    assert _compare(pcb, more)[1] == [("same", "not_compared")]


def test_an_outline_the_refill_writes_differently_is_not_compared(tmp_path: Path) -> None:
    pcb = _pass_board(tmp_path, _small("first", LEFT), _small("second", RIGHT))
    move = _edit_after_refill(lambda root, zones: write_layer.set_number(zones[0].find("polygon").find("pts").children[0], 0, 139.6))
    assert _compare(pcb, move)[1] == [("first", "not_compared"), ("second", "matches")]


def test_zones_without_a_uuid_are_not_compared_and_the_named_repair_works(tmp_path: Path) -> None:
    pcb = _pass_board(tmp_path, _small("first", LEFT), _small("second", RIGHT, B))
    root = write_layer.load(pcb)
    for zone in (z for z in root.children if z.name == "zone" and z.find("name") is not None):
        zone.children[:] = [c for c in zone.children if c.is_atom or c.name != "uuid"]
    write_layer.save(root, pcb)
    assert _compare(pcb)[1] == [("first", "not_compared"), ("second", "not_compared")]
    assert gate.REPAIR_IN_KICAD in mf._unconfirmed_fill(pcb)["reason"]
    kicad_cli.refill_and_save(pcb)
    assert _compare(pcb)[0] == "matches"


def test_the_name_tells_zones_apart(tmp_path: Path) -> None:
    pcb = _pass_board(tmp_path, _small("a", LEFT), _small("b", LEFT))
    assert _compare(pcb, _edit_after_refill(_swap_fill))[1] == [("a", "matches"), ("b", "stale")]


def test_the_priority_tells_zones_apart(tmp_path: Path) -> None:
    """KiCad fills only the one with the higher priority."""
    pcb = _pass_board(tmp_path, _small("same", LEFT, extra="(priority 1)"), _small("same", LEFT))
    assert len([z for z in _fills(pcb) if z.find("filled_polygon") is not None]) == 1
    assert _compare(pcb)[1] == [("same", "matches"), ("same", "matches")]


def test_equal_zones_with_other_settings_get_a_repair_that_works(tmp_path: Path) -> None:
    pcb = _pass_board(tmp_path, _small("same", LEFT), _small("same", LEFT).replace("(min_thickness 0.25)", "(min_thickness 0.6)"))
    assert _compare(pcb)[1] == [("same", "not_compared"), ("same", "not_compared")]  # KiCad has just refilled and saved it
    reason = mf._unconfirmed_fill(pcb)["reason"]
    assert gate.REPAIR_BY_DELETING in reason and gate.REPAIR_IN_KICAD not in reason
    root = write_layer.load(pcb)
    root.children.remove([z for z in root.children if z.name == "zone" and z.find("name") is not None][1])
    write_layer.save(root, pcb)
    kicad_cli.refill_and_save(pcb)
    assert mf._unconfirmed_fill(pcb) is None


@pytest.mark.parametrize("second", ["uuid", "tstamp"])
def test_a_zone_with_two_uuids_is_never_compared(tmp_path: Path, second: str) -> None:
    """KiCad takes the last one. Read by the first one, each of these two zones would get the other one's refilled fill."""
    pcb = _pass_board(tmp_path, _small("first", LEFT), _small("second", RIGHT, B))
    root = write_layer.load(pcb)
    zones = [z for z in root.children if z.name == "zone" and z.find("name") is not None]
    fills = [z.find("filled_polygon") for z in zones]
    for zone, other_fill, own, other in zip(zones, reversed(fills), (A, B), (B, A), strict=True):
        zone.children[:] = [other_fill if c in fills else c for c in zone.children]
        at = next(i for i, c in enumerate(zone.children) if not c.is_atom and c.name == "uuid")
        zone.children[at:at + 1] = parse_string(f'(x (uuid "{other}") ({second} "{own}"))').children
    write_layer.save(root, pcb)
    assert _compare(pcb)[1] == [("first", "not_compared"), ("second", "not_compared")]
    assert _verdict(pcb)["verdict"] != "PASS"
    assert zr.propose_zone_refill(pcb, output_dir=tmp_path / "rev")["status"] == "blocked"
    kicad_cli.refill_and_save(pcb)  # the named repair
    assert _compare(pcb)[0] == "matches"


@pytest.mark.parametrize("token", ["uuid", "tstamp"])
def test_the_import_refuses_a_zone_with_two_uuids(tmp_path: Path, token: str) -> None:
    pcb = _pass_board(tmp_path, _small("one", LEFT))
    _cut(pcb, "one")
    root = write_layer.load(pcb)
    zone = next(z for z in root.children if z.name == "zone" and z.find("name") is not None)
    zone.children.append(parse_string(f'({token} "{B}")'))
    write_layer.save(root, pcb)
    for name in (gate._zone_uuid(zone), si.raw_geometry.direct_uuid(zone)):  # what the caller passes, and a uuid the report lacks
        with pytest.raises(si._Blocked, match="refill"):
            si._stale_fills(pcb, {name})


def test_the_zones_by_uuid_refuse_a_repeated_uuid() -> None:
    root = parse_string('(kicad_pcb (zone (uuid "a")) (footprint "F" (zone (uuid "a"))))')
    with pytest.raises(ValueError, match="share a uuid"):
        gate._zone_nodes(root)
    assert list(gate._zone_nodes(parse_string('(kicad_pcb (zone (uuid "a")) (zone (uuid "a") (keepout)))'))) == ["a"]


# --- other readers that key by uuid ----------------------------------------------------------------------------------


def _pads(*pads: tuple[str, str, str]) -> str:
    """One footprint per ``(reference, net, uuid)`` with one pad."""
    return "".join(f'(footprint "x" (at {i} 0) (property "Reference" "{ref}") '
                   f'(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net "{net}") (uuid "{uid}")))'
                   for i, (ref, net, uid) in enumerate(pads))


SHARED = parse_string(f'(kicad_pcb (version 20260206) {_pads(("P1", "/A", "u"), ("P2", "/A", "u"), ("P3", "/B", "u"), ("P4", "/B", "v"), ("P5", "/B", "v"))})')


@pytest.mark.parametrize("read", [lambda root: dangling_copper.net_of_uuids(root, {}), si._uuid_nets], ids=["net_of_uuids", "import"])
def test_a_uuid_on_two_nets_names_no_net(read) -> None:
    assert read(SHARED) == {"v": "/B"}


def test_an_open_link_is_never_counted_on_the_net_of_another_pad() -> None:
    nets = dangling_copper.net_of_uuids(SHARED, {})
    link = {"items": [{"uuid": "u", "description": f"Pad 1 [/A] of {ref} on F.Cu"} for ref in ("P1", "P2")]}
    with pytest.raises(Exception, match="no single known net"):
        pairs_per_net({"unconnected_items": [link]}, nets, "x.kicad_pcb")


@pytest.mark.parametrize("form", ["uuid", "capitals", "tstamp", "short tstamp"])
def test_kicads_words_name_no_net_for_a_uuid_on_two_nets(tmp_path: Path, form: str) -> None:
    """KiCad looks the item of a finding up by its uuid and finds the same one every time, so it prints one net for both links."""
    ids = [f"00000000-0000-4000-8000-0000000000{n}" for n in ("b2", "b3", "c1", "c2")]
    pcb = _pass_board(tmp_path)
    root = write_layer.load(pcb)
    for ref, uid, x, net in (("Q1", ids[0], 139.7, "TA"), ("Q2", ids[1], 143.2, "TB")):
        text = _pair(ref, uid, x, *ids[2:]).replace('"TN"', f'"{net}"')
        for pad, short in zip(ids[2:], ("5E1234AB", "5E1234AC"), strict=True):
            text = text.replace(f'(uuid "{pad}")', {"uuid": f'(uuid "{pad}")', "tstamp": f'(tstamp "{pad}")', "short tstamp": f"(tstamp {short})",
                                                    "capitals": f'(uuid "{pad if ref == "Q1" else pad.upper()}")'}[form])
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    links = kicad_cli.run_drc(pcb)["unconnected_items"]
    assert len(links) == 2 and links[0] == links[1], links
    for known in (None, dangling_copper.net_of_uuids(root, {})):
        assert [BoardNets.of_board(root, known).of_entry(link) for link in links] == [None, None]
    report = kicad_cli.run_drc(pcb)
    before, after = (drc_compare.judged_run(report, pcb, root, links=True, by_uuid=True) for _ in range(2))
    assert len([v for v in drc_compare.new_findings(before, after, pcb.name) if v["type"] == "unconnected_items"]) == 2  # never "as before"
    assert not {ids[2], ids[3]} & {u.lower() for u in (*dangling_copper.net_of_uuids(root, {}), *si._uuid_nets(root))}
    with pytest.raises(Exception, match="no single known net"):
        pairs_per_net(report, dangling_copper.net_of_uuids(root, {}), str(pcb))


def test_the_pour_step_counts_links_that_read_alike() -> None:
    """Two pads of one net that share their uuids: KiCad prints the link of one for both."""
    link = {"net": "TN", "items": [{"uuid": u, "description": f"Pad {n} [TN] of Q2 on F.Cu"} for u, n in (("u", 1), ("w", 2))]}

    def assess(before: int, after: int) -> dict:
        return pour_step._assess({"unconnected": [link] * before, "violations": []}, {"unconnected": [link] * after, "violations": []},
                                 {"GND": "B.Cu"}, [], None, BoardNets({"TN", "GND"}))
    assert assess(2, 2)["accepted"] and assess(2, 1)["accepted"]
    opened = assess(1, 2)
    assert not opened["accepted"] and len(opened["reasons"]) == 1, opened


def test_the_import_never_leaves_a_pad_out_of_the_open_links_for_another_ones_net() -> None:
    assert si._pad_labels(SHARED, {("P4", "1"), ("P5", "1")}, set()) == {"v": "P5.1"}  # both change their net
    with pytest.raises(ValueError, match="P5.1"):
        si._pad_labels(SHARED, {("P4", "1")}, set())
    capitals = parse_string(f'(kicad_pcb {_pads(("P4", "/B", "ab-1"), ("P5", "/B", "AB-1"))})')  # KiCad reads one uuid
    with pytest.raises(ValueError, match="P5.1"):
        si._pad_labels(capitals, {("P4", "1")}, set())


def test_a_zones_fill_is_clipped_to_its_own_outline() -> None:
    """The first zone's fill is left over from a larger outline, so the track on it hangs on nothing."""
    def zone(size: int, fill: str) -> str:
        ring = f"(pts (xy -1 -1) (xy {size} -1) (xy {size} {size}) (xy -1 {size}))"
        return f'(zone (net "N") (layer "F.Cu") (uuid "z") {fill} (polygon {ring}))'

    left_over = '(fill yes) (filled_polygon (layer "F.Cu") (pts (xy -1 -1) (xy 20 -1) (xy 20 20) (xy -1 20)))'
    track = '(segment (start 8 8) (end 12 12) (width 0.1) (layer "F.Cu") (net "N") (uuid "s"))'
    root = parse_string(f'(kicad_pcb (version 20260206) (layers (0 "F.Cu" signal) (2 "B.Cu" signal)) {_pads(("P1", "N", "p"))}'
                        f' {zone(5, left_over)} {zone(20, "")} {track})')
    pads = [p for f in si.raw_geometry.read_footprints(root) for p in f.pads]
    assert "segment s (N)" in si._islands(root, si._copper_items(root, {"N"}), pads)


def test_a_changed_footprint_is_checked_with_every_footprint_of_its_uuid(tmp_path: Path) -> None:
    def part(ref: str, x: float, pad: str) -> str:
        return (f'(footprint "x" (layer "F.Cu") (uuid "{A}") (at {x} 94) (property "Reference" "{ref}") '
                f'(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 3 "GND") (uuid "{pad}")))')

    track = f'(segment (start 140.55 93) (end 140.55 95) (width 0.1) (layer "F.Cu") (net {VCC[0]}) (uuid "{B}"))'
    first, second, third = (f"00000000-0000-4000-8000-00000000000{n}" for n in (1, 2, 3))
    pcb = _board(tmp_path, part("T1", 140, first), part("T2", 145, second), track)
    alone = changed_copper.check_changed_copper(pcb, uuids=[first])
    assert [v["changed"]["uuid"] for v in alone["violations"]] == [first], alone
    named = changed_copper.check_changed_copper(pcb, uuids=[A])
    assert [v["changed"]["uuid"] for v in named["violations"]] == [first], named
    clash = _board(tmp_path / "clash", part("T1", 140, first), part("T2", 145, second).replace(f'(uuid "{A}")', "").replace(second, A), track,
                   track.replace("140.55", "145.55").replace(B, third))
    both = changed_copper.check_changed_copper(clash, uuids=[A])  # the uuid of T1 and of a pad of T2
    assert sorted(v["changed"]["uuid"] for v in both["violations"]) == [first, A], both


def _pair(ref: str, uid: str, x: float, one: str, two: str) -> str:
    pads = "".join(f'(pad "{n}" smd rect (at {dx} 0) (size 0.6 0.6) (layers "F.Cu") (net "TN") (uuid "{pad}"))'
                   for n, dx, pad in ((1, 0, one), (2, 1.5, two)))
    return f'(footprint "x" (layer "F.Cu") (uuid "{uid}") (at {x} 93.5) (property "Reference" "{ref}" (at 0 0) (layer "F.Fab")) {pads})'


def test_a_link_the_removal_opens_between_pads_with_shared_uuids_is_refused(tmp_path: Path) -> None:
    """KiCad calls the track that joins the two pads of Q2 dangling, because its end lies beyond pad 2."""
    ids = [f"00000000-0000-4000-8000-0000000000{n}" for n in ("b2", "b3", "c1", "c2", "d1")]
    track = f'(segment (start 143.2 93.5) (end 145.6 93.5) (width 0.2) (layer "F.Cu") (net "TN") (uuid "{ids[4]}"))'
    pcb = _pass_board(tmp_path)
    root = write_layer.load(pcb)
    for text in (_pair("Q1", ids[0], 139.7, *ids[2:4]), _pair("Q2", ids[1], 143.2, *ids[2:4]), track):
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    proposal = dangling_copper.propose_dangling_copper_removal(pcb, tmp_path / "out")
    assert proposal["status"] == "proposed", proposal
    result = dangling_copper.confirm_dangling_copper_removal(pcb, proposal["revision_token"])
    assert result.get("code") == "write_not_verified" and "unconnected" in result["reason"], result
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(("before", "after", "said", "not_said"), [
    ("", "s", "1 unconnected pair(s) are new after the removal", ("opens", "cannot be told")),
    ("ss", "sss", "the removal opens at least 1 unconnected pair(s) (2 before, 3 after); 3 DRC finding(s) on a uuid", ()),
    ("sss", "sss", "cannot be told", ("opens",)),
    ("sss", "ss", "cannot be told", ("opens",)),
    ("s", "so", "the removal opens at least 1 unconnected pair(s) (1 before, 2 after); 1 unconnected pair(s) are new", ()),
    ("o", "op", "1 unconnected pair(s) are new after the removal", ("opens", "cannot be told")),
])
def test_the_refusal_names_a_link_the_removal_opens_and_only_then(tmp_path: Path, before: str, after: str, said: str, not_said: tuple) -> None:
    """A link on a shared uuid (``s``; ``o`` and ``p`` name uuids of one item each) counts as new; only more links than before prove that
    one opened. The counts of the first three cases are KiCad's (10.0.9) for two pairs of pads with the same uuids."""
    one, two, stub = (f"00000000-0000-4000-8000-0000000000{n}" for n in ("c1", "c2", "d1"))
    pcb = copy_fixture(PASS_BASE, tmp_path / "board") / "verify_pass_base.kicad_pcb"
    root = write_layer.load(pcb)
    for text in (_pair("Q1", A, 139.7, one, two), _pair("Q2", B, 143.2, one, two),
                 f'(segment (start 143.2 93.5) (end 145.6 93.5) (width 0.2) (layer "F.Cu") (net "TN") (uuid "{stub}"))'):
        root.append(parse_string(text))
    write_layer.save(root, pcb)

    def finding(kind: str, *uuids: str) -> dict:
        return {"type": kind, "severity": "error", "description": kind, "items": [{"uuid": u, "description": u, "pos": {"x": 0, "y": 0}} for u in uuids]}

    def drc(board: Path, refill_zones: bool) -> dict:
        there = stub in board.read_text(encoding="utf-8")
        ends = {"s": (one, two), "o": (A, B), "p": (A, A)}
        return {"violations": [finding("track_dangling", stub)] * there,
                "unconnected_items": [finding("unconnected_items", *ends[k]) for k in (before if there else after)]}

    proposal = dangling_copper.propose_dangling_copper_removal(pcb, tmp_path / "out", drc=drc)
    result = dangling_copper.confirm_dangling_copper_removal(pcb, proposal["revision_token"], drc=drc)
    assert result.get("code") == "write_not_verified" and said in result["reason"], result
    assert not [text for text in not_said if text in result["reason"]], result
    assert not (tmp_path / "out").exists()


def test_a_test_point_that_shares_its_footprint_uuid_is_refused_for_that_reason(tmp_path: Path) -> None:
    pcb = tps.board(tmp_path, tps.SIGNAL, tps.tp("TP1", "SIG"), tps.tp("TP2", "SIG", (152, 90)).replace(f'(uuid "{tps.uid("TP2")}")', f'(uuid "{tps.uid("TP1")}")'))
    found = tps.propose(pcb, tmp_path)
    assert "2 footprints share its uuid" in str(found) and "copper pads" not in str(found), found
