"""Issue 378: pack_footprints_densely takes the clearance between two footprints from the board
rules (largest net-class clearance of their pad nets, the board minimum, the caller value as a
floor) and names a pair a conditioned custom rule may change as not checked."""

from __future__ import annotations

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import board_rules, dru, write_layer
from boardproof.toolsets import placement

REFS = ["R1", "R2"]


def _tools() -> dict:
    mcp = MCPServer("test")
    placement.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}


def _demo(kicad_demo, default_clearance: float | None = None, dru_text: str | None = None):
    pcb = kicad_demo("pic_programmer") / "pic_programmer.kicad_pcb"
    pro = pcb.with_suffix(".kicad_pro")
    if default_clearance is not None:  # through the project's .kicad_pro writer, never a text edit
        data = board_rules._read_project(pro)
        for nc in data["net_settings"]["classes"]:
            if nc.get("name") == "Default":
                nc["clearance"] = default_clearance
        board_rules._write_project(pro, data)
    if dru_text is not None:  # the test-local .kicad_dru under tmp_path, the tolerated exception of P2
        write_layer.save_bytes(dru_text.encode("utf-8"), pcb.with_suffix(".kicad_dru"), verify=lambda _p: None)
    return pcb


def _gap(pcb, axis: str, refs: list[str] = REFS) -> float:
    boxes, refusal = placement._hull_boxes(pcb, refs)
    assert refusal is None
    lo, hi = (0, 2) if axis == "x" else (1, 3)
    a, b = sorted((boxes[r][0] for r in refs), key=lambda bx: bx[lo])
    return b[lo] - a[hi]


def test_net_class_clearance_above_the_floor_sets_the_gap(kicad_demo) -> None:
    pcb = _demo(kicad_demo, default_clearance=0.6)
    out = _tools()["pack_footprints_densely"](str(pcb), REFS, min_clearance_mm=0.2)
    assert out["status"] in ("ok", "partial"), out
    (pair,) = out["pairs"]
    assert pair["clearance_mm"] == pytest.approx(0.6)
    assert pair["source"] == "netclass:Default"
    assert pair["checked"] is True
    assert _gap(pcb, out["axis"]) == pytest.approx(0.6, abs=1e-4)
    assert out["clearance_by_class_pair"]["Default|Default"]["clearance_mm"] == pytest.approx(0.6)


# packing orders by position: GND (R2) is the first footprint of R1/R2 and the second of R2/R3
@pytest.mark.parametrize("refs", [REFS, ["R2", "R3"]])
def test_one_footprints_wider_class_sets_the_pair(kicad_demo, refs) -> None:
    pcb = _demo(kicad_demo)
    pro = pcb.with_suffix(".kicad_pro")
    data = board_rules._read_project(pro)
    for nc in data["net_settings"]["classes"]:
        if nc["name"] == "POWER":  # the demo's class of GND, which is on R2 only
            nc["clearance"] = 0.9
    board_rules._write_project(pro, data)
    out = _tools()["pack_footprints_densely"](str(pcb), refs)
    (pair,) = out["pairs"]
    assert (pair["clearance_mm"], pair["source"], pair["class_pair"]) == (pytest.approx(0.9), "netclass:POWER", "Default|POWER")
    assert _gap(pcb, out["axis"], refs) == pytest.approx(0.9, abs=1e-4)


def test_caller_value_is_a_floor(kicad_demo) -> None:
    pcb = _demo(kicad_demo, default_clearance=0.1)
    out = _tools()["pack_footprints_densely"](str(pcb), REFS, min_clearance_mm=0.3)
    (pair,) = out["pairs"]
    assert pair["clearance_mm"] == pytest.approx(0.3)
    assert pair["source"] == "caller_floor"
    assert _gap(pcb, out["axis"]) == pytest.approx(0.3, abs=1e-4)


MATCHES_ALL = "(version 1)\n(rule \"wide\"\n\t(condition \"A.NetClass == 'Default'\")\n\t(constraint clearance (min 1mm)))\n"
NEVER = "(version 1)\n(rule \"nobody\"\n\t(condition \"A.NetName == 'NO_SUCH_NET_378'\")\n\t(constraint clearance (min 1mm)))\n"
B_ON_ONE_ITEM = "(version 1)\n(rule \"w\"\n\t(condition \"B.NetName == 'NO_SUCH_NET_378'\")\n\t(constraint track_width (min 1mm)))\n"


LAYER = "(version 1)\n(rule \"outer\"\n\t(layer outer)\n\t(condition \"A.NetName == 'NO_SUCH_NET_378'\")\n\t(constraint clearance (min 1mm)))\n"

COURTYARD = "(version 1)\n(rule \"cy\"\n\t(constraint courtyard_clearance (min 1.5mm)))\n"
PHYSICAL = "(version 1)\n(rule \"ph\"\n\t(constraint physical_clearance (min 1.5mm)))\n"
UNCOND_WIDTH = "(version 1)\n(rule \"tw\"\n\t(constraint track_width (min 1mm)))\n"


def test_board_minimum_above_the_net_class_sets_the_gap(kicad_demo) -> None:
    pcb = _demo(kicad_demo, default_clearance=0.1)
    pro = pcb.with_suffix(".kicad_pro")
    data = board_rules._read_project(pro)
    data["board"]["design_settings"]["rules"]["min_clearance"] = 0.7
    board_rules._write_project(pro, data)
    out = _tools()["pack_footprints_densely"](str(pcb), REFS)
    (pair,) = out["pairs"]
    assert (pair["clearance_mm"], pair["source"]) == (pytest.approx(0.7), "board_minimum")
    assert _gap(pcb, out["axis"]) == pytest.approx(0.7, abs=1e-4)


@pytest.mark.parametrize(("text", "named"), [(MATCHES_ALL, ["wide"]), (NEVER, []), (B_ON_ONE_ITEM, ["w"]), (LAYER, ["outer"]), (COURTYARD, ["cy"]), (PHYSICAL, ["ph"]), (UNCOND_WIDTH, [])])
def test_conditioned_rule_marks_the_pair_not_checked(kicad_demo, text, named) -> None:
    pcb = _demo(kicad_demo, dru_text=text)
    out = _tools()["pack_footprints_densely"](str(pcb), REFS)
    (pair,) = out["pairs"]
    assert pair["checked"] is (not named)
    assert pair.get("may_be_overridden_by", []) == named
    assert out["not_checked_count"] == (1 if named else 0)
    if named:
        assert out["status"] == "partial"


UNCLOSED = "(version 1"
UNREAD_VALUE = "(version 1)\n(rule \"var\"\n\t(constraint clearance (min ${GAP})))\n"  # was dropped, and the pair called checked


@pytest.mark.parametrize(("text", "said"), [(UNCLOSED, "never closed"), (UNREAD_VALUE, "text variable")])
def test_unreadable_custom_rules_move_nothing_until_asked_and_the_class_still_holds(kicad_demo, text, said) -> None:
    pcb = _demo(kicad_demo, default_clearance=0.6, dru_text=text)
    before = pcb.read_bytes()
    out = _tools()["pack_footprints_densely"](str(pcb), REFS, min_clearance_mm=0.2)
    assert (out["status"], out["code"]) == ("incomplete", "board_rules_unreadable") and "moved" not in out
    assert "pic_programmer.kicad_dru" in out["reason"] and said in out["reason"] and "nothing was moved" in out["reason"]
    assert pcb.read_bytes() == before

    asked = _tools()["pack_footprints_densely"](str(pcb), REFS, min_clearance_mm=0.2, acknowledge_unreadable_rules=True)
    (pair,) = asked["pairs"]
    assert (pair["clearance_mm"], pair["source"], pair["checked"]) == (pytest.approx(0.6), "netclass:Default", False)
    assert (asked["status"], asked["not_checked_count"]) == ("partial", 1) and said in pair["reason"]
    assert _gap(pcb, asked["axis"]) == pytest.approx(0.6, abs=1e-4)


def test_a_readable_rule_beside_an_unread_one_stays_a_floor(kicad_demo) -> None:
    text = UNREAD_VALUE + "(rule \"wide\"\n\t(constraint clearance (min 0.9mm)))\n"
    pcb = _demo(kicad_demo, default_clearance=0.6, dru_text=text)
    out = _tools()["pack_footprints_densely"](str(pcb), REFS, acknowledge_unreadable_rules=True)
    assert [(p["clearance_mm"], p["checked"]) for p in out["pairs"]] == [(pytest.approx(0.9), False)]


TWO_CONDITIONS = ("(version 1)\n(rule \"r\"\n\t(condition \"A.NetName == 'NO_SUCH'\")\n\t(condition \"A.Type == 'Pad'\")\n"
                  "\t(constraint clearance (min 2.54mm)))\n")  # KiCad takes the last condition (measured)


@pytest.mark.parametrize(("value", "mm"), [("0.1 in", 2.54), ("40 mil", 1.016)])
def test_a_rule_is_packed_at_the_length_kicad_reads(kicad_demo, value, mm) -> None:
    pcb = _demo(kicad_demo, dru_text=f"(version 1)\n(rule \"r\"\n\t(constraint clearance (min {value})))\n")
    (pair,) = _tools()["pack_footprints_densely"](str(pcb), REFS)["pairs"]
    assert (pair["clearance_mm"], pair["checked"]) == (pytest.approx(mm), True)


def test_the_last_condition_of_a_rule_counts(kicad_demo) -> None:
    (pair,) = _tools()["pack_footprints_densely"](str(_demo(kicad_demo, dru_text=TWO_CONDITIONS)), REFS)["pairs"]
    assert (pair["checked"], pair["may_be_overridden_by"]) == (False, ["r"])


def test_a_value_that_is_not_read_is_no_floor(kicad_demo) -> None:
    text = "(version 1)\n(rule \"r\"\n\t(constraint clearance (min 900 um)))\n"
    pcb = _demo(kicad_demo, default_clearance=0.6, dru_text=text)
    (pair,) = _tools()["pack_footprints_densely"](str(pcb), REFS, acknowledge_unreadable_rules=True)["pairs"]
    assert (pair["clearance_mm"], pair["checked"]) == (pytest.approx(0.6), False)


@pytest.mark.parametrize("fault", ["the parser raises", "a folder of that name"])
def test_a_rules_file_that_cannot_be_opened_or_parsed_moves_nothing(kicad_demo, monkeypatch, fault) -> None:
    pcb = _demo(kicad_demo, dru_text=None if fault.startswith("a folder") else NEVER)
    if fault.startswith("a folder"):
        pcb.with_suffix(".kicad_dru").mkdir()
    else:
        monkeypatch.setattr(dru, "parse", lambda _text: 1 / 0)
    before = pcb.read_bytes()
    out = _tools()["pack_footprints_densely"](str(pcb), REFS)
    assert (out["status"], out["code"]) == ("incomplete", "board_rules_unreadable") and "pic_programmer.kicad_dru" in out["reason"]
    assert pcb.read_bytes() == before


def test_without_a_project_nothing_moves_until_asked_and_kicads_own_clearance_holds(kicad_demo) -> None:
    pcb = _demo(kicad_demo)
    pcb.with_suffix(".kicad_pro").unlink()
    before = pcb.read_bytes()
    out = _tools()["pack_footprints_densely"](str(pcb), REFS, min_clearance_mm=0.05)
    assert (out["status"], out["code"]) == ("incomplete", "board_rules_unreadable")
    assert "there is no pic_programmer.kicad_pro" in out["reason"] and pcb.read_bytes() == before
    asked = _tools()["pack_footprints_densely"](str(pcb), REFS, min_clearance_mm=0.05, acknowledge_unreadable_rules=True)
    (pair,) = asked["pairs"]
    assert (pair["clearance_mm"], pair["source"], pair["checked"]) == (0.2, "kicad_default", False)
    assert asked["status"] == "partial" and _gap(pcb, asked["axis"]) == pytest.approx(0.2, abs=1e-4)


@pytest.mark.parametrize("fault", ["a value KiCad drops", "a folder of that name"])
def test_a_project_that_is_not_applied_stays_refused_when_asked(kicad_demo, fault) -> None:
    pcb = _demo(kicad_demo, default_clearance=-1)  # the class clearance is not known, so it could not hold
    if fault.startswith("a folder"):
        pcb.with_suffix(".kicad_pro").unlink()
        pcb.with_suffix(".kicad_pro").mkdir()
    before = pcb.read_bytes()
    out = _tools()["pack_footprints_densely"](str(pcb), REFS, acknowledge_unreadable_rules=True)
    assert (out["status"], out["code"]) == ("incomplete", "board_rules_unreadable")
    assert "nothing was moved" in out["reason"] and pcb.read_bytes() == before


def test_a_not_checked_pair_makes_a_clean_pack_partial(kicad_demo, monkeypatch) -> None:
    class Clean:
        violation_count = 0

    monkeypatch.setattr(type(write_layer.load_pcb(_demo(kicad_demo))), "run_drc", lambda self, **_k: Clean())
    out = _tools()["pack_footprints_densely"](str(_demo(kicad_demo, dru_text=MATCHES_ALL)), REFS)
    assert (out["post_pack_violation_count"], out["not_checked_count"], out["status"]) == (0, 1, "partial")
    plain = _tools()["pack_footprints_densely"](str(_demo(kicad_demo, dru_text=NEVER)), REFS)
    assert (plain["not_checked_count"], plain["status"]) == (0, "ok")
