"""Eurocircuits profile against a copy of its source table (build ticket 324).

Source: Eurocircuits' public classification chart and guideline pages under
https://www.eurocircuits.com/technical-guidelines/pcb-design-guidelines/
(classification, drilled holes, copper layers, legend print, soldermask) and
https://www.eurocircuits.com/services/standard-pool/, read 2026-12-03.
The tables below are written out by hand, independent of the module's own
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

# pattern: (width, spacing, OAR vs TOOLSIZE, OAR vs finished hole (derived: +0.05),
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
                    # TOOLSIZE + 2 x OAR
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
    # worked examples: pattern6/drillC 0.60, pattern8/drillC 0.55, pattern4/drillC 0.65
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
