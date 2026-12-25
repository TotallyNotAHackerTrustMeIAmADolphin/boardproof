"""The measured clearance report (src/boardproof/measured_clearance.py; GitHub issue 360, research 358).

KiCad's own DRC measures the copper distance on a scratch copy with one probe clearance rule; the
project's rules file plays no part. Every case where the measurement is not proven is incomplete (P9).
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from boardproof import board_rules, kicad_cli, measured_clearance as mc, write_layer
from tests import _pair_fixture as fx

# measured in research 358 (pic_programmer, kicad-cli 10.0.7, German UI)
GERMAN = 'Freiraum-Verstoß (Regel "probe" Freiraum 50,0000 mm; tatsächlich 46,1165 mm)'
# KiCad's English source format, "(%s clearance %s; actual %s)" with the rule name "rule '%s'"
ENGLISH = "Clearance violation (rule 'probe' clearance 50.0000 mm; actual 46.1165 mm)"
SENTINEL = {
    "type": "track_width",
    "description": 'Leiterbahnbreite (Regel "boardproof_probe_track" min Breite 1000,0000 mm; tatsächlich 0,2500 mm)',
    "items": [],
}


@pytest.mark.parametrize("text", [GERMAN, ENGLISH])
def test_the_parser_reads_the_german_and_the_english_format(text: str) -> None:
    assert mc.parse_actual(text, "probe") == 46.1165


def test_another_rule_or_an_unknown_text_is_not_parsed() -> None:
    assert mc.parse_actual(GERMAN, "other") is None
    assert mc.parse_actual('Distanz (Regel "probe" 50 mm)', "probe") is None


@pytest.fixture(scope="module")
def board(tmp_path_factory) -> Path:
    return fx.build_pair_board(tmp_path_factory.mktemp("mc"))


def _violation(actual: float, rule: str = mc.RULE_NAME, uuids=("66666666-0000-4000-8000-000000000000", "x")) -> dict:
    return {
        "type": "clearance",
        "description": f"Clearance violation (rule '{rule}' clearance 5.0000 mm; actual {actual:.4f} mm)",
        "items": [{"uuid": u, "pos": {"x": 0, "y": 0}, "description": "d"} for u in uuids],
    }


def fake(violations: list[dict], calls: list | None = None):
    def drc(path, **_kw):
        if calls is not None:
            calls.append(Path(path).with_suffix(".kicad_dru").read_text(encoding="utf-8"))
        return {**fx.EMPTY_REPORT, "violations": list(violations)}

    return drc


def run(board: Path, drc, **kw) -> dict:
    kw.setdefault("pairs", [{"a": "Mains", "b": "Sense"}])
    return mc.report_measured_clearances(board, drc=drc, **kw)


def test_the_minimum_and_its_items_come_from_the_probe(board: Path) -> None:
    out = run(board, fake([_violation(0.3), _violation(0.25), SENTINEL]))
    [p] = out["pairs"]
    assert out["status"] == "complete" and p["status"] == "measured" and p["exact"] is True
    assert p["min_mm"] == 0.25
    first = p["items"][0]
    assert first["uuid"].startswith("66666666") and first["layer"] == "F.Cu" and first["position_mm"] == [130.0, 88.0]
    assert p["items"][1]["position_mm"] is None  # not on the board: no raw token, no position claimed


def test_499_violations_without_progress_is_incomplete(board: Path) -> None:
    out = run(board, fake([_violation(0.25)] * mc.CLEARANCE_CAP + [SENTINEL]))
    [p] = out["pairs"]
    assert p["status"] == "incomplete" and p["exact"] is False and out["status"] == "incomplete"
    assert p["min_mm_upper_bound"] == 0.25 and p["min_mm"] is None


def test_a_capped_run_is_retried_below_its_smallest_value(board: Path) -> None:
    calls: list[str] = []
    reports = iter([[_violation(1.0)] * mc.CLEARANCE_CAP + [SENTINEL], [_violation(0.4), SENTINEL]])

    def drc(path, **_kw):
        calls.append(Path(path).with_suffix(".kicad_dru").read_text(encoding="utf-8"))
        return {**fx.EMPTY_REPORT, "violations": next(reports)}

    [p] = run(board, drc)["pairs"]
    assert p["status"] == "measured" and p["min_mm"] == 0.4 and len(calls) == 2
    assert "(min 1.0100mm)" in calls[1]


def test_a_rerun_that_finds_nothing_below_a_capped_run_is_incomplete(board: Path) -> None:
    reports = iter([[_violation(0.28)] * mc.CLEARANCE_CAP + [SENTINEL], [SENTINEL]])
    [p] = run(board, lambda path, **_kw: {**fx.EMPTY_REPORT, "violations": next(reports)})["pairs"]
    assert p["status"] == "incomplete" and p["min_mm_upper_bound"] == 0.28


def test_the_probe_asks_kicad_for_every_track_error(board: Path) -> None:
    seen: list[dict] = []
    run(board, lambda path, **kw: seen.append(kw) or {**fx.EMPTY_REPORT, "violations": [SENTINEL]})
    assert seen and all(kw.get("all_track_errors") is True for kw in seen)


def test_a_timeout_is_incomplete(board: Path) -> None:
    def drc(path, **_kw):
        raise kicad_cli.KicadCliError("kicad-cli timed out after 600s")

    [p] = run(board, drc)["pairs"]
    assert p["status"] == "incomplete" and "timed out" in p["reason"]


def test_an_unparsed_probe_description_is_incomplete(board: Path) -> None:
    bad = {**_violation(0.3), "description": f'Abstand (Regel "{mc.RULE_NAME}") zu klein'}
    [p] = run(board, fake([_violation(0.5), bad, SENTINEL]))["pairs"]
    assert p["status"] == "incomplete" and "parse" in p["reason"]


def test_a_rules_file_kicad_did_not_load_is_incomplete(board: Path) -> None:
    [p] = run(board, fake([]))["pairs"]
    assert p["status"] == "incomplete" and "load" in p["reason"]


def test_no_probe_violation_is_at_least_the_probe_never_a_minimum(board: Path) -> None:
    [p] = run(board, fake([SENTINEL]), probe_mm=2.0)["pairs"]
    assert p["status"] == "at_least" and p["min_mm"] is None and p["at_least_mm"] == 2.0
    assert p["below_expected"] is None


def test_expect_raises_the_probe_so_below_expected_is_decided(board: Path) -> None:
    calls: list[str] = []
    [p] = run(board, fake([SENTINEL], calls), pairs=[{"a": "Mains", "b": "Sense", "expect_mm": 8}], probe_mm=1.0)["pairs"]
    assert "(min 8.0000mm)" in calls[0] and p["below_expected"] is False and p["status"] == "at_least"
    [p] = run(board, fake([_violation(2.5), SENTINEL]), pairs=[{"a": "Mains", "b": "Sense", "expect_mm": 8}])["pairs"]
    assert p["below_expected"] is True and p["min_mm"] == 2.5


def test_a_short_on_the_board_is_incomplete(board: Path) -> None:
    short = {"type": "shorting_items", "description": "Items shorting", "items": []}
    [p] = run(board, fake([_violation(0.5), short, SENTINEL]))["pairs"]
    assert p["status"] == "incomplete" and "short" in p["reason"]


def test_bad_input_is_refused(board: Path, tmp_path: Path) -> None:
    assert run(board, fake([]), pairs=[])["status"] == "error"
    assert run(board, fake([]), pairs=[{"a": "Mains", "b": "Nope"}])["status"] == "error"
    assert run(board, fake([]), pairs=[{"a": "Ma'ins", "b": "Sense"}])["status"] == "error"
    assert run(board, fake([]), probe_mm=0)["status"] == "error"
    assert run(tmp_path / "none.kicad_pcb", fake([]))["status"] == "error"


def _digest(folder: Path) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.iterdir() if p.is_file()}


def test_a_lowered_rule_does_not_hide_the_real_distance(tmp_path: Path) -> None:
    pcb = fx.build_pair_board(tmp_path)
    lowered = board_rules.propose_board_rules(
        pcb, pair_clearances=[{"a": "Mains", "b": "Sense", "clearance": 0.1}], allow_loosen=True, output_dir=tmp_path / "r"
    )
    pcb = Path(board_rules.confirm_board_rules(pcb, lowered["revision_token"], parity="required", drc=kicad_cli.run_drc)["output_pcb"])
    before = _digest(pcb.parent)
    out = mc.report_measured_clearances(pcb, pairs=[{"a": "Mains", "b": "Sense", "expect_mm": 0.5}], probe_mm=1.0)
    assert _digest(pcb.parent) == before  # the source project is never written
    [p] = out["pairs"]
    # the real distances are 0.25 mm (the two tracks) and 0.2 mm (U1 pads 3/4); the rule says 0.1
    assert p["status"] == "measured" and p["min_mm"] == 0.2 and p["rule_mm"] == 0.1 and p["below_expected"] is True
    assert {i["layer"] for i in p["items"]} == {"F.Cu"}


# review of c228c2e, BLOCKS 1: KiCad zeroes the error limit of an ignored code before any provider runs
# (drc_engine.cpp RunTests: "if( m_designSettings->Ignore( ii ) ) m_errorLimits[ ii ] = 0;"), so the probe rule's
# own (severity error) does not bring the violations back: the result must be incomplete.
@pytest.mark.parametrize("code", ["clearance", "shorting_items"])
def test_an_ignored_severity_in_the_project_is_incomplete(board: Path, monkeypatch, code: str) -> None:
    monkeypatch.setattr(mc, "_read_project", lambda _p: {"board": {"design_settings": {"rule_severities": {code: "ignore"}}}})
    [p] = run(board, fake([SENTINEL]))["pairs"]
    assert p["status"] == "incomplete" and code in p["reason"]


def test_an_unreadable_project_is_incomplete(board: Path, monkeypatch) -> None:
    def boom(_p):
        raise ValueError("bad json")

    monkeypatch.setattr(mc, "_read_project", boom)
    [p] = run(board, fake([_violation(0.3), SENTINEL]))["pairs"]
    assert p["status"] == "incomplete" and "project" in p["reason"]


def test_a_warning_severity_still_counts(board: Path, monkeypatch) -> None:
    monkeypatch.setattr(mc, "_read_project", lambda _p: {"board": {"design_settings": {"rule_severities": {"clearance": "warning"}}}})
    [p] = run(board, fake([{**_violation(0.3), "severity": "warning"}, SENTINEL]))["pairs"]
    assert p["status"] == "measured" and p["min_mm"] == 0.3


def test_run_drc_asks_kicad_for_every_severity(monkeypatch) -> None:
    seen: list = []
    monkeypatch.setattr(kicad_cli, "_run_report", lambda *a, **kw: seen.append(kw) or {})
    kicad_cli.run_drc("x.kicad_pcb", all_track_errors=True)
    assert seen[0]["severity_all"] is True  # warnings are in the parsed report too


# review FOLLOW-UP 2: a clearance violation that does not name the probe rule is never skipped
def test_a_clearance_violation_of_another_rule_is_incomplete(board: Path) -> None:
    [p] = run(board, fake([_violation(0.5), _violation(0.1, rule="netclass 'Default'"), SENTINEL]))["pairs"]
    assert p["status"] == "incomplete" and "probe rule" in p["reason"]


# issue 361: a non-probe clearance violation blocks a pair only when its items may belong to the pair's classes
VCC_TRACK = f"{fx.TRACK_UUID_PREFIX}-0000-4000-8000-000000000000"  # Mains
GND_TRACK = f"{fx.TRACK_UUID_PREFIX}-0000-4000-8000-000000000001"  # Sense
OTHER = "netclass 'Default'"


def test_a_violation_between_other_classes_does_not_block_the_pair(board: Path) -> None:
    drc = fake([_violation(0.5), _violation(0.1, rule=OTHER, uuids=(VCC_TRACK, GND_TRACK)), SENTINEL])
    [p] = run(board, drc, pairs=[{"a": "Sense", "b": "Sense"}])["pairs"]
    assert p["status"] == "measured" and p["min_mm"] == 0.5
    assert p["unrelated_clearance_violations"] == 1


@pytest.mark.parametrize("uuids", [(VCC_TRACK, GND_TRACK), (GND_TRACK, VCC_TRACK)])
def test_a_violation_between_the_pair_classes_is_incomplete(board: Path, uuids) -> None:
    drc = fake([_violation(0.5), _violation(0.1, rule=OTHER, uuids=uuids), SENTINEL])
    [p] = run(board, drc)["pairs"]
    assert p["status"] == "incomplete" and "probe rule" in p["reason"]


@pytest.mark.parametrize("uuids", [(GND_TRACK, "x"), ("x", "y"), (GND_TRACK,), (GND_TRACK, GND_TRACK, VCC_TRACK)])
def test_an_unresolved_item_class_is_incomplete(board: Path, uuids) -> None:
    drc = fake([_violation(0.5), _violation(0.1, rule=OTHER, uuids=uuids), SENTINEL])
    [p] = run(board, drc, pairs=[{"a": "Mains", "b": "Mains"}])["pairs"]
    assert p["status"] == "incomplete"


def test_unrelated_violations_alone_never_measure_without_the_probe(board: Path) -> None:
    drc = fake([_violation(0.1, rule=OTHER, uuids=(VCC_TRACK, GND_TRACK))])  # no sentinel: rules file not loaded
    [p] = run(board, drc, pairs=[{"a": "Sense", "b": "Sense"}])["pairs"]
    assert p["status"] == "incomplete"


def test_a_multi_class_pair_name_matches_its_items(board: Path, monkeypatch) -> None:
    real = board_rules._netclass_chain
    monkeypatch.setattr(board_rules, "_netclass_chain", lambda d, n: ["Mains", "Default"] if n == "VCC" else real(d, n))
    classes = mc._item_classes(board)
    assert "Mains,Default" in classes[VCC_TRACK]
    v = _violation(0.1, rule=OTHER, uuids=(VCC_TRACK, GND_TRACK))
    assert mc._may_be_pair(v, "Mains,Default", "Sense", classes)


def test_a_uuid_two_raw_items_share_stays_unresolved(board: Path, monkeypatch) -> None:
    monkeypatch.setattr(mc.raw_geometry, "direct_uuid", lambda _n: VCC_TRACK)
    assert VCC_TRACK not in mc._item_classes(board)


def test_an_unreadable_net_class_map_keeps_every_violation_blocking(board: Path, monkeypatch) -> None:
    monkeypatch.setattr(mc, "_item_classes", lambda _pcb: (_ for _ in ()).throw(OSError("boom")))
    drc = fake([_violation(0.5), _violation(0.1, rule=OTHER, uuids=(VCC_TRACK, GND_TRACK)), SENTINEL])
    [p] = run(board, drc, pairs=[{"a": "Sense", "b": "Sense"}])["pairs"]
    assert p["status"] == "incomplete"


# issue 706: a plain class name stands for every effective class it is a part of, and each of them is named


@pytest.fixture(scope="module")
def shared(tmp_path_factory) -> Path:
    """VCC: Power_20A,Default (Power_20A defines no clearance); Net-(D1-K): Sig,Power_20A,Default; GND: Sense."""
    pcb = fx.build_pair_board(tmp_path_factory.mktemp("mc706"), classes=False)
    project = pcb.with_suffix(".kicad_pro")
    data = board_rules._read_project(project)
    settings = data["net_settings"]
    full = {k: v for k, v in settings["classes"][0].items() if k != "priority"}
    settings["classes"] += [
        {k: v for k, v in full.items() if k != "clearance"} | {"name": "Power_20A", "priority": 1},
        {k: v for k, v in full.items() if k != "clearance"} | {"name": "Sig", "priority": 0},
        full | {"name": "Sense", "priority": 2},
    ]
    settings["netclass_patterns"] = [
        {"netclass": c, "pattern": n}
        for c, n in (("Power_20A", "VCC"), ("Power_20A", "Net-(D1-K)"), ("Sig", "Net-(D1-K)"), ("Sense", "GND"))
    ]
    write_layer.save_project(data, project)
    return pcb


def test_a_plain_class_name_is_measured_by_kicad_over_every_class_it_stands_for(shared: Path) -> None:
    out = mc.report_measured_clearances(shared, [{"a": "Power_20A", "b": "Sense"}], probe_mm=1.0)
    [p] = out["pairs"]
    assert (p["status"], p["min_mm"]) == ("measured", 0.2)  # U1 pads 3/4, VCC to GND: the net of Power_20A,Default
    assert p["a_classes"] == ["Power_20A,Default", "Sig,Power_20A,Default"] and p["b_classes"] == ["Sense"]
    assert out["classes"]["Power_20A"] == [
        {"name": "Power_20A,Default", "nets": ["VCC"], "copper_without_net": False},
        {"name": "Sig,Power_20A,Default", "nets": ["Net-(D1-K)"], "copper_without_net": False},
    ]
    assert {r["a_class"] for r in p["rule_sources"]} | {r["b_class"] for r in p["rule_sources"]} == {*p["a_classes"], "Sense"}


def test_the_probe_names_the_plain_class_and_default_names_copper_without_a_net(shared: Path) -> None:
    calls: list[str] = []
    out = run(shared, fake([SENTINEL], calls), pairs=[{"a": "Default", "b": "Power_20A,Default"}])
    [p] = out["pairs"]
    assert "A.NetClass == 'Default' && B.NetClass == 'Power_20A,Default'" in calls[-1]
    assert p["a_classes"] == ["Default", "Power_20A,Default", "Sig,Power_20A,Default"]
    assert p["b_classes"] == ["Power_20A,Default"]  # a whole effective name covers only itself
    assert [c["copper_without_net"] for c in out["classes"]["Default"]] == [True, False, False]


def test_an_unknown_class_or_a_part_of_a_name_is_refused(shared: Path) -> None:
    calls: list[str] = []
    for name in ("Nope", "Power", "20A", "power_20a", "Power*", "Default,Power_20A", "Sig,Power_20A"):
        out = run(shared, fake([SENTINEL], calls), pairs=[{"a": name, "b": "Sense"}])
        assert out["status"] == "error" and f"{name!r} is not on the board" in out["reason"], name
        assert "Power_20A" in out["reason"] and "pairs" not in out


@pytest.mark.parametrize("name,others", [("HV", "hv"), ("H*", "HV"), ("default", "Default")])
def test_a_name_kicad_would_match_to_another_class_too_is_refused(name: str, others: str) -> None:
    chains = {"": ("Default",), "N1": (name,), "N2": (others,)}
    rows, problem = mc._covered(name, chains)
    assert rows == [] and problem is not None and others in problem and "without case" in problem


def test_default_is_unknown_when_only_copper_without_a_net_has_it() -> None:
    rows, problem = mc._covered("Default", {"": ("Default",), "N1": ("HV",)})
    assert rows == [] and problem is not None and "is not on the board" in problem
