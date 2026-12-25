"""find_zone_fill_pieces (src/boardproof/zone_fill_pieces.py; GitHub issue 310).

Fixture: the ``simple_led`` board (nets VCC 1, LED_ANODE 2, GND 3; F.Cu and B.Cu) plus hand-written zone nodes with
stored ``(filled_polygon ...)`` pieces, added through the write layer as in tests/test_track_jogs.py.
"""

from __future__ import annotations

from pathlib import Path

from tests.test_track_jogs import board, via

from boardproof import raw_geometry, write_layer, zone_fill_pieces

_N = iter(range(70_000, 80_000))


def rect(x1, y1, x2, y2) -> str:
    return f"(pts (xy {x1} {y1}) (xy {x2} {y1}) (xy {x2} {y2}) (xy {x1} {y2}))"


def zone(*fills, net=(3, "GND"), layers=("F.Cu",), outline=(100, 50, 200, 120)) -> str:
    lay = " ".join(f'"{name}"' for name in layers)
    body = " ".join(f'(filled_polygon (layer "{layer}") {pts})' for layer, pts in fills)
    return (f'(zone (net {net[0]}) (net_name "{net[1]}") (layers {lay}) (uuid "00000000-0000-4000-8000-{next(_N):012d}") '
            f"(hatch edge 0.5) (connect_pads (clearance 0.2)) (min_thickness 0.25) "
            "(filled_areas_thickness no) "  # as KiCad 6 to 9 write it: the fill is read as drawn here (issue 600)
            f"(fill yes (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon {rect(*outline)}) {body})")


def find(pcb: Path, **kw) -> dict:
    return zone_fill_pieces.find_zone_fill_pieces(pcb, **kw)


def gnd_tht_pad(pcb: Path) -> tuple[float, float]:
    root = write_layer.load(pcb)
    table = raw_geometry.net_table(root)
    for fp, node in zip(raw_geometry.read_footprints(root), [c for c in root.children if c.name == "footprint"], strict=True):
        for pad, raw in zip(fp.pads, [c for c in node.children if c.name == "pad"], strict=True):
            if raw_geometry.net_name(raw, table) == "GND" and pad.kind == "thru_hole":
                return pad.at_mm
    raise AssertionError("no GND pad")


def test_pieces_are_listed_with_area_vias_pads_and_island_flags(tmp_path: Path) -> None:
    probe = board(tmp_path / "p")
    px, py = gnd_tht_pad(probe)
    pcb = board(tmp_path, zone(("F.Cu", rect(170, 60, 180, 70)),  # 100 mm2, no via, no pad: island
                               ("F.Cu", rect(185, 60, 190, 64)),  # 20 mm2 with a via
                               ("F.Cu", rect(px - 2, py - 2, px + 2, py + 2))),  # 16 mm2 on a THT GND pad
                via(187, 62, net=3))
    report = find(pcb)
    assert report["status"] == "listed", report
    rows = {r["area_mm2"]: r for r in report["pieces"]}
    assert set(rows) == {100.0, 20.0, 16.0}
    assert rows[100.0]["vias"] == 0 and rows[100.0]["pads"] == 0 and rows[100.0]["island"] == "no_via_no_pad"
    assert rows[20.0]["vias"] == 1 and rows[20.0]["island"] is None
    assert rows[16.0]["pads"] == 1 and rows[16.0]["island"] is None  # a through-hole pad links the layers
    assert [x["line"] for x in report["pieces"]] == sorted([x["line"] for x in report["pieces"]]) and all("uuid" not in line and "0000-4000" not in line for line in [x["line"] for x in report["pieces"]])
    assert report["summary"]["islands"] == 1 and report["totals"] == [{"net": "GND", "layer": "F.Cu", "area_mm2": 136.0, "pieces": 3}]
    assert "last fill" in report["note"]


def test_pads_but_no_via_is_the_second_island_kind(tmp_path: Path) -> None:
    probe = board(tmp_path / "p")
    root = write_layer.load(probe)
    table = raw_geometry.net_table(root)
    smd = [p.at_mm for fp, node in zip(raw_geometry.read_footprints(root), [c for c in root.children if c.name == "footprint"], strict=True)
           for p, raw in zip(fp.pads, [c for c in node.children if c.name == "pad"], strict=True)
           if p.kind == "smd" and raw_geometry.net_name(raw, table) == "VCC"]
    x, y = smd[0]
    pcb = board(tmp_path, zone(("F.Cu", rect(x - 1, y - 1, x + 1, y + 1)), net=(1, "VCC")))
    [row] = find(pcb)["pieces"]
    assert row["pads"] == 1 and row["vias"] == 0 and row["island"] == "pads_no_via"


def test_a_via_of_another_net_or_on_the_other_layer_only_does_not_count(tmp_path: Path) -> None:
    pcb = board(tmp_path, zone(("F.Cu", rect(170, 60, 180, 70))), via(175, 65, net=1))
    [row] = find(pcb)["pieces"]
    assert row["vias"] == 0 and row["island"] == "no_via_no_pad"


def test_touching_fills_of_one_net_and_layer_merge_into_one_piece(tmp_path: Path) -> None:
    pcb = board(tmp_path, zone(("F.Cu", rect(170, 60, 180, 70)), ("F.Cu", rect(175, 65, 185, 75))))
    [row] = find(pcb)["pieces"]
    assert row["area_mm2"] == 175.0


def test_a_zone_with_no_stored_fill_is_incomplete(tmp_path: Path) -> None:
    pcb = board(tmp_path, zone(("F.Cu", rect(170, 60, 180, 70)), layers=("F.Cu", "B.Cu")))
    report = find(pcb)
    assert report["status"] == "incomplete" and any("no stored fill" in r for r in report["incomplete_reasons"])
    assert len(report["pieces"]) == 1


def test_a_zone_with_no_fill_at_all_named_by_nets_is_incomplete(tmp_path: Path) -> None:
    report = find(board(tmp_path, zone()), nets=["GND"])
    assert report["status"] == "incomplete"


def test_a_board_without_filled_zones_is_nothing_checked(tmp_path: Path) -> None:
    assert find(board(tmp_path))["status"] == "nothing_checked"


def test_an_unknown_net_is_incomplete(tmp_path: Path) -> None:
    report = find(board(tmp_path, zone(("F.Cu", rect(170, 60, 180, 70)))), nets=["GND", "NOPE"])
    assert report["status"] == "incomplete" and report["unknown_nets"] == ["NOPE"]


def test_nets_filter_limits_the_pieces(tmp_path: Path) -> None:
    pcb = board(tmp_path, zone(("F.Cu", rect(170, 60, 180, 70))), zone(("B.Cu", rect(170, 60, 172, 62)), net=(1, "VCC"), layers=("B.Cu",)))
    report = find(pcb, nets=["VCC"])
    assert [(r["net"], r["layer"]) for r in report["pieces"]] == [("VCC", "B.Cu")]


def test_an_unreadable_polygon_is_incomplete(tmp_path: Path) -> None:
    pcb = board(tmp_path, zone(("F.Cu", "(pts (xy 170 60) (xy 171 60))")))
    report = find(pcb)
    assert report["status"] == "incomplete" and report["unreadable"]


def test_an_unreadable_polygon_beside_a_readable_one_on_the_layer_is_incomplete(tmp_path: Path) -> None:
    pcb = board(tmp_path, zone(("F.Cu", rect(170, 60, 180, 70)), ("F.Cu", "(pts (xy 190 60) (xy 191 60))")))
    report = find(pcb)
    assert report["status"] == "incomplete" and len(report["pieces"]) == 1 and len(report["unreadable"]) == 1


def test_a_fill_on_a_layer_the_board_lacks_is_unreadable(tmp_path: Path) -> None:
    report = find(board(tmp_path, zone(("In1.Cu", rect(170, 60, 180, 70)))))
    assert report["status"] == "incomplete" and report["pieces"] == [] and report["unreadable"]


def test_a_zone_with_no_net_is_not_read(tmp_path: Path) -> None:
    assert find(board(tmp_path, zone(("F.Cu", rect(170, 60, 180, 70)), net=(0, ""))))["status"] == "nothing_checked"


def test_a_pad_whose_copper_on_the_layer_is_unknown_makes_it_incomplete(tmp_path: Path) -> None:
    pcb = board(tmp_path, zone(("F.Cu", rect(170, 60, 180, 70))))
    root = write_layer.load(pcb)
    table = raw_geometry.net_table(root)
    from kicad_tools.sexp import parse_string
    for node in [c for c in root.children if not c.is_atom and c.name == "footprint"]:
        for pad in [c for c in node.children if not c.is_atom and c.name == "pad"]:
            if raw_geometry.net_name(pad, table) == "GND" and "thru_hole" in [str(v) for v in pad.values]:
                pad.append(parse_string("(remove_unused_layers yes)"))
    write_layer.save(root, pcb)
    report = find(pcb)
    assert report["status"] == "incomplete" and any("remove_unused_layers" in u for u in report["unreadable"]), report


def test_a_via_counts_only_on_the_layers_it_spans(tmp_path: Path) -> None:
    blind = '(via (at 175 65) (size 0.6) (drill 0.3) (layers "B.Cu" "B.Cu") (net 3) (uuid "00000000-0000-4000-8000-000000079999"))'
    [row] = find(board(tmp_path, zone(("F.Cu", rect(170, 60, 180, 70))), blind))["pieces"]
    assert row["vias"] == 0


def test_an_unreadable_via_makes_it_incomplete(tmp_path: Path) -> None:
    bad = '(via (at 175 65) (drill 0.3) (layers "F.Cu" "B.Cu") (net 3) (uuid "00000000-0000-4000-8000-000000079998"))'
    report = find(board(tmp_path, zone(("F.Cu", rect(170, 60, 180, 70))), bad))
    assert report["status"] == "incomplete" and report["unreadable"]


def test_a_zone_inside_a_footprint_makes_it_incomplete(tmp_path: Path) -> None:
    pcb = board(tmp_path, zone(("F.Cu", rect(170, 60, 180, 70))))
    root = write_layer.load(pcb)
    from kicad_tools.sexp import parse_string
    fp = next(c for c in root.children if not c.is_atom and c.name == "footprint")
    fp.append(parse_string(zone(("F.Cu", rect(0, 0, 1, 1)))))
    write_layer.save(root, pcb)
    report = find(pcb)
    assert report["status"] == "incomplete" and any("footprint" in r for r in report["incomplete_reasons"]), report


def test_a_fill_with_a_slit_hole_has_the_hole_taken_out(tmp_path: Path) -> None:
    slit = ("(pts (xy 170 60) (xy 180 60) (xy 180 70) (xy 170 70) (xy 170 65) (xy 173 65) (xy 173 67) (xy 177 67) "
            "(xy 177 63) (xy 173 63) (xy 173 65) (xy 170 65))")
    [row] = find(board(tmp_path, zone(("F.Cu", slit))))["pieces"]
    assert row["area_mm2"] == 84.0


def test_video_through_hole_pads_and_vias_count_on_inner_layers(kicad_demos_dir: Path) -> None:
    report = find(kicad_demos_dir / "video" / "video.kicad_pcb")
    big = max((p for p in report["pieces"] if p["layer"] == "In1.Cu"), key=lambda p: p["area_mm2"])
    assert big["net"] == "GND" and big["pads"] > 0 and big["vias"] > 0 and big["island"] is None


def _vcc_smd(pcb: Path) -> tuple[float, float]:
    root = write_layer.load(pcb)
    table = raw_geometry.net_table(root)
    return next(p.at_mm for fp, node in zip(raw_geometry.read_footprints(root), [c for c in root.children if c.name == "footprint"], strict=True)
                for p, raw in zip(fp.pads, [c for c in node.children if c.name == "pad"], strict=True)
                if p.kind == "smd" and raw_geometry.net_name(raw, table) == "VCC")


def test_a_pad_of_another_net_under_a_fill_does_not_count(tmp_path: Path) -> None:
    x, y = _vcc_smd(board(tmp_path / "p"))
    pcb = board(tmp_path, zone(("F.Cu", rect(x - 1, y - 1, x + 1, y + 1))),
                zone(("F.Cu", rect(170, 60, 171, 61)), net=(1, "VCC")))
    row = next(r for r in find(pcb)["pieces"] if r["net"] == "GND")
    assert row["pads"] == 0


def test_an_smd_pad_under_a_fill_on_the_other_layer_does_not_count_and_is_not_unknown(tmp_path: Path) -> None:
    x, y = _vcc_smd(board(tmp_path / "p"))
    report = find(board(tmp_path, zone(("B.Cu", rect(x - 1, y - 1, x + 1, y + 1)), net=(1, "VCC"), layers=("B.Cu",))))
    assert report["status"] == "listed" and report["pieces"][0]["pads"] == 0, report


def test_a_pad_whose_layers_cannot_be_resolved_makes_it_incomplete(tmp_path: Path) -> None:
    from kicad_tools.sexp import parse_string
    pcb = board(tmp_path, zone(("F.Cu", rect(170, 60, 180, 70))))
    root = write_layer.load(pcb)
    table = raw_geometry.net_table(root)
    pad = next(p for c in root.children if not c.is_atom and c.name == "footprint"
               for p in c.children if not p.is_atom and p.name == "pad" and raw_geometry.net_name(p, table) == "GND")
    pad.remove(pad.find("layers"))
    pad.append(parse_string('(layers "F.Cu" "In5.Cu")'))
    write_layer.save(root, pcb)
    assert find(pcb)["status"] == "listed"  # KiCad has a plated pad on every copper layer whatever its layers say (issue 617)
    assert pad.children[1].value == "thru_hole"
    pad.children[1].value = "smd"
    write_layer.save(root, pcb)
    report = find(pcb)
    assert report["status"] == "incomplete" and any("In5.Cu" in u for u in report["unreadable"]), report


def test_a_self_crossing_fill_is_read_as_its_valid_parts(tmp_path: Path) -> None:
    bow = "(pts (xy 170 60) (xy 180 70) (xy 180 60) (xy 170 70))"
    report = find(board(tmp_path, zone(("F.Cu", bow))))
    assert report["totals"][0]["area_mm2"] == 50.0


def test_bad_input_is_an_error(tmp_path: Path) -> None:
    assert find(tmp_path / "missing.kicad_pcb")["reason"].startswith("file not found")
    assert find(board(tmp_path), nets=[])["status"] == "error"


def test_the_board_is_not_changed(tmp_path: Path) -> None:
    pcb = board(tmp_path, zone(("F.Cu", rect(170, 60, 180, 70))))
    before = pcb.read_bytes()
    find(pcb)
    assert pcb.read_bytes() == before
