"""Eurocircuits profile against a copy of its source table (build ticket 324).

Source: section 8 of docs/research/EUROCIRCUITS-FERTIGUNG.md in the downstream
project single-cell-battery-emulator, commit 8b20cb9 (fetched 2026-12-03).
The tables below are copied from it by hand, independent of the module's own
constants, so a transcription slip in either shows up here.
"""

from __future__ import annotations

import json

import pytest

from boardproof.manufacturing_profiles import (
    EUROCIRCUITS_PROFILE,
    JLCPCB_PROFILE,
    UnsupportedConfigurationError,
    get_profile,
    list_manufacturer_ids,
)

# pattern: (width, spacing, OAR vs TOOLSIZE, OAR vs finished hole "+0,05 abgeleitet",
#           18um (w, s), 35um (w, s) or None, 70um offered)
PATTERN_TABLE = {
    3: (0.250, 0.250, 0.200, 0.250, (0.250, 0.250), (0.250, 0.250), True),
    4: (0.200, 0.200, 0.150, 0.200, (0.200, 0.200), (0.200, 0.200), True),
    5: (0.175, 0.175, 0.150, 0.200, (0.175, 0.175), (0.175, 0.175), False),
    6: (0.150, 0.150, 0.125, 0.175, (0.150, 0.150), (0.150, 0.150), False),
    7: (0.125, 0.125, 0.125, 0.175, (0.125, 0.125), (0.125, 0.125), False),
    8: (0.100, 0.100, 0.100, 0.150, (0.100, 0.100), (0.125, 0.125), False),
    9: (0.090, 0.090, 0.100, 0.150, (0.090, 0.100), (0.125, 0.125), False),
}
# drill: (min_pth, min_npth, min_via_drill, via h2h, pad h2h)
DRILL_TABLE = {
    "A": (0.50, 0.60, 0.50, 0.35, 0.35),
    "B": (0.35, 0.45, 0.35, 0.35, 0.35),
    "C": (0.25, 0.35, 0.25, 0.35, 0.35),
    "D": (0.15, 0.25, 0.15, 0.35, 0.35),
    "E": (0.10, 0.20, 0.10, 0.35, 0.35),
}
OZ = {"18um": 0.5, "35um": 1.0, "70um": 2.0}
SHARED = {
    "min_copper_to_edge_mm": 0.25,
    "min_copper_to_vcut_edge_mm": 0.45,
    "min_silkscreen_width_mm": 0.10,
    "min_silkscreen_text_height_mm": 1.00,
    "min_silkscreen_to_pad_mm": 0.10,
    "min_solder_mask_dam_mm": 0.130,
    "min_solder_mask_to_trace_mm": 0.100,
    "max_board_width_mm": 580.0,
    "max_board_height_mm": 425.0,
    "min_board_width_mm": 5.0,
    "min_board_height_mm": 5.0,
    "max_pth_drill_mm": None,
    "min_pad_size_mm": None,
    "recommended_annular_ring_mm": None,
}


def _expected():
    for cu, oz in OZ.items():
        for p, (_, _, oar_tool, oar_fin, w18, w35, ok70) in PATTERN_TABLE.items():
            if cu == "70um" and not ok70:
                continue
            w, s = {"18um": w18, "35um": w35, "70um": PATTERN_TABLE[p][:2]}[cu]
            for d, (pth, npth, via, vh, ph) in DRILL_TABLE.items():
                yield f"2layer_{cu}_pattern{p}_drill{d}", {
                    "copper_weight_oz": oz,
                    "min_trace_width_mm": w,
                    "min_trace_spacing_mm": s,
                    "min_annular_ring_mm": oar_fin,
                    "min_via_annular_ring_mm": oar_fin,
                    "min_pth_drill_mm": pth,
                    "min_npth_drill_mm": npth,
                    "min_via_drill_mm": via,
                    "min_via_hole_to_hole_mm": vh,
                    "min_pad_hole_to_hole_mm": ph,
                    # section 8: TOOLSIZE + 2 x OAR
                    "min_via_diameter_mm": pth + 0.10 + 2 * oar_tool,
                    **SHARED,
                }


EXPECTED = dict(_expected())


def test_config_set_matches_table():
    assert sorted(EUROCIRCUITS_PROFILE.configs) == sorted(EXPECTED)
    assert len(EXPECTED) == 80


@pytest.mark.parametrize("config_id", sorted(EXPECTED))
def test_every_value_matches_table(config_id):
    rules = EUROCIRCUITS_PROFILE.get_rules(config_id=config_id)
    for name, want in EXPECTED[config_id].items():
        got = getattr(rules, name)
        if want is None:
            assert got is None, name
            assert rules.field_notes[name].startswith("NOT STATED on https://"), name
        else:
            assert got == pytest.approx(want, abs=1e-9), (name, got, want)
    for name in rules.numeric_fields:
        assert name in rules.field_notes, name


def test_annular_ring_converted_from_toolsize_to_finished_hole():
    for p, (_, _, oar_tool, oar_fin, *_rest) in PATTERN_TABLE.items():
        rules = EUROCIRCUITS_PROFILE.get_rules(config_id=f"2layer_35um_pattern{p}_drillC")
        assert rules.min_annular_ring_mm == pytest.approx(oar_tool + 0.05)
        assert rules.min_annular_ring_mm == pytest.approx(oar_fin)
        note = rules.field_notes["min_annular_ring_mm"]
        assert "TOOLSIZE" in note and "finished hole" in note
    # worked examples from section 8: pattern6/drillC 0.60, pattern8/drillC 0.55, pattern4/drillC 0.65
    for cid, dia in (("pattern6_drillC", 0.60), ("pattern8_drillC", 0.55), ("pattern4_drillC", 0.65)):
        assert EUROCIRCUITS_PROFILE.get_rules(config_id=f"2layer_18um_{cid}").min_via_diameter_mm == pytest.approx(dia)


@pytest.mark.parametrize(
    ("config_id", "reason"),
    [
        ("2layer_70um_pattern5_drillC", "70 um"),
        ("2layer_70um_pattern9_drillA", "70 um"),
        ("2layer_35um_pattern10_drillC", "pattern class 10"),
        ("2layer_18um_pattern6_drillF", "drill class F"),
        ("2layer_35um_pattern2_drillC", "unknown config_id"),
        ("4layer_35um_pattern6_drillC", "unknown config_id"),
    ],
)
def test_unmade_or_unknown_config_refused_with_accepted_names(config_id, reason):
    with pytest.raises(UnsupportedConfigurationError) as exc:
        get_profile("eurocircuits").get_rules(config_id=config_id)
    msg = str(exc.value)
    assert reason in msg
    assert "2layer_35um_pattern6_drillC" in msg


def test_missing_config_id_refused():
    with pytest.raises(UnsupportedConfigurationError) as exc:
        EUROCIRCUITS_PROFILE.get_rules(2, 1.0)
    assert "explicit config_id is required" in str(exc.value)
    assert "2layer_18um_pattern3_drillA" in str(exc.value)


def test_registered_and_jlcpcb_unchanged():
    assert list_manufacturer_ids() == ["eurocircuits", "jlcpcb"]
    assert JLCPCB_PROFILE.get_rules(2, 1.0).config_id == "2layer_1oz"
    assert JLCPCB_PROFILE.get_rules(config_id="2layer_2oz").config_id == "2layer_2oz"


@pytest.fixture
def mcp():
    from mcp.server.mcpserver import MCPServer  # noqa: PLC0415

    from boardproof.toolsets import verification  # noqa: PLC0415

    server = MCPServer("test")
    verification.build(server)
    return server


async def _call(mcp, name, **kwargs):
    result = await mcp.call_tool(name, kwargs)
    return json.loads(result.content[0].text)


@pytest.mark.asyncio
async def test_tools_accept_config_id(mcp, tmp_path):
    listed = await _call(mcp, "list_manufacturer_profiles")
    assert "eurocircuits" in [m["id"] for m in listed["manufacturers"]]
    got = await _call(
        mcp, "get_manufacturer_design_rules", manufacturer="eurocircuits", config_id="2layer_35um_pattern6_drillC"
    )
    assert got["status"] == "complete"
    assert got["design_rules"]["values_mm"]["min_annular_ring_mm"] == pytest.approx(0.175)
    refused = await _call(mcp, "get_manufacturer_design_rules", manufacturer="eurocircuits")
    assert refused["status"] == "incomplete"
    assert "2layer_35um_pattern6_drillC" in refused["reason"]
    bad = await _call(
        mcp,
        "pcb_check_manufacturability",
        pcb_paths=[str(tmp_path / "x.kicad_pcb")],
        manufacturer="eurocircuits",
        config_id="2layer_70um_pattern6_drillA",
    )
    assert bad["status"] == "incomplete"
    assert "70 um" in bad["reason"]


@pytest.mark.parametrize(
    ("profile", "layers", "oz", "config_id", "named"),
    [
        (JLCPCB_PROFILE, 2, None, "6layer_plus_2oz", "layer_count=2"),
        (JLCPCB_PROFILE, None, 1.0, "6layer_plus_2oz", "copper_weight_oz=1.0"),
        (EUROCIRCUITS_PROFILE, 4, None, "2layer_35um_pattern6_drillC", "layer_count=4"),
        (EUROCIRCUITS_PROFILE, None, 2.0, "2layer_35um_pattern6_drillC", "copper_weight_oz=2.0"),
    ],
)
def test_config_id_disagreeing_with_given_layer_or_copper_refused(profile, layers, oz, config_id, named):
    with pytest.raises(UnsupportedConfigurationError) as exc:
        profile.get_rules(layers, oz, config_id)
    assert named in str(exc.value) and config_id in str(exc.value)


def test_config_id_agreeing_with_given_layer_and_copper_accepted():
    assert JLCPCB_PROFILE.get_rules(8, 2.0, "6layer_plus_2oz").config_id == "6layer_plus_2oz"
    assert EUROCIRCUITS_PROFILE.get_rules(2, 0.5, "2layer_18um_pattern3_drillA").copper_weight_oz == 0.5


@pytest.mark.asyncio
async def test_tools_check_only_supplied_layer_count_and_echo_config_id(mcp, tmp_path):
    got = await _call(mcp, "get_manufacturer_design_rules", manufacturer="jlcpcb", config_id="6layer_plus_2oz")
    assert got["status"] == "complete"
    assert got["requested_config_id"] == "6layer_plus_2oz"
    bad = await _call(
        mcp, "get_manufacturer_design_rules", manufacturer="jlcpcb", layer_count=2, config_id="6layer_plus_2oz"
    )
    assert bad["status"] == "incomplete"
    chk = await _call(
        mcp,
        "pcb_check_manufacturability",
        pcb_paths=[str(tmp_path / "x.kicad_pcb")],
        manufacturer="jlcpcb",
        layer_count=2,
        config_id="6layer_plus_2oz",
    )
    assert chk["status"] == "incomplete"
    plain = await _call(mcp, "get_manufacturer_design_rules", manufacturer="jlcpcb")
    assert plain["design_rules"]["config_id"] == "2layer_1oz"


@pytest.mark.asyncio
async def test_jlcpcb_defaults_still_echoed_without_config_id(mcp, tmp_path):
    plain = await _call(mcp, "get_manufacturer_design_rules", manufacturer="jlcpcb")
    assert (plain["requested_layer_count"], plain["requested_copper_weight_oz"]) == (2, 1.0)
    chk = await _call(mcp, "pcb_check_manufacturability", pcb_paths=[str(tmp_path / "x.kicad_pcb")], manufacturer="jlcpcb")
    assert (chk["layer_count"], chk["copper_weight_oz"]) == (2, 1.0)


@pytest.mark.parametrize(
    ("layers", "oz"),
    [(None, float("nan")), (None, float("inf")), (None, 0.0), (0, None), (-2, None)],
)
def test_non_finite_or_non_positive_values_refused_with_config_id(layers, oz):
    with pytest.raises(UnsupportedConfigurationError):
        EUROCIRCUITS_PROFILE.get_rules(layers, oz, "2layer_35um_pattern6_drillC")


def test_config_layer_count_only_for_a_single_layer_count():
    assert JLCPCB_PROFILE.config_layer_count("4layer_1oz") is None
    assert JLCPCB_PROFILE.config_layer_count("6layer_plus_1oz") is None
    assert JLCPCB_PROFILE.config_layer_count("2layer_1oz") == 2


def test_compare_to_profile_accepts_range_config_without_layer_count(tmp_path):
    from boardproof.manufacturing_profiles import compare_to_profile  # noqa: PLC0415

    out = compare_to_profile(
        tmp_path / "x.kicad_pcb", "jlcpcb", board_result={"status": "complete"}, config_id="4layer_1oz"
    )
    assert out["fab_config_id"] == "4layer_1oz"
    assert out["layer_count"] is None


def test_get_rules_defaults_to_two_layers_one_oz_without_config_id():
    assert JLCPCB_PROFILE.get_rules().config_id == "2layer_1oz"
    assert JLCPCB_PROFILE.get_rules(None, 2.0).config_id == "2layer_2oz"
    assert JLCPCB_PROFILE.get_rules(4, None).config_id == "4layer_1oz"


@pytest.mark.asyncio
async def test_check_echoes_resolved_config_values(mcp, tmp_path):
    from boardproof.manufacturing_profiles import compare_to_profile  # noqa: PLC0415

    chk = await _call(
        mcp,
        "pcb_check_manufacturability",
        pcb_paths=[str(tmp_path / "x.kicad_pcb")],
        manufacturer="eurocircuits",
        config_id="2layer_18um_pattern6_drillC",
    )
    assert (chk["layer_count"], chk["copper_weight_oz"]) == (2, 0.5)
    out = compare_to_profile(
        tmp_path / "x.kicad_pcb", "eurocircuits", board_result={"status": "incomplete"},
        config_id="2layer_70um_pattern3_drillA",
    )
    assert out["status"] == "incomplete"
    full = compare_to_profile(
        tmp_path / "x.kicad_pcb", "eurocircuits", board_result={"status": "complete"},
        config_id="2layer_70um_pattern3_drillA",
    )
    assert (full["layer_count"], full["copper_weight_oz"]) == (2, 2.0)


def _write_test_board(tmp_path, *body_nodes: str, layers: int = 2, clearance: float = 0.25):
    from kicad_tools.sexp import parse_string

    from boardproof import write_layer

    layer_defs = ['(0 "F.Cu" signal)']
    if layers == 4:
        layer_defs.extend(['(1 "In1.Cu" signal)', '(2 "In2.Cu" signal)'])
    layer_defs.append('(31 "B.Cu" signal)')
    sexp = (
        '(kicad_pcb (version 20240108) (generator "test")'
        f' (layers {" ".join(layer_defs)})'
        ' (net 0 "") (net 1 "VCC")'
        f' {" ".join(body_nodes)})'
    )
    pcb = tmp_path / "board.kicad_pcb"
    write_layer.save(parse_string(sexp), pcb)
    pro = {
        "board": {"design_settings": {"rules": {"min_clearance": clearance}}},
        "net_settings": {"classes": [{"name": "Default", "clearance": clearance, "track_width": 0.25, "via_diameter": 0.6, "via_drill": 0.3}]},
    }
    write_layer.save_project(pro, tmp_path / "board.kicad_pro")
    return pcb


def test_derive_eurocircuits_class_via_ring_drives_pattern_class(tmp_path):
    from boardproof.manufacturing_profiles import derive_eurocircuits_class

    # Track 0.15 mm -> pattern 6; clearance 0.20 mm -> pattern 4;
    # Via 0.60/0.30 mm -> finished ring 0.15 mm -> pattern 8, drill 0.30 mm -> drill C.
    pcb = _write_test_board(
        tmp_path,
        '(segment (start 0 0) (end 10 0) (width 0.15) (layer "F.Cu") (net 1))',
        '(via (at 5 5) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))',
        clearance=0.20,
    )
    res = derive_eurocircuits_class(pcb, copper="18um")
    assert res["status"] == "ok", res
    assert res["pattern_class"] == 8
    assert res["drill_class"] == "C"
    assert res["config_id"] == "2layer_18um_pattern8_drillC"
    assert res["pcb_proto_eligible"] is False  # pattern 8 > 6
    assert any(c["kind"] == "via_annular_ring" and c["at_mm"] == [5.0, 5.0] for c in res["causes"]["pattern"])
    assert any(c["kind"] == "via_drill" and c["at_mm"] == [5.0, 5.0] for c in res["causes"]["drill"])
    assert res["not_measured"]


def test_derive_eurocircuits_class_pcb_proto_eligible_and_npth_drill(tmp_path):
    from boardproof.manufacturing_profiles import derive_eurocircuits_class

    # Track 0.15 mm (pattern 6), clearance 0.15 mm (pattern 6), via 0.65/0.30 mm (ring 0.175 -> pattern 6, drill C).
    # NPTH pad drill 0.40 mm -> needs drill class C (B requires >= 0.45 mm for NPTH).
    pcb = _write_test_board(
        tmp_path,
        '(segment (start 0 0) (end 10 0) (width 0.15) (layer "F.Cu") (net 1))',
        '(via (at 2 2) (size 0.65) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))',
        '(footprint "MountingHole" (layer "F.Cu") (at 10 10) (property "Reference" "H1" (at 0 0))'
        ' (pad "" np_thru_hole circle (at 0 0) (size 0.4 0.4) (drill 0.4) (layers "*.Cu" "*.Mask")))',
        clearance=0.15,
    )
    res = derive_eurocircuits_class(pcb, copper="18um")
    assert res["status"] == "ok", res
    assert res["pattern_class"] == 6
    assert res["drill_class"] == "C"
    assert res["pcb_proto_eligible"] is True
    assert any(c["kind"] == "np_thru_hole_drill" and c["pad"] == "H1." for c in res["causes"]["drill"])


def test_derive_eurocircuits_class_70um_out_of_range_and_incomplete_cases(tmp_path):
    from boardproof.manufacturing_profiles import derive_eurocircuits_class

    assert derive_eurocircuits_class(tmp_path / "missing.kicad_pcb")["status"] == "error"
    assert derive_eurocircuits_class(tmp_path / "missing.kicad_pcb", copper="99um")["status"] == "error"

    (tmp_path / "cu70").mkdir()
    pcb_70 = _write_test_board(
        tmp_path / "cu70",
        '(segment (start 0 0) (end 5 0) (width 0.15) (layer "F.Cu") (net 1))',
        clearance=0.25,
    )
    res_70 = derive_eurocircuits_class(pcb_70, copper="70um")
    assert res_70["status"] == "incomplete"
    assert res_70["pattern_class"] is None
    assert res_70["config_id"] is None
    assert any(c["kind"] == "segment_width" for c in res_70["causes"]["pattern"])

    (tmp_path / "l4").mkdir()
    pcb_4 = _write_test_board(tmp_path / "l4", layers=4)
    res_4 = derive_eurocircuits_class(pcb_4)
    assert res_4["status"] == "incomplete"
    assert res_4["layer_count"] == 4

    (tmp_path / "badvia").mkdir()
    pcb_bad = _write_test_board(
        tmp_path / "badvia",
        '(via (at 1 1) (size 0.6) (layers "F.Cu" "B.Cu") (net 1))',
    )
    res_bad = derive_eurocircuits_class(pcb_bad)
    assert res_bad["status"] == "incomplete"
    assert res_bad["unparsed_items"]


def test_derive_eurocircuits_class_clearance_alone_drives_pattern(tmp_path):
    from boardproof.manufacturing_profiles import derive_eurocircuits_class

    pcb = _write_test_board(
        tmp_path,
        '(segment (start 0 0) (end 10 0) (width 0.3) (layer "F.Cu") (net 1))',
        clearance=0.125,
    )
    res = derive_eurocircuits_class(pcb, copper="18um")
    assert res["status"] == "ok", res
    assert res["pattern_class"] == 7
    assert any(c["kind"] == "clearance_rule" and c["value_mm"] == 0.125 for c in res["causes"]["pattern"])


def test_derive_eurocircuits_class_takes_minimum_declared_clearance(tmp_path):
    from boardproof import write_layer
    from boardproof.manufacturing_profiles import derive_eurocircuits_class

    (tmp_path / "nc").mkdir()
    pcb_nc = _write_test_board(
        tmp_path / "nc",
        '(segment (start 0 0) (end 10 0) (width 0.3) (layer "F.Cu") (net 1))',
        clearance=0.25,
    )
    pro = {
        "board": {"design_settings": {"rules": {"min_clearance": 0.25}}},
        "net_settings": {
            "classes": [
                {"name": "Default", "clearance": 0.25, "track_width": 0.3, "via_diameter": 0.6, "via_drill": 0.3},
                {"name": "Fine", "clearance": 0.125, "track_width": 0.3, "via_diameter": 0.6, "via_drill": 0.3},
            ]
        },
    }
    write_layer.save_project(pro, tmp_path / "nc" / "board.kicad_pro")
    res_nc = derive_eurocircuits_class(pcb_nc, copper="18um")
    assert res_nc["status"] == "ok", res_nc
    assert res_nc["pattern_class"] == 7
    assert any(c["kind"] == "clearance_rule" and c["source"] == "board_netclass:Fine" for c in res_nc["causes"]["pattern"])

    (tmp_path / "dru").mkdir()
    pcb_dru = _write_test_board(
        tmp_path / "dru",
        '(segment (start 0 0) (end 10 0) (width 0.3) (layer "F.Cu") (net 1))',
        clearance=0.25,
    )
    (tmp_path / "dru" / "board.kicad_dru").write_text(
        '(version 1)\n(rule "bga_fanout"\n  (constraint clearance (min 0.125mm))\n)\n',
        encoding="utf-8",
    )
    res_dru = derive_eurocircuits_class(pcb_dru, copper="18um")
    assert res_dru["status"] == "ok", res_dru
    assert res_dru["pattern_class"] == 7
    assert any(
        c["kind"] == "clearance_rule" and c["source"] == "board_custom_rule:bga_fanout"
        for c in res_dru["causes"]["pattern"]
    )


def test_derive_eurocircuits_class_missing_project_file_fails_closed(tmp_path):
    from boardproof.manufacturing_profiles import derive_eurocircuits_class

    pcb = _write_test_board(
        tmp_path,
        '(segment (start 0 0) (end 10 0) (width 0.3) (layer "F.Cu") (net 1))',
    )
    (tmp_path / "board.kicad_pro").unlink()
    res = derive_eurocircuits_class(pcb, copper="18um")
    assert res["status"] == "incomplete", res
    assert res["unparsed_items"]


def test_derive_eurocircuits_class_oval_drill_arc_width_offset_and_bad_net(tmp_path):
    from boardproof.manufacturing_profiles import derive_eurocircuits_class

    pcb = _write_test_board(
        tmp_path,
        '(arc (start 0 0) (mid 1 1) (end 2 0) (width 0.15) (layer "F.Cu") (net "bad"))',
        '(footprint "CONN" (layer "F.Cu") (at 10 10) (property "Reference" "J1" (at 0 0))'
        ' (pad "1" thru_hole oval (at 0 0) (size 1.0 1.4) (drill oval 0.4 0.8 (offset 0.1 0.0)) (layers "*.Cu" "*.Mask")))',
        clearance=0.25,
    )
    res = derive_eurocircuits_class(pcb, copper="18um")
    assert res["status"] == "ok", res
    assert res["drill_class"] == "B"  # min(0.4, 0.8) = 0.40 mm PTH -> class B (>= 0.35 mm)
    assert any(c["kind"] == "arc_width" and c["net"] is None for c in res["causes"]["pattern"])
    # Check offset: (1.0 - 0.4) / 2 - 0.1 = 0.20 mm (tighter than 0.30 mm without offset)
    pcb_tight_offset = _write_test_board(
        tmp_path,
        '(arc (start 0 0) (mid 1 1) (end 2 0) (width 0.3) (layer "F.Cu") (net "bad"))',
        '(footprint "CONN" (layer "F.Cu") (at 10 10) (property "Reference" "J1" (at 0 0))'
        ' (pad "1" thru_hole oval (at 0 0) (size 1.0 1.4) (drill oval 0.4 0.8 (offset 0.15 0.0)) (layers "*.Cu" "*.Mask")))',
        clearance=0.25,
    )
    res_off = derive_eurocircuits_class(pcb_tight_offset, copper="18um")
    assert res_off["status"] == "ok", res_off
    assert any(
        c["kind"] == "pad_annular_ring" and c["value_mm"] == 0.15
        for c in res_off["causes"]["pattern"]
    )


