"""Issue 518: run_pre_order_check bundles the checks before a board is ordered.

The board that passes the gate with parity is the ``verify_pass_base`` fixture beside the schematic it was built
from (``simple_led``). The gate and the exports run in the real ``kicad-cli``; only tests of how the states are put
together replace a check, at the function the tool calls.
"""

from __future__ import annotations

import ast

import hashlib
import json
import shutil
import zipfile
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp
from mcp.client import Client

from boardproof import copper_edge, decoupling_check, gate_state, part_review, silk_minimums, write_layer
from boardproof import pre_order_check as poc
from boardproof import verify_board as gate
from boardproof.server import build_server
from boardproof.toolsets import manufacturing as mf
from tests._fixture_copy import copy_fixture

FIXTURES = Path(__file__).parent / "fixtures"
NAME = "verify_pass_base"


def _project(tmp_path: Path, name: str = NAME) -> Path:
    folder = tmp_path / "project"
    copy_fixture(FIXTURES / NAME, folder, ignore=shutil.ignore_patterns("build.py"))
    shutil.copyfile(FIXTURES / "simple_led.kicad_sch", folder / f"{NAME}.kicad_sch")
    if name != NAME:
        for path in list(folder.iterdir()):
            path.rename(folder / path.name.replace(NAME, name))
    return folder / f"{name}.kicad_pcb"


def _title(path: Path, rev: str) -> None:
    root = write_layer.load(path)
    for old in [c for c in root.children if not c.is_atom and c.name == "title_block"]:
        root.remove(old)
    root.children.insert(4, SExp.list("title_block", SExp.list("rev", write_layer.string(rev))))
    write_layer.save(root, path)


def _silk(pcb: Path, text: str, *, height: float = 1.0, stroke: float = 0.15, hide: bool = False) -> None:
    root = write_layer.load(pcb)
    effects = SExp.list("effects", SExp.list("font", SExp.list("size", height, height), SExp.list("thickness", stroke)))
    if hide:
        effects.append(SExp.list("hide", SExp.atom("yes")))
    root.append(SExp.list("gr_text", write_layer.string(text), SExp.list("at", 145.0, 80.0, 0.0),
                          SExp.list("layer", write_layer.string("F.SilkS")), effects))
    write_layer.save(root, pcb)


def _set_project(pcb: Path, change) -> None:
    path = pcb.with_suffix(".kicad_pro")
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    write_layer.save_project(data, path)


def _tree(folder: Path) -> dict[str, str]:
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.rglob("*")) if p.is_file()}


def _baseline(pcb: Path, tmp_path: Path) -> str:
    """Pinned beside the board, then kept outside the project."""
    pinned = Path(gate.pin_baseline_file(pcb)["baseline_path"])
    kept = tmp_path / "baseline.json"
    shutil.move(pinned, kept)
    pinned.parent.rmdir()
    return str(kept)


@pytest.fixture
def stubbed(monkeypatch):
    """The gate and the export replaced by answers that find nothing, so the states of the other items are what is tested."""
    answers = {"gate": {"verdict": "PASS", "warnings": [], "lowered_checks": [], "rule_loosening": {"status": "none_found"},
                        "unconnected": [], "violations": [], "incomplete_reasons": []}}

    def export(pcb, out, **_kwargs):
        out = Path(out)
        (out / "gerbers").mkdir(parents=True)
        with zipfile.ZipFile(out / "gerbers" / "gerbers.zip", "w") as archive:
            archive.writestr(f"{Path(pcb).stem}-F_Cu.gtl", "%TF.CreationDate,2026-01-01*%\n%FSLAX46Y46*%\nD10*\n")
            archive.writestr(f"{Path(pcb).stem}-PTH.drl", "M48\nT1C1.000\n")
        (out / "bom_jlcpcb.csv").write_text("Comment,Designator\n", encoding="utf-8")
        (out / "cpl_jlcpcb.csv").write_text("Designator\n", encoding="utf-8")
        return {"status": "ok", "gerbers": str(out / "gerbers" / "gerbers.zip"), "bom": str(out / "bom_jlcpcb.csv"),
                "placement": str(out / "cpl_jlcpcb.csv"), "parts_without_part_number": [], "not_in_bom": []}

    monkeypatch.setattr(gate, "verify_board", lambda *_a, **_k: dict(answers["gate"]))
    monkeypatch.setattr(mf, "export_manufacturing_package", export)
    return answers


def _run(pcb: Path, out: Path, **kwargs) -> dict:
    return poc.run_pre_order_check(pcb, out, **{"parity": "required", **kwargs})


# --------------------------------------------------------------------------- the real run


@pytest.mark.asyncio
async def test_a_real_run_through_the_server_bundles_every_item_and_only_reads_the_project(tmp_path):
    pcb = _project(tmp_path)
    _title(pcb, "1.4")
    _title(pcb.with_suffix(".kicad_sch"), "1.4")
    _silk(pcb, "LED board v1.4")
    _set_project(pcb, lambda d: d["board"]["design_settings"]["rules"].update(min_copper_edge_clearance=0.3))
    baseline = _baseline(pcb, tmp_path)
    old = mf.export_manufacturing_package(pcb, tmp_path / "old")  # the order files that are already there
    assert old["status"] == "ok", old
    before = _tree(pcb.parent)

    async with Client(build_server(), mode="auto") as client:
        await client.call_tool("load_toolset", {"name": "manufacturing"})
        answer = await client.call_tool("run_pre_order_check", {
            "pcb_path": str(pcb), "output_dir": str(tmp_path / "order"), "parity": "required", "baseline_path": baseline,
            "order_files_dir": str(tmp_path / "old"), "not_applicable": {"decoupling_distance": "no IC on the board"}})
    result = answer.structured_content or json.loads(answer.content[0].text)

    assert _tree(pcb.parent) == before
    items = result["items"]
    assert tuple(items) == poc.ITEMS
    assert items["board_gate"]["verdict"] == "PASS", items["board_gate"]
    assert result["states"] == {
        "board_gate": "warnings",  # KiCad's own library and parity warnings
        "schematic_check": "warnings",  # KiCad's own ERC warnings
        "vias_in_pads": "no_findings",
        "bom_fields": "warnings",  # no LCSC number on any part
        "silkscreen_minimums": "no_findings", "decoupling_distance": "warnings", "copper_to_edge": "no_findings",
        "fab_limits": "no_findings",
        "revision_marking": "no_findings",
        "order_files": "no_findings", "order_files_match": "no_findings", "part_review": "no_findings",
        "polarity": "incomplete",  # the pads of D1 have no pin name
    }, json.dumps({k: v.get("reasons") for k, v in items.items()}, indent=1)
    assert result["status"] == "incomplete"
    assert any("D1" in point for point in result["not_known"])
    assert items["bom_fields"]["parts_without_part_number"] == ["D1", "J1", "R1"]
    assert items["order_files_match"]["same_count"] >= 12
    with zipfile.ZipFile(tmp_path / "order" / "gerbers" / "gerbers.zip") as archive:
        assert any(n.endswith(".drl") for n in archive.namelist()) and any(n.endswith("F_Cu.gtl") for n in archive.namelist())
    # the run is a verify_board run: the gate field agrees with the verdict beside it
    assert (result["gate"]["verdict"], result["gate"]["stale"]) == ("PASS", False), result["gate"]
    assert gate_state.GRADED_KEY not in result


def test_a_real_failing_board_is_reported_with_the_gates_lists_and_still_gets_every_item(tmp_path):
    folder = tmp_path / "golden"
    copy_fixture(FIXTURES / "golden_attiny1616_board", folder)
    pcb = folder / "golden_attiny1616_board.kicad_pcb"
    result = _run(pcb, tmp_path / "order", order_files_dir=str(folder / "manufacturing"))
    gated = result["items"]["board_gate"]
    assert result["status"] == "findings" and gated["state"] == "findings" and gated["verdict"] == "FAIL"
    assert len(gated["verify_board"]["unconnected"]) == 11  # complete, not counted
    match = result["items"]["order_files_match"]  # written by KiCad 10.0.5 with one drill file
    assert match["state"] == "findings"
    assert "golden_attiny1616_board-PTH.drl" in match["only_fresh"]
    assert "gerbers/gerbers.zip:golden_attiny1616_board.drl" in match["only_existing"]
    assert any(w.endswith("F_Cu.gtl") for w in match["other_kicad_version"]), match


# --------------------------------------------------------------------------- the worst item decides


def test_states_are_ordered_and_an_unknown_state_is_incomplete():
    assert poc.worst(["no_findings", "not_applicable"]) == "no_findings"
    assert poc.worst(["no_findings", "warnings"]) == "warnings"
    assert poc.worst(["warnings", "incomplete"]) == "incomplete"
    assert poc.worst(["incomplete", "findings"]) == "findings"
    assert poc.worst(["no_findings", "fine"]) == "incomplete"
    assert poc.worst([]) == "incomplete"


@pytest.mark.parametrize(("answer", "state"), [
    ({"verdict": "PASS", "warnings": [], "rule_loosening": {"status": "none_found"}}, "no_findings"),
    ({"verdict": "PASS", "warnings": [{"type": "x"}], "rule_loosening": {"status": "none_found"}}, "warnings"),
    ({"verdict": "PASS", "warnings": [], "lowered_checks": [{"check": "silk"}], "rule_loosening": {"status": "none_found"}}, "warnings"),
    ({"verdict": "PASS", "warnings": [], "rule_loosening": {"status": "unproven"}}, "warnings"),
    ({"verdict": "PASS", "warnings": []}, "warnings"),
    ({"verdict": "FAIL", "unconnected": [{}]}, "findings"),
    ({"verdict": "INCOMPLETE", "incomplete_reasons": ["rules not pinned"]}, "incomplete"),
    ({"verdict": "pass"}, "incomplete"),
    ({}, "incomplete"),
])
def test_only_a_verify_board_pass_leaves_the_board_item_without_findings(answer, state):
    assert poc._board_gate(answer, False)["state"] == state


@pytest.mark.parametrize("item", poc.ITEMS)
def test_an_item_that_raises_is_incomplete_and_so_is_the_answer(tmp_path, monkeypatch, stubbed, item):
    def boom(*_args, **_kwargs):
        raise RuntimeError("no answer")

    owner, name = {
        "board_gate": (gate, "verify_board"), "schematic_check": (poc, "_check_project"),
        "vias_in_pads": (poc.pad_vias, "check_vias_in_pads"), "bom_fields": (poc.bom_lcsc, "check_bom"),
        "silkscreen_minimums": (silk_minimums, "below_minimums"), "decoupling_distance": (decoupling_check, "check_decoupling_placement"),
        "copper_to_edge": (copper_edge, "find_copper_outside_edge"), "fab_limits": (poc.fab_measure, "measure"), "revision_marking": (poc.title_block, "read_fields"),
        "order_files": (mf, "export_manufacturing_package"), "order_files_match": (poc, "compare_order_files"),
        "part_review": (part_review, "review"),
        "polarity": (poc.polarity_check, "check"),
    }[item]
    monkeypatch.setattr(owner, name, boom)
    result = _run(_project(tmp_path), tmp_path / "order", order_files_dir=str(FIXTURES / "golden_attiny1616_board" / "manufacturing"))
    assert result["states"][item] == "incomplete"
    assert "RuntimeError: no answer" in result["items"][item]["reasons"][0]
    assert poc.STATES.index(result["status"]) >= poc.STATES.index("incomplete")
    if item == "board_gate":
        assert gate_state.GRADED_KEY not in result  # no run, nothing to record


def test_a_project_that_changes_during_the_run_makes_every_item_incomplete(tmp_path, monkeypatch, stubbed):
    pcb = _project(tmp_path)

    def edits(*_a, **_k):
        _silk(pcb, "edited")
        return dict(stubbed["gate"])

    monkeypatch.setattr(gate, "verify_board", edits)
    result = _run(pcb, tmp_path / "order")
    assert all(poc.STATES.index(s) >= poc.STATES.index("incomplete") for s in result["states"].values())
    assert "changed during the run" in result["items"]["board_gate"]["reasons"][0]
    assert gate_state.GRADED_KEY not in result


def test_a_project_that_cannot_be_hashed_is_incomplete(tmp_path, monkeypatch, stubbed):
    monkeypatch.setattr(gate_state, "_MAX_FILES", 0)
    result = _run(_project(tmp_path), tmp_path / "order")
    assert result["states"]["board_gate"] == "incomplete"
    assert "could not be hashed" in result["items"]["board_gate"]["reasons"][0]


def test_a_schematic_outside_the_boards_folder_is_watched_too(tmp_path, monkeypatch, stubbed):
    pcb = _project(tmp_path)
    (tmp_path / "sheets").mkdir()
    root = tmp_path / "sheets" / f"{NAME}.kicad_sch"
    shutil.move(pcb.with_suffix(".kicad_sch"), root)

    def edits(*_a, **_k):
        _title(root, "9")
        return dict(stubbed["gate"])

    monkeypatch.setattr(gate, "verify_board", edits)
    result = _run(pcb, tmp_path / "order", schematic_path=str(root))
    assert "changed during the run" in result["items"]["board_gate"]["reasons"][0]


# --------------------------------------------------------------------------- refusals write nothing


def _refused(tmp_path: Path, pcb: Path, out: Path, **kwargs) -> str:
    before = _tree(tmp_path)
    result = _run(pcb, out, **kwargs)
    assert result["status"] == "refused", result
    assert _tree(tmp_path) == before
    return result["reason"]


def test_an_output_folder_in_the_project_or_with_files_is_refused(tmp_path, stubbed):
    pcb = _project(tmp_path)
    assert "outside the project" in _refused(tmp_path, pcb, pcb.parent / "order")
    (tmp_path / "link").symlink_to(pcb.parent, target_is_directory=True)
    assert "outside the project" in _refused(tmp_path, pcb, tmp_path / "link" / "a" / "b")
    assert not (pcb.parent / "a").exists() and not (pcb.parent / "order").exists()
    used = tmp_path / "used"
    used.mkdir()
    (used / "old.txt").write_text("x", encoding="utf-8")
    assert "new or empty" in _refused(tmp_path, pcb, used)
    assert "new or empty" in _refused(tmp_path, pcb, used / "old.txt")


def test_an_output_folder_inside_a_separate_schematic_folder_is_refused(tmp_path, stubbed):
    pcb = _project(tmp_path)
    (tmp_path / "sheets").mkdir()
    root = tmp_path / "sheets" / "led.kicad_sch"
    shutil.move(pcb.with_suffix(".kicad_sch"), root)
    assert "outside the project" in _refused(tmp_path, pcb, tmp_path / "sheets" / "order", schematic_path=str(root))


def test_an_output_folder_inside_the_existing_order_files_is_refused(tmp_path, stubbed):
    pcb = _project(tmp_path)
    (tmp_path / "fab").mkdir()
    reason = _refused(tmp_path, pcb, tmp_path / "fab" / "new", order_files_dir=str(tmp_path / "fab"))
    assert "compared with themselves" in reason
    assert "compared with themselves" in _refused(tmp_path, pcb, tmp_path / "fab", order_files_dir=str(tmp_path / "fab"))


@pytest.mark.parametrize("left_out", [{"board_gate": "trust me"}, {"order_files_match": " "}, {"order_files_match": 1}, ["order_files_match"]])
def test_only_the_two_items_a_board_may_not_have_can_be_left_out(tmp_path, stubbed, left_out):
    assert "not_applicable" in _refused(tmp_path, _project(tmp_path), tmp_path / "order", not_applicable=left_out)


def test_a_missing_board_is_refused(tmp_path, stubbed):
    assert "file not found" in _refused(tmp_path, tmp_path / "no.kicad_pcb", tmp_path / "order")


# --------------------------------------------------------------------------- items on the existing checks


def _choice(layers=2):
    return lambda: (layers, 1.0, None)


def test_a_visible_text_below_the_fabs_minimum_is_a_finding_and_a_hidden_one_is_not(tmp_path):
    pcb = _project(tmp_path)
    _silk(pcb, "small but hidden", height=0.5, hide=True)
    item = poc._silkscreen(pcb, "jlcpcb", _choice(), False)
    assert (item["state"], item["hidden_texts_not_counted"]) == ("no_findings", 1)
    _silk(pcb, "small", height=0.8)
    item = poc._silkscreen(pcb, "jlcpcb", _choice(), False)
    assert item["state"] == "findings" and [t["text"] for t in item["texts"]] == ["small"]
    assert item["minimums"] == {"height_mm": 1.0, "thickness_mm": 0.15, "source": "jlcpcb"}


def test_an_unknown_manufacturer_or_a_wrong_layer_count_is_incomplete(tmp_path, stubbed):
    pcb = _project(tmp_path)
    states = _run(pcb, tmp_path / "o1", manufacturer="nobody")["states"]
    assert (states["silkscreen_minimums"], states["copper_to_edge"]) == ("incomplete", "incomplete")
    result = _run(pcb, tmp_path / "o2", layer_count=4)
    assert result["states"]["silkscreen_minimums"] == "incomplete"
    assert "the board has 2 copper layers" in result["items"]["silkscreen_minimums"]["reasons"][0]


def test_a_config_id_names_the_rule_set(tmp_path):
    root = write_layer.load(_project(tmp_path))
    assert poc._fab_choice(root, None, None, None) == (2, 1.0, None)
    assert poc._fab_choice(root, None, None, "some_config") == (None, None, "some_config")


def _edge(pcb: Path, **graded) -> dict:
    return poc._copper_to_edge(pcb, "jlcpcb", _choice(), {"verdict": "PASS", "violations": [], "incomplete_reasons": [], **graded}, False)


def test_copper_to_edge_needs_the_boards_rule_the_gate_run_and_the_outline(tmp_path):
    pcb = _project(tmp_path)
    assert _edge(pcb)["state"] == "incomplete"  # the fixture's edge rule is 0: KiCad checks nothing
    _set_project(pcb, lambda d: d["board"]["design_settings"]["rules"].update(min_copper_edge_clearance=0.1))
    item = _edge(pcb)
    assert item["state"] == "findings" and "below the fab's 0.2 mm" in item["reasons"][0]
    _set_project(pcb, lambda d: d["board"]["design_settings"]["rules"].update(min_copper_edge_clearance=0.3))
    assert _edge(pcb)["state"] == "no_findings"
    assert _edge(pcb, verdict="FAIL", violations=[{"type": "clearance"}])["state"] == "no_findings"
    near = _edge(pcb, verdict="FAIL", violations=[{"type": "copper_edge_clearance"}], incomplete_reasons=["x"])
    assert near["state"] == "findings"
    assert _edge(pcb, verdict="FAIL", incomplete_reasons=["a run did not finish"])["state"] == "incomplete"
    assert _edge(pcb, verdict="INCOMPLETE")["state"] == "incomplete"
    assert poc._copper_to_edge(pcb, "jlcpcb", _choice(), {}, False)["state"] == "incomplete"


def test_copper_past_the_outline_is_a_finding(tmp_path):
    pcb = _project(tmp_path)
    root = write_layer.load(pcb)
    segment = next(c for c in root.children if not c.is_atom and c.name == "segment")
    segment.find("end").set_value(0, 20.0)
    write_layer.save(root, pcb)
    item = _edge(pcb)
    assert item["state"] == "findings" and item["copper_outside_count"] == 1


def test_decoupling_is_not_applicable_only_when_declared_and_uncontradicted(tmp_path, monkeypatch):
    pcb = _project(tmp_path)
    assert poc._decoupling(pcb, None, None)["state"] == "incomplete"
    item = poc._decoupling(pcb, None, "no IC")  # J1 and R1 sit on VCC and were not judged
    assert item["state"] == "warnings" and "J1, R1" in item["reasons"][0]
    real = decoupling_check.check_decoupling_placement(pcb)

    def state(skipped=(), shared=(), excluded=()):
        answer = {**real, "skipped": list(skipped), "classification": {
            **real["classification"], "unclassified_shared_nets": list(shared), "excluded_by_reference_rule_on_supply_nets": list(excluded)}}
        monkeypatch.setattr(decoupling_check, "check_decoupling_placement", lambda *_a, **_k: answer)
        return poc._decoupling(pcb, None, "no IC")["state"]

    assert state() == "not_applicable"
    assert state(shared=[{"net": "/A", "capacitors": ["C1"], "ics": ["U1"]}]) == "warnings"  # the manager, issue 842: a declaration is a warning that names them
    assert state(skipped=[{"reference": "C1", "reason": "duplicate_reference"}]) == "incomplete"
    assert state(excluded=["KC1"]) == "warnings"


def test_decoupling_flags_and_gaps_are_warnings(monkeypatch):
    pcb = FIXTURES / "golden_attiny1616_board" / "golden_attiny1616_board.kicad_pcb"
    real = decoupling_check.check_decoupling_placement(pcb)
    assert real["status"] == "ok"

    def state(**summary):
        answer = {**real, "summary": {**real["summary"], "flagged": 0, "coverage_complete": True, "coverage_gaps": [], **summary}}
        monkeypatch.setattr(decoupling_check, "check_decoupling_placement", lambda *_a, **_k: answer)
        return poc._decoupling(pcb, None, None)["state"]

    assert state() == "no_findings"
    assert state(flagged=1) == "warnings"
    assert state(coverage_complete=False, coverage_gaps=["skipped"]) == "warnings"


def test_decoupling_that_was_measured_is_reported_although_declared_not_applicable():
    pcb = FIXTURES / "golden_attiny1616_board" / "golden_attiny1616_board.kicad_pcb"
    assert poc._decoupling(pcb, None, "none")["summary"] == decoupling_check.check_decoupling_placement(pcb)["summary"]
    assert poc._decoupling(pcb, None, "none")["state"] != "not_applicable"


def test_a_silkscreen_text_that_cannot_be_measured_is_incomplete(tmp_path):
    pcb = _project(tmp_path)
    root = write_layer.load(pcb)
    root.append(SExp.list("gr_text", write_layer.string("no stroke"), SExp.list("at", 145.0, 80.0, 0.0), SExp.list("layer", write_layer.string("F.SilkS")),
                          SExp.list("effects", SExp.list("font", SExp.list("size", 1.0, 1.0)))))
    write_layer.save(root, pcb)
    item = poc._silkscreen(pcb, "jlcpcb", _choice(), False)
    assert item["state"] == "incomplete" and [t["text"] for t in item["not_measured"]] == ["no stroke"]


def test_an_outline_that_cannot_be_read_is_incomplete(tmp_path, monkeypatch):
    pcb = _project(tmp_path)
    _set_project(pcb, lambda d: d["board"]["design_settings"]["rules"].update(min_copper_edge_clearance=0.3))
    monkeypatch.setattr(copper_edge, "find_copper_outside_edge", lambda _p, **_k: {"status": "incomplete", "reason": "open outline", "findings": []})
    item = _edge(pcb)
    assert item["state"] == "incomplete" and item["reasons"] == ["open outline"]


def test_a_copper_measurement_that_is_not_complete_leaves_the_edge_item_incomplete(tmp_path, monkeypatch):
    pcb = _project(tmp_path)
    _set_project(pcb, lambda d: d["board"]["design_settings"]["rules"].update(min_copper_edge_clearance=0.3))
    assert _edge(pcb)["state"] == "no_findings"
    real = copper_edge.find_copper_near_edge
    monkeypatch.setattr(copper_edge, "find_copper_near_edge",
                        lambda *a, **k: {**real(*a, **k), "status": "incomplete", "reason": "one item was not read"})
    item = _edge(pcb)
    assert (item["state"], item["reasons"]) == ("incomplete", ["one item was not read"])


def test_a_silkscreen_check_that_is_not_complete_leaves_the_item_incomplete(tmp_path, monkeypatch):
    pcb = _project(tmp_path)
    assert poc._silkscreen(pcb, "jlcpcb", _choice(), False)["state"] == "no_findings"
    real = silk_minimums.below_minimums
    monkeypatch.setattr(silk_minimums, "below_minimums",
                        lambda *a, **k: {**real(*a, **k), "status": "incomplete", "reason": "the texts were not all read"})
    item = poc._silkscreen(pcb, "jlcpcb", _choice(), False)
    assert (item["state"], item["reasons"]) == ("incomplete", ["the texts were not all read"])


def test_a_lowered_erc_check_that_reports_no_error_is_said(tmp_path):
    pcb = _project(tmp_path)
    _set_project(pcb, lambda d: d.setdefault("erc", {}).setdefault("rule_severities", {}).update(lib_symbol_issues="ignore"))
    item = poc._schematic_check(pcb.with_suffix(".kicad_sch"), None, False)
    assert item["state"] == "warnings"
    assert "ERC check(s) below KiCad's default: lib_symbol_issues" in item["reasons"], item["reasons"]


def test_erc_warnings_without_an_erc_error_are_not_no_findings(tmp_path):
    pcb = _project(tmp_path)
    item = poc._schematic_check(pcb.with_suffix(".kicad_sch"), None, False)
    assert item["totals"]["erc_by_severity"] == {"warning": 2} and item["lowered_checks"] == []
    assert item["state"] == "warnings"
    assert item["reasons"] == ["check_project has other findings, none of them an ERC error: see its totals (ERC warnings, connectivity, sheets, model paths)"]


def test_the_bom_item_names_every_gap(tmp_path, monkeypatch):
    pcb = _project(tmp_path)
    line = {"reference": "R1", "lcsc": "C1", "placed_footprint": "x", "findings": [], "name_check": {"status": "ok"}}
    clean = {"ok": True, "sheet_problems": [], "line_count": 1, "error_count": 0, "error_references": [], "warning_count": 0, "value_findings": [],
             "skipped_counts": {"no_lib_id": 0}, "fit_summary": {"match": 1, "mismatch": 0, "unknown": 0}, "lines": [line]}

    def item(**change):
        monkeypatch.setattr(poc.bom_lcsc, "check_bom", lambda *_a, **_k: {**clean, **change})
        return poc._bom_fields(pcb, pcb.with_suffix(".kicad_sch"), {"bom": "x", "parts_without_part_number": []}, False)

    assert item()["state"] == "no_findings"
    assert item(skipped_counts={"no_lib_id": 1})["state"] == "warnings"
    assert item(fit_summary={"match": 0, "mismatch": 0, "unknown": 1})["state"] == "warnings"
    assert item(warning_count=1)["state"] == "warnings"
    for code, state in (("lcsc_values_not_compared", "incomplete"), ("lcsc_on_different_values", "findings")):  # issue 717
        found = item(warning_count=1, value_findings=[{"code": code, "lcsc": "C1", "parts": [], "message": "C1 names both"}])
        assert found["state"] == state and found["reasons"][0] == "C1 names both"
    no_mpn = item(lines=[{**line, "name_check": {"status": "no_name_field"}}])
    assert no_mpn["state"] == "warnings" and no_mpn["parts_with_lcsc_without_mpn"] == ["R1"]


def test_the_bom_item_takes_errors_warnings_and_missing_part_numbers(tmp_path, monkeypatch):
    pcb = _project(tmp_path)
    root = pcb.with_suffix(".kicad_sch")
    export = {"bom": "x.csv", "parts_without_part_number": ["J1"]}
    item = poc._bom_fields(pcb, root, export, False)
    assert item["state"] == "warnings" and any("J1" in r for r in item["reasons"])
    assert {f["code"] for ln in item["lines"] for f in ln["findings"]} == {"lcsc_missing"}
    assert poc._bom_fields(pcb, root, {"bom": None}, False)["state"] == "incomplete"
    assert poc._bom_fields(pcb, tmp_path / "no.kicad_sch", export, False)["state"] == "incomplete"
    real = poc.bom_lcsc.check_bom
    for change, state in (({"error_count": 1, "error_references": ["R1"]}, "findings"), ({"sheet_problems": ["a sheet is missing"]}, "incomplete"),
                          ({"line_count": 0}, "incomplete")):
        monkeypatch.setattr(poc.bom_lcsc, "check_bom", lambda *a, _c=change, **k: {**real(*a, **k), **_c})
        assert poc._bom_fields(pcb, root, export, False)["state"] == state


# --------------------------------------------------------------------------- the revision


def _marking(pcb: Path, names: list[str] | None = None) -> dict:
    return poc._revision(pcb, write_layer.load(pcb), pcb.with_suffix(".none"), names or [], False)


def test_no_revision_in_the_title_block_is_incomplete(tmp_path):
    pcb = _project(tmp_path)
    bare = _marking(pcb)
    assert bare["state"] == "incomplete" and "propose_board_title_block" in bare["reasons"][0]  # issue 722: no block, the tool is named
    _title(pcb, "")
    stated_none = _marking(pcb)
    assert stated_none["state"] == "incomplete" and "propose_board_title_block" not in stated_none["reasons"][0]
    _title(pcb, "${NOT_SET}")
    assert _marking(pcb)["state"] == "incomplete"


def test_a_revision_missing_on_the_silkscreen_is_a_warning(tmp_path):
    pcb = _project(tmp_path)
    _title(pcb, "1.4")
    item = _marking(pcb)
    assert item["state"] == "warnings" and "appears nowhere" in item["reasons"][0]
    _silk(pcb, "MPPT v1.4", hide=True)
    assert _marking(pcb)["on_silkscreen"] == "absent"
    _silk(pcb, "MPPT v1.3")
    item = _marking(pcb)
    assert item["on_silkscreen"] == "absent" and item["other_versions_on_silkscreen"] == ["1.3"]
    _silk(pcb, "MPPT v1.4")
    item = _marking(pcb)
    assert item["on_silkscreen"] == "named" and item["state"] == "warnings" and "read as another version: 1.3" in item["reasons"][0]


def test_supply_and_pin_labels_are_no_other_version(tmp_path):
    pcb = _project(tmp_path)
    _title(pcb, "1.4")
    for text in ("rev 1.4", "V3.3", "V1", "VIN V5.0"):
        _silk(pcb, text)
    item = _marking(pcb)
    assert item["state"] == "no_findings" and item["v_numbers_on_silkscreen_not_judged"] == ["1", "3.3", "5.0"]
    _silk(pcb, "rev 1")
    assert _marking(pcb)["other_versions_on_silkscreen"] == ["1"]


def test_a_silkscreen_text_variable_is_resolved_or_leaves_the_item_incomplete(tmp_path):
    pcb = _project(tmp_path)
    _title(pcb, "B")
    _silk(pcb, "${BOARD_REV}")
    assert _marking(pcb)["state"] == "incomplete"
    _set_project(pcb, lambda d: d.update(text_variables={"BOARD_REV": "Rev B"}))
    assert _marking(pcb)["state"] == "no_findings"
    _set_project(pcb, lambda d: d.update(text_variables={"BOARD_REV": "${REVISION}"}))
    assert _marking(pcb)["state"] == "no_findings"


@pytest.mark.parametrize(("text", "revision", "verdict"), [
    ("MPPT v1.4", "1.4", "named"), ("MPPTv1.4", "1.4", "named"), ("Rev. 1.4", "1.4", "named"), ("REV:1_4", "1.4", "named"),
    ("rev 2026-12-01", "2026.12.01", "named"), ("REV A", "a", "named"), ("Rev B2", "b2", "named"), ("ver 3", "3", "named"),
    ("1.4", "1.4", "bare"), ("OUT 3.3", "3.3", "bare"), ("V1", "1", "bare"), ("1", "1", "bare"), ("A", "a", "bare"),
    ("v1.40", "1.4", "absent"), ("v11.4", "1.4", "absent"), ("v1.4.2", "1.4", "absent"), ("1.4V", "1.4", "absent"),
    ("V3.3", "3.3", "bare"), ("+V3.3", "3.3", "bare"), ("VIN V5.0", "5.0", "bare"), ("REV 3.3", "3.3", "named"),
    ("BATTERY", "a", "absent"), ("REV AB", "a", "absent"), ("+3V3", "3", "absent"), ("VA", "a", "bare"),
])
def test_what_counts_as_the_revision_on_the_silkscreen(text, revision, verdict):
    assert poc._silk_verdict([text], revision) == verdict


def test_a_part_reference_or_value_is_no_revision(tmp_path):
    pcb = _project(tmp_path)
    _title(pcb, "R1")  # the reference R1 is on the silkscreen
    assert _marking(pcb)["on_silkscreen"] == "absent"


@pytest.mark.parametrize(("name", "versions", "undecided"), [
    ("mppt_v1.3.kicad_pcb", ["1.3"], []), ("mppt_v1_3-F_Cu.gtl", ["1.3"], []), ("mppt-rev-B.zip", ["b"], []), ("mppt-1.3-gerbers.zip", ["1.3"], []),
    ("mppt_v1.4_20261222.zip", [], []), ("mppt_v1.4_2.zip", [], ["2"]), ("MPPTv1.3.zip", ["1.3"], []), ("mpptV2.kicad_pcb", ["2"], []),
    ("boardv2.kicad_pcb", ["2"], []), ("MpptRev2.zip", ["2"], []), ("MPPTrevB.kicad_pcb", ["b"], []), ("mppt_revB2.kicad_pcb", ["b2"], []),
    ("mppt_1_3.kicad_pcb", ["1.3"], []), ("mppt_1.3.kicad_pcb", ["1.3"], []), ("board.rev2", ["2"], []),
    # a date or a counter behind the version hides nothing
    ("mppt-1.3_20261223.zip", ["1.3"], []), ("mppt_1.3-2026-12-01.zip", ["1.3"], []), ("mppt_1.3_2.zip", ["1.3"], ["2"]),
    ("mppt_1_3_20261223.zip", ["1.3"], []), ("mppt_v1.3-2026-12-01_1015.zip", ["1.3"], []),
    # what the rules do not read is left over and said
    ("MPPTVer2.zip", [], ["2"]), ("mpptVersion1.3.zip", [], ["Version", "1.3"]), ("mppt-r3.zip", [], ["3"]), ("mppt1.3.zip", [], ["1.3"]),
    ("mppt1_3.kicad_pcb", [], ["1_3"]), ("mppt_v1.3rc1.zip", [], ["1.3rc1"]), ("mppt3.zip", [], ["3"]), ("mppt_revAB.zip", [], ["rev"]),
    ("3v3_supply.kicad_pcb", [], ["3v3"]), ("attiny1616.kicad_pcb", [], ["1616"]), ("mppt_v1.4.1.zip", ["1.4.1"], []), ("mppt_v1.40.zip", ["1.40"], []),
    ("mppt_v2026.12.zip", [], ["2026.12"]), ("mppt_v2026-12-01.zip", [], ["2026-12-01"]), ("mppt_v20261201.zip", [], ["20261201"]),
    ("mppt_rev2026-12-01.zip", [], ["rev", "2026-12-01"]), ("mppt_ver_2026-12-01.zip", [], ["ver", "2026-12-01"]),
    ("mppt_v_2026-12-01.zip", [], ["2026-12-01"]), ("mppt_v__2026-12-01.zip", [], ["2026-12-01"]),
    ("mppt_ver2026-12-01.zip", [], ["ver", "2026-12-01"]),
    ("mppt_version2026-12-01.zip", [], ["version", "2026-12-01"]),
    ("mppt-version-2026-12.zip", [], ["version", "2026-12"]), ("mpptVersionB.zip", [], ["Version"]), ("MpptVersionB.kicad_pcb", [], ["Version"]),
    ("MPPTVerB.zip", [], ["Ver"]), ("MPPTVERSIONC.zip", [], ["VERSION"]), ("mppt_versionB.zip", ["b"], []),
    # proven to be no version
    ("led-User_1.gbr", [], []), ("led-Eco2_User.gbr", [], []), ("gerber_20261223.zip", [], []), ("MotorDriverB.zip", [], []), ("conversion.csv", [], []),
    ("mppt1.4.zip", [], []), ("bom_jlcpcb.csv", [], []), ("gerbers_2026.12.zip", [], []), ("gerbers_2026-12-01.zip", [], []), ("review.csv", [], []),
    ("driver_b.zip", [], []), ("led-In1_Cu.g1", [], []), ("gerbers.7z", [], []),
])
def test_the_versions_a_file_name_carries(name, versions, undecided):
    assert poc.file_versions(name, "1.4") == (versions, undecided)


def test_a_date_is_read_when_the_revision_is_one():
    assert poc.file_versions("mppt_2026-12-01.zip", "2026.12.01") == ([], [])
    assert poc.file_versions("mppt_2026-11-01.zip", "2026.12.01") == ([], ["2026-11-01"])


def test_a_file_name_with_another_version_is_a_warning(tmp_path, stubbed):
    pcb = _project(tmp_path, "led_v1.3")
    _title(pcb, "v1.4")
    _title(pcb.with_suffix(".kicad_sch"), "1.4")
    _silk(pcb, "v1.4")
    item = _run(pcb, tmp_path / "order")["items"]["revision_marking"]
    assert item["state"] == "warnings" and len(item["reasons"]) == 1, item
    names = item["file_names_with_another_version"]["1.3"]
    assert "led_v1.3.kicad_pcb" in names
    assert "led_v1.3-F_Cu.gtl" in poc.run_pre_order_check(
        pcb, tmp_path / "order2", parity="required", detail=True)["items"]["revision_marking"]["file_names_with_another_version"]["1.3"]


def test_every_file_beside_the_board_is_looked_at(tmp_path, stubbed):
    pcb = _project(tmp_path)
    for path in (pcb, pcb.with_suffix(".kicad_sch")):
        _title(path, "1.4")
    _silk(pcb, "v1.4")
    assert _run(pcb, tmp_path / "o1")["states"]["revision_marking"] == "no_findings"
    (pcb.parent / "led_v1.3.step").write_text("x", encoding="utf-8")
    item = _run(pcb, tmp_path / "o2")["items"]["revision_marking"]
    assert item["state"] == "warnings" and item["file_names_with_another_version"] == {"1.3": ["led_v1.3.step"]}
    (pcb.parent / "led_v1.3.step").rename(pcb.parent / "led-r3.step")
    item = _run(pcb, tmp_path / "o3")["items"]["revision_marking"]
    assert item["state"] == "warnings" and item["file_names_undecided"] == {"3": ["led-r3.step"]} and "led-r3.step" in item["reasons"][0]


def test_a_sheet_outside_the_tree_counts_by_its_name_only(tmp_path, stubbed):
    """The title block and the parts of a stray sheet do not enter the revision and BOM items; its name is judged like any other file's."""
    pcb = _project(tmp_path)
    for path in (pcb, pcb.with_suffix(".kicad_sch")):
        _title(path, "1.4")
    _silk(pcb, "v1.4")
    clean = _run(pcb, tmp_path / "o1")["items"]
    stray = pcb.parent / "orphan.kicad_sch"
    shutil.copyfile(pcb.with_suffix(".kicad_sch"), stray)
    _title(stray, "1.3")
    found = _run(pcb, tmp_path / "o2")["items"]
    assert found["revision_marking"] == clean["revision_marking"] and clean["revision_marking"]["state"] == "no_findings"
    assert found["bom_fields"] == clean["bom_fields"]
    stray.rename(pcb.parent / "orphan_v1.3.kicad_sch")
    named = _run(pcb, tmp_path / "o3")["items"]["revision_marking"]
    assert named["state"] == "warnings" and named["file_names_with_another_version"] == {"1.3": ["orphan_v1.3.kicad_sch"]}


def test_a_schematic_with_another_revision_is_a_warning(tmp_path):
    pcb = _project(tmp_path)
    _title(pcb, "1.4")
    _silk(pcb, "v1.4")
    _title(pcb.with_suffix(".kicad_sch"), "1.3")
    item = poc._revision(pcb, write_layer.load(pcb), pcb.with_suffix(".kicad_sch"), [], False)
    assert item["state"] == "warnings" and "says 1.3" in item["reasons"][0]


def test_the_name_of_an_existing_order_file_zip_counts_for_the_revision(tmp_path, stubbed):
    pcb = _project(tmp_path)
    _title(pcb, "1.4")
    _silk(pcb, "v1.4")
    old = tmp_path / "old"
    old.mkdir()
    with zipfile.ZipFile(old / "led_v1.3.zip", "w") as archive:
        archive.writestr("led-F_Cu.gtl", "%FSLAX46Y46*%\nM02*\n")
    item = _run(pcb, tmp_path / "out", order_files_dir=old)["items"]["revision_marking"]
    assert (item["state"], item["file_names_with_another_version"]) == ("warnings", {"1.3": ["led_v1.3.zip"]})


# --------------------------------------------------------------------------- order files against existing ones

GERBER = ("%TF.GenerationSoftware,KiCad,Pcbnew,{version}*%\n%TF.CreationDate,{date}*%\n%TF.ProjectId,{name},{guid},{rev}*%\n"
          "%FSLAX46Y46*%\nG04 Created by KiCad (PCBNEW {version}) date {date}*\n%LPD*%\nX{x}Y0D03*\nM02*\n")
DRILL = ("M48\n; DRILL file {{KiCad {version}}} date {date}\n; #@! TF.CreationDate,{date}\n; #@! TF.GenerationSoftware,Kicad,Pcbnew,{version}\n"
         "T1C{x}\n%\nM30\n")
BASE = {"version": "10.0.9", "date": "2026-12-23T10:00:00", "name": "led", "guid": "6c6564", "rev": "1.4", "x": "1000"}


def _job(**fields) -> str:
    f = {**BASE, **fields}
    return json.dumps({"Header": {"GenerationSoftware": {"Version": f["version"]}, "CreationDate": f["date"]},
                       "GeneralSpecs": {"ProjectId": {"Name": f["name"], "GUID": f["guid"], "Revision": f["rev"]}, "Size": f["x"]}})


def _set(folder: Path, *, zipped: bool = True, bom: str = "a,b\n1,2\n", drop: str = "", **fields) -> dict:
    f = {**BASE, **fields}
    members = {"led-F_Cu.gtl": GERBER.format(**f), "led-PTH.drl": DRILL.format(**f), "led-job.gbrjob": _job(**fields)}
    folder.mkdir(parents=True)
    if zipped:
        with zipfile.ZipFile(folder / "gerbers.zip", "w") as archive:
            for name, text in members.items():
                if name != drop:
                    archive.writestr(name, text)
    else:
        for name, text in members.items():
            (folder / name).write_text(text, encoding="utf-8")
    (folder / "bom_jlcpcb.csv").write_text(bom, encoding="utf-8", newline="")
    return poc.collect(folder)


def _match(tmp_path: Path, **existing) -> dict:
    return poc.compare_order_files(_set(tmp_path / "old", **existing), _set(tmp_path / "new"))


def test_dates_and_project_ids_are_ignored_zipped_or_loose(tmp_path):
    item = _match(tmp_path, zipped=False, date="2025-01-01T00:00:00", name="old_name", guid="ffff", bom="a,b\r\n1,2\r\n")
    assert (item["state"], item["same_count"]) == ("no_findings", 4), item


def test_another_kicad_version_alone_is_a_warning(tmp_path):
    item = _match(tmp_path, version="10.0.5")
    assert item["state"] == "warnings" and item["other_kicad_version_count"] == 3


@pytest.mark.parametrize(("change", "count"), [({"x": "1001"}, 3), ({"rev": "1.3"}, 2), ({"bom": "a,b\n1,3\n"}, 1)])
def test_a_real_difference_is_a_finding(tmp_path, change, count):
    item = _match(tmp_path, **change)
    assert item["state"] == "findings" and item["different_count"] == count
    assert item["different"][0]["first_differences"]


def test_a_missing_or_an_extra_file_is_a_finding(tmp_path):
    item = _match(tmp_path, drop="led-PTH.drl")
    assert item["state"] == "findings" and item["only_fresh"] == ["led-PTH.drl"]
    old = _set(tmp_path / "x")
    (tmp_path / "x" / "led-In1_Cu.g1").write_text(GERBER.format(**BASE), encoding="utf-8")
    (tmp_path / "x" / "readme.txt").write_text("notes", encoding="utf-8")
    (tmp_path / "x" / "costs.csv").write_text("a,1\n", encoding="utf-8")
    old = poc.collect(tmp_path / "x")
    item = poc.compare_order_files(old, _set(tmp_path / "y"))
    assert item["state"] == "findings" and item["only_existing"] == ["led-In1_Cu.g1"]
    assert any("may be order files" in r and "costs.csv" in r for r in item["reasons"])
    assert sorted(item["not_compared"]) == ["costs.csv", "readme.txt"]


def test_what_cannot_be_read_or_is_not_there_is_incomplete(tmp_path):
    fresh = _set(tmp_path / "new")
    (tmp_path / "empty").mkdir()
    assert poc.compare_order_files(poc.collect(tmp_path / "empty"), fresh)["state"] == "incomplete"
    _set(tmp_path / "old")
    (tmp_path / "old" / "broken.zip").write_bytes(b"not a zip")
    item = poc.compare_order_files(poc.collect(tmp_path / "old"), fresh)
    assert item["state"] == "incomplete" and "broken.zip" in item["reasons"][0]
    assert poc.compare_order_files(poc.collect(tmp_path / "gone"), fresh)["state"] == "incomplete"
    assert poc.compare_order_files(_set(tmp_path / "z"), poc.collect(tmp_path / "empty"))["state"] == "incomplete"


UNREAD = ["led-all.pos", "bom.xlsx", "led_bom.tsv", "gerbers_old.7z", "gerbers_old.tar.gz", "ibom.html", "led.unknown", "ledBOM.html", "partsBOM.json",
          "BOMlist.html", "CPLtop.rpt", "drc.rpt", "partsBOM.pdf"]


@pytest.mark.parametrize("name", UNREAD)
def test_a_file_that_may_be_an_order_file_and_is_not_compared_is_incomplete(tmp_path, stubbed, name):
    _set(tmp_path / "old")
    (tmp_path / "old" / name).write_bytes(b"anything")
    item = poc.compare_order_files(poc.collect(tmp_path / "old"), _set(tmp_path / "new"))
    assert item["state"] == "incomplete" and name in item["reasons"][0]
    pcb = _project(tmp_path)
    (tmp_path / "project" / name).write_bytes(b"anything")
    item = _run(pcb, tmp_path / "order", not_applicable={"order_files_match": "first order"})["items"]["order_files_match"]
    assert item["state"] == "incomplete" and item["found"] == [name]


def test_files_known_to_be_no_order_files_change_nothing(tmp_path):
    _set(tmp_path / "old")
    for name in ("README.md", "readme.txt", "led.step", "placement.png", "schematic.pdf", ".gitignore"):
        (tmp_path / "old" / name).write_bytes(b"x")
    assert poc.compare_order_files(poc.collect(tmp_path / "old"), _set(tmp_path / "new"))["state"] == "no_findings"
    assert poc._undecided(["old.zip:x/pos.kicad_pcb"]) == []


def test_only_gits_store_and_kicads_own_backups_are_passed_over(tmp_path, stubbed):
    for name in ("old-backups", ".history", ".fab"):
        _set(tmp_path / name / "old")
        _set(tmp_path / name / "old" / name, x="999")
        item = poc.compare_order_files(poc.collect(tmp_path / name / "old"), _set(tmp_path / name / "new"))
        assert item["state"] == "findings" and name in item["reasons"][0]
    pcb = _project(tmp_path)
    declared = {"order_files_match": "first order"}
    _set(pcb.parent / f"{pcb.stem}-backups")
    (pcb.parent / ".git").mkdir()
    (pcb.parent / ".git" / "HEAD").write_text("ref", encoding="utf-8")
    assert _run(pcb, tmp_path / "o1", not_applicable=declared)["states"]["order_files_match"] == "not_applicable"
    (pcb.parent / ".git" / "HEAD").unlink()  # then it is no store of git, only a folder of that name
    (pcb.parent / ".git").rmdir()
    for n, name in enumerate(("order-backups", ".history", ".git")):
        folder = pcb.parent / name
        _set(folder)
        item = _run(pcb, tmp_path / f"p{n}", not_applicable=declared)["items"]["order_files_match"]
        assert item["state"] == "incomplete" and f"{name}/gerbers.zip" in item["found"]
        shutil.rmtree(folder)


def test_a_linked_folder_is_not_passed_over(tmp_path, stubbed):
    _set(tmp_path / "elsewhere")
    _set(tmp_path / "old")
    (tmp_path / "old" / "more").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    assert poc.compare_order_files(poc.collect(tmp_path / "old"), _set(tmp_path / "new"))["state"] == "incomplete"
    pcb = _project(tmp_path)
    (pcb.parent / "fab").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    item = _run(pcb, tmp_path / "order", not_applicable={"order_files_match": "first order"})["items"]["order_files_match"]
    assert item["state"] == "incomplete" and "linked folder fab" in " ".join(item["reasons"])


def test_bytes_that_are_no_text_are_not_taken_for_equal():
    assert poc.comparable(b"\xff", "table", version=True) != poc.comparable(b"\xfe", "table", version=True)


def test_existing_order_files_must_be_named_or_declared_absent(tmp_path, stubbed):
    pcb = _project(tmp_path)
    item = _run(pcb, tmp_path / "o1")["items"]["order_files_match"]
    assert item["state"] == "incomplete" and "no order_files_dir" in item["reasons"][0]
    declared = {"order_files_match": "first order"}
    assert _run(pcb, tmp_path / "o2", not_applicable=declared)["states"]["order_files_match"] == "not_applicable"
    _set(pcb.parent / "fab")
    item = _run(pcb, tmp_path / "o3", not_applicable=declared)["items"]["order_files_match"]
    assert item["state"] == "incomplete" and item["found"] == ["fab/bom_jlcpcb.csv", "fab/gerbers.zip"]
    (pcb.parent / "fab" / "bom_jlcpcb.csv").unlink()
    (pcb.parent / "fab" / "gerbers.zip").write_bytes(b"broken")
    assert _run(pcb, tmp_path / "o4", not_applicable=declared)["states"]["order_files_match"] == "incomplete"
    assert _run(pcb, tmp_path / "o5", order_files_dir=str(tmp_path / "nowhere"))["states"]["order_files_match"] == "incomplete"


@pytest.mark.parametrize("status", ["partial", "refused", "incomplete", None])
def test_an_export_that_is_not_ok_leaves_both_order_file_items_incomplete(tmp_path, monkeypatch, stubbed, status):
    good = mf.export_manufacturing_package
    pcb = _project(tmp_path)
    good(pcb, tmp_path / "old")
    monkeypatch.setattr(mf, "export_manufacturing_package", lambda *a, **k: {**good(*a, **k), "status": status, "reason": "stale fill"})
    result = _run(pcb, tmp_path / "order", order_files_dir=str(tmp_path / "old"))
    assert (result["states"]["order_files"], result["states"]["order_files_match"]) == ("incomplete", "incomplete")
    assert "stale fill" in result["items"]["order_files"]["reasons"][0]
    assert result["status"] in ("incomplete", "findings")


def test_a_partial_export_alone_keeps_the_answer_from_passing(tmp_path, monkeypatch, stubbed):
    """Issue 627: no Gerbers were written, and every other item is clear."""
    pcb = _project(tmp_path)
    answer = {"status": "partial", "gerbers": None, "not_in_bom": [], "errors": ["Gerber generation failed: 'charmap' codec can't decode byte 0x9d"]}
    monkeypatch.setattr(mf, "export_manufacturing_package", lambda *_a, **_k: dict(answer))
    clear = {"state": "no_findings", "reasons": []}
    for check in ("_schematic_check", "_vias_in_pads", "_bom_fields", "_silkscreen", "_decoupling", "_copper_to_edge", "_revision", "_order_files_match"):
        monkeypatch.setattr(poc, check, lambda *_a, **_k: {**clear, "reasons": []})
    monkeypatch.setattr(poc.polarity_check, "item", lambda *_a, **_k: {"parts": []})
    result = _run(pcb, tmp_path / "order")
    assert result["status"] == "incomplete"
    assert {name for name, state in result["states"].items() if state != "no_findings"} == {"order_files"}
    assert "Gerber generation failed" in result["items"]["order_files"]["reasons"][0]


def test_an_export_without_a_drill_or_bom_file_is_incomplete(tmp_path, stubbed):
    export = mf.export_manufacturing_package(tmp_path / "led.kicad_pcb", tmp_path / "out")
    assert poc._order_files(export, poc.collect(tmp_path / "out"))["state"] == "no_findings"
    assert poc._order_files({**export, "bom": None}, poc.collect(tmp_path / "out"))["state"] == "incomplete"
    fresh = poc.collect(tmp_path / "out")
    del fresh["files"]["led-PTH.drl"]
    item = poc._order_files(export, fresh)
    assert item["state"] == "incomplete" and "drill" in item["reasons"][0]
    assert poc._order_files(export, {**poc.collect(tmp_path / "out"), "problems": ["x could not be read"]})["state"] == "incomplete"
    assert poc._order_files({**export, "cpl_not_in_bom": ["H1"]}, poc.collect(tmp_path / "out"))["state"] == "warnings"


# --------------------------------------------------------------------------- the gate field


def _wrapped(state, answer, during=lambda: None):
    def tool(pcb_path: str) -> dict:
        during()
        return answer(pcb_path)

    return gate_state.attach_gate_field(tool, {"readOnlyHint": False}, state)


def test_the_gate_field_records_the_run_a_tool_hands_over(tmp_path):
    pcb = _project(tmp_path)
    state = gate_state.GateState()
    shot = state.begin_grading(pcb)

    def answer(path):
        return {gate_state.GRADED_KEY: {"pcb_path": path, "verdict": "PASS", "sha": shot.sha, "project_sha": shot.project_sha}}

    result = _wrapped(state, answer)(str(pcb))
    assert gate_state.GRADED_KEY not in result
    assert (result["gate"]["verdict"], result["gate"]["stale"]) == ("PASS", False)
    # a call that changed something while the tool ran leaves the verdict stale
    result = _wrapped(state, answer, during=lambda: state.note_mutation(pcb))(str(pcb))
    assert (result["gate"]["verdict"], result["gate"]["stale"]) == ("PASS", True)
    # and so does the next writing tool
    _wrapped(state, answer)(str(pcb))
    assert _wrapped(state, lambda _p: {})(str(pcb))["gate"]["stale"] is True


@pytest.mark.parametrize("wrong", [{"pcb_path": "other.kicad_pcb"}, {"verdict": "pass"}, {"verdict": None}, {"sha": None}, {"project_sha": None}])
def test_the_hook_drops_what_is_no_gate_run_of_the_named_board(tmp_path, wrong):
    pcb = _project(tmp_path)
    state = gate_state.GateState()
    shot = state.begin_grading(pcb)
    handed = {"pcb_path": str(pcb), "verdict": "PASS", "sha": shot.sha, "project_sha": shot.project_sha, **wrong}
    if wrong == {"sha": None}:
        del handed["sha"]  # a missing key is dropped like an empty one
    result = _wrapped(state, lambda _p: {gate_state.GRADED_KEY: handed})(str(pcb))
    assert result["gate"]["verdict"] == "NOT_RUN" and gate_state.GRADED_KEY not in result
    assert not state._verdicts


@pytest.mark.parametrize("verdict", ["PASS", "FAIL", "INCOMPLETE"])
def test_the_verdict_recorded_is_the_runs_own(tmp_path, stubbed, verdict):
    stubbed["gate"]["verdict"] = verdict
    pcb = _project(tmp_path)
    state = gate_state.GateState()
    result = _wrapped(state, lambda p: _run(Path(p), tmp_path / "order"))(str(pcb))
    assert (result["gate"]["verdict"], result["gate"]["stale"]) == (verdict, False)
    assert result["items"]["board_gate"]["verdict"] == verdict


def test_a_board_not_compared_with_a_schematic_says_so(tmp_path, stubbed):
    pcb = _project(tmp_path)
    root = pcb.with_suffix(".kicad_sch")
    assert _run(pcb, tmp_path / "o1")["states"]["board_gate"] == "no_findings"
    assert _run(pcb, tmp_path / "o2", parity="not_applicable", parity_reason="x")["states"]["board_gate"] == "incomplete"
    (tmp_path / "sheets").mkdir()
    other = tmp_path / "sheets" / root.name
    shutil.copyfile(root, other)
    item = _run(pcb, tmp_path / "o3", schematic_path=str(other))["items"]["board_gate"]
    assert item["state"] == "incomplete" and "did not compare" in item["reasons"][0]
    root.unlink()
    item = _run(pcb, tmp_path / "o4", parity="not_applicable", parity_reason="imported board")["items"]["board_gate"]
    assert item["state"] == "warnings" and "imported board" in item["reasons"][0]


@pytest.mark.asyncio
async def test_every_parameter_of_the_tool_reaches_the_check_that_takes_it(tmp_path, monkeypatch, stubbed):
    seen: dict[str, dict] = {}

    def spy(owner, name):
        real = getattr(owner, name)

        def call(*args, **kwargs):
            seen[name] = {"args": args, **kwargs}
            return real(*args, **kwargs)

        monkeypatch.setattr(owner, name, call)

    for owner, name in ((gate, "verify_board"), (mf, "export_manufacturing_package"), (decoupling_check, "check_decoupling_placement"),
                        (poc, "_fab_choice"), (poc, "compare_order_files")):
        spy(owner, name)
    pcb = _project(tmp_path)
    _set(tmp_path / "old")
    async with Client(build_server(), mode="auto") as client:
        await client.call_tool("load_toolset", {"name": "manufacturing"})
        await client.call_tool("run_pre_order_check", {
            "pcb_path": str(pcb), "output_dir": str(tmp_path / "order"), "parity": "required", "parity_reason": "why", "baseline_path": "b.json",
            "manufacturer": "eurocircuits", "layer_count": 2, "copper_weight_oz": 2.0, "config_id": "cfg", "schematic_path": str(pcb.with_suffix(".kicad_sch")),
            "order_files_dir": str(tmp_path / "old"), "lcsc_overrides": {"R1": "C1"}, "rotation_corrections": {"C1": 90.0},
            "position_offsets": {"C1": [0.0, 1.0]}, "subtract_soldermask": True, "order_file_names": {"bom": "parts.csv"}, "power_nets": ["VCC"],
            "time_limit_s": 1200, "detail": True})
    graded = seen["verify_board"]
    assert (graded["parity"], graded["parity_reason"], graded["baseline_path"], graded["time_limit_s"]) == ("required", "why", "b.json", 1200)
    export = seen["export_manufacturing_package"]
    assert export["args"] == (pcb, tmp_path / "order") and export["schematic_path"] == pcb.with_suffix(".kicad_sch")
    assert (export["manufacturer"], export["lcsc_overrides"], export["rotation_corrections"]) == ("eurocircuits", {"R1": "C1"}, {"C1": 90.0})
    assert (export["position_offsets"], export["subtract_soldermask"]) == ({"C1": [0.0, 1.0]}, True)
    assert seen["compare_order_files"]["args"][3] == {"bom_jlcpcb.csv": "parts.csv"}
    assert seen["check_decoupling_placement"]["power_nets"] == ["VCC"]
    assert seen["_fab_choice"]["args"][1:] == (2, 2.0, "cfg")
    assert "gerbers.zip:led-F_Cu.gtl" in [w for copies in seen["compare_order_files"]["args"][0]["files"].values() for w, _, _ in copies]
    assert seen["compare_order_files"]["args"][2] is True  # detail


def test_only_the_pre_order_check_hands_a_gate_run_over():
    """Static scan for the name and its value; it does not defend against a key built from strings or getattr."""
    src = Path(gate_state.__file__).parent
    users = {p.relative_to(src).as_posix() for p in src.rglob("*.py")
             if "GRADED_KEY" in (text := p.read_text(encoding="utf-8")) or f'"{gate_state.GRADED_KEY}"' in text}
    assert users == {"gate_state.py", "pre_order_check.py"}


def test_the_run_handed_over_is_verify_board_with_exactly_the_callers_parameters(tmp_path, monkeypatch, stubbed):
    calls = []

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return {**stubbed["gate"], "verdict": "FAIL"}

    monkeypatch.setattr(gate, "verify_board", spy)
    pcb = _project(tmp_path)
    asked = {"parity": "not_applicable", "parity_reason": "why", "baseline_path": "b.json", "time_limit_s": 1200}
    result = _run(pcb, tmp_path / "order", **asked)
    assert calls == [((pcb,), {**asked, "progress": None})]  # no test seam (drc, refill), no baseline of its own
    assert result[gate_state.GRADED_KEY]["verdict"] == "FAIL"


@pytest.mark.asyncio
async def test_the_tool_text_names_everything_that_is_not_checked():
    async with Client(build_server(), mode="auto") as client:
        await client.call_tool("load_toolset", {"name": "manufacturing"})
        text = next(t.description for t in (await client.list_tools()).tools if t.name == "run_pre_order_check")
    assert "not a full fab check" in text
    assert not [part for part in poc.NOT_CHECKED if part not in text]


def test_no_word_of_the_answer_says_routed_or_done(tmp_path, stubbed):
    from tests.test_gate_field import _STATUS_CLAIM, _strings

    result = _run(_project(tmp_path), tmp_path / "order")
    said = [s for s in _strings(result) if _STATUS_CLAIM.search(s) or "ready" in s.lower()]
    assert not said, said


def test_an_unrecognised_voltage_net_is_never_waved_through_as_not_applicable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue 760: a declaration must not cover a rail the decoupling check does not recognise."""
    answer = {"status": "nothing_checked", "threshold_mm": 1.5, "skipped": [], "capacitors": {},
              "summary": {"coverage_complete": False, "coverage_gaps": ["unrecognised_voltage_nets"]},
              "classification": {"excluded_by_reference_rule_on_supply_nets": [], "unclassified_shared_nets": [],
                                 "capacitors": [], "unrecognised_voltage_nets": ["+5V_ESP"]}}
    monkeypatch.setattr(decoupling_check, "check_decoupling_placement", lambda *a, **k: answer)
    item = poc._decoupling(Path("b.kicad_pcb"), None, "no capacitors needed")
    assert item["state"] == "incomplete" and item["unrecognised_voltage_nets"] == ["+5V_ESP"]
    assert "+5V_ESP" in item["reasons"][0] and "power_nets" in item["reasons"][0]


@pytest.mark.parametrize("status", ["ok", "partial"])
def test_the_order_files_item_names_override_numbers_and_parts_in_one_file_only(status):
    """Issue 799."""
    export = {"status": status, "lcsc_from_overrides": [{"reference": "R1", "override": "C2", "schematic": ""}],
              "cpl_not_in_bom": ["D1", ""], "bom_not_in_cpl": ["J1"]}
    reasons = poc._order_files(export, {"files": {}, "problems": []})["reasons"]
    for ending in ("(lcsc_from_overrides): R1", "(cpl_not_in_bom): D1, (none)", "(bom_not_in_cpl): J1"):
        assert any(r.endswith(ending) for r in reasons), (ending, reasons)


def test_the_bom_item_is_incomplete_when_the_parts_index_cannot_be_read(tmp_path, monkeypatch):
    """Issue 799."""
    pcb = _project(tmp_path)
    root = pcb.with_suffix(".kicad_sch")
    real = poc.bom_lcsc.check_bom
    monkeypatch.setattr(poc.bom_lcsc, "check_bom",
                        lambda *a, **k: {**real(*a, **k), "status": "incomplete", "ok": False, "reason": "1 part(s) not checked: no index"})
    item = poc._bom_fields(pcb, root, {"bom": "x.csv", "parts_without_part_number": []}, False)
    assert item["state"] == "incomplete" and "1 part(s) not checked: no index" in item["reasons"] and "line_count" in item


# --------------------------------------------------------------------------- the word on the order (issue 842)


def _it(state: str, *reasons: str) -> dict:
    return {"state": state, "reasons": list(reasons)}


_GIVEN = poc.Said("no folder", kind="not_given")
_NOTHING = "nothing found against it (no yes: see not_checked)"
_SEE = "(no yes: see not_checked)"
_UNPINNED = poc.Said("rules not pinned", kind="unpinned")
_HEADER = poc.Said("verify_board verdict INCOMPLETE", kind="header")
_NOPASS = "no verify_board PASS (INCOMPLETE)"


@pytest.mark.parametrize(("verdict", "items", "said", "less", "unknown"), [
    ("PASS", {"a": _it("no_findings"), "b": _it("not_applicable", "x")}, _NOTHING, 0, 0),
    ("INCOMPLETE", {"board_gate": _it("incomplete", _HEADER, "the copper was not read")},
     f"not yet: {_NOPASS}: the copper was not read", 0, 0),
    ("INCOMPLETE", {"board_gate": _it("incomplete", _HEADER, _UNPINNED)},
     f"no blocker found in what was checked; {_NOPASS}, so the board is not routed or done; not known: 1 (not_known) {_SEE}", 0, 1),
    ("INCOMPLETE", {"board_gate": _it("incomplete", _HEADER, _UNPINNED, "stored fill not compared")},
     f"not yet: {_NOPASS}: stored fill not compared; not known: 1 (not_known)", 0, 1),
    ("INCOMPLETE", {"board_gate": _it("incomplete", _HEADER)}, f"not yet: {_NOPASS}", 0, 0),
    (None, {"board_gate": _it("incomplete", "x")}, "not yet: no verify_board PASS (none): x", 0, 0),
    ("PASS", {"board_gate": _it("incomplete", "x")}, "not yet: Main board check: x", 0, 0),
    ("PASS", {"a": _it("findings", "x"), "b": _it("incomplete", "y"), "c": _it("new_word", "z")}, "not yet: a: x | b: y | c: z", 0, 0),
    ("PASS", {"a": _it("incomplete")}, "not yet: a: it gave no reason", 0, 0),
    ("PASS", {"a": _it("findings")}, "not yet: a: it gave no reason", 0, 0),
    ("PASS", {"silkscreen_minimums": _it("findings", "2 small texts")},
     f"no blocker found; small or to judge: 1 (small_or_to_judge) {_SEE}", 1, 0),
    ("PASS", {"silkscreen_minimums": _it("incomplete", "not read"), "decoupling_distance": _it("incomplete", "raised")},
     f"no blocker found in what was checked; not known: 2 (not_known) {_SEE}", 0, 2),
    ("PASS", {"a": _it("incomplete", _GIVEN), "w": _it("warnings", poc.Said("z", kind="minor"))},
     f"no blocker found in what was checked; not known: 1 (not_known); small or to judge: 1 (small_or_to_judge) {_SEE}", 1, 1),
    ("PASS", {"a": _it("findings", _GIVEN)}, "not yet: a: no folder", 0, 0),
    ("PASS", {"bom_fields": _it("warnings", poc.Said("no number", kind="assembly"), poc.Said("other", kind="minor"))},
     f"nothing found against ordering the bare board; for assembly, change needed: Parts list: no number; small or to judge: 1 (small_or_to_judge) {_SEE}", 1, 0),
    ("PASS", {"order_files": _it("warnings", poc.Said("unmatched", kind="change", where="X9"))}, "not yet: Order files: unmatched (X9)", 0, 0),
])
def test_the_word_on_the_order(verdict, items, said, less, unknown):
    line, small, not_known = poc._order(items, verdict)
    assert (line, len(small), len(not_known)) == (said, less, unknown)


def test_a_reason_keeps_the_side_of_the_state_it_was_made_with():
    item = poc._judged([("findings", "a short"), ("warnings", poc.Said("an odd name", kind="minor")), ("incomplete", "one not read")])
    line, small, not_known = poc._order({"schematic_check": item}, "PASS")
    assert line.startswith("not yet: Schematic check (ERC and connections): a short; one not read; small") and not not_known
    assert small == ["Schematic check (ERC and connections): an odd name"]


def test_every_standing_point_is_named_and_the_line_stays_short():
    item = poc._judged([("findings", f"point {n} " + "x" * 600) for n in range(9)])
    line = poc._order({"a": item}, "PASS")[0]
    assert "and 4 more reason(s) of this item" in line and len(line) < 1800


def test_the_answer_says_the_order_first_and_has_no_note(tmp_path, stubbed):
    result = _run(_project(tmp_path), tmp_path / "order")
    assert next(iter(result)) == "order" and "note" not in result
    # nothing here stands against an order: the stubbed board has only warnings and points that are not known
    assert result["order"].startswith("no blocker found in what was checked; "), result["order"]
    assert list(result)[1:3] == ["small_or_to_judge", "not_known"]
    assert any(p.startswith("Parts list: ") for p in result["small_or_to_judge"]), result
    assert any(p.startswith("Decoupling capacitors: ") for p in result["not_known"]), result
    refused = _run(tmp_path / "none.kicad_pcb", tmp_path / "o2")
    assert (refused["status"], refused["order"]) == ("refused", "not yet: the check did not run")


def test_the_reasons_the_tool_knows_reach_the_order(tmp_path, stubbed, monkeypatch):
    good = mf.export_manufacturing_package
    monkeypatch.setattr(mf, "export_manufacturing_package",
                        lambda *a, **k: {**good(*a, **k), "parts_without_part_number": ["R1"], "lcsc_overrides_unmatched": ["X9"]})
    pcb = _project(tmp_path)
    _set_project(pcb, lambda d: d["board"]["design_settings"]["rules"].update(min_copper_edge_clearance=0.01))
    result = _run(pcb, tmp_path / "order")
    order = result["order"]
    assert "Order files: " in order and "X9" in order and "for assembly, change needed: Parts list: " in order, order
    # the loose edge rule is small where all copper was measured; the root sheet states a revision, the board none
    assert any("the board's copper to edge rule is 0.01 mm" in p for p in result["small_or_to_judge"]), result
    assert "copper to edge rule" not in order, order
    assert any(p.startswith("Order files compared with the board: ") for p in result["not_known"]), result


@pytest.mark.parametrize("view_file", ["created", "changed"])
def test_a_local_view_file_kicad_writes_during_the_run_is_no_change_of_the_project(tmp_path, monkeypatch, stubbed, view_file):
    pcb = _project(tmp_path)
    prl = pcb.with_suffix(".kicad_prl")
    prl.unlink(missing_ok=True)
    if view_file == "changed":
        write_layer.save_project({}, prl)
    good = mf.export_manufacturing_package

    def export(*a, **k):
        write_layer.save_project({"meta": {}}, prl)
        return good(*a, **k)

    monkeypatch.setattr(mf, "export_manufacturing_package", export)
    first = _run(pcb, tmp_path / "o1")
    second = _run(pcb, tmp_path / "o2")
    assert "changed during the run" not in json.dumps(first)
    assert (first["order"], first["states"]) == (second["order"], second["states"])
    state = gate_state.GateState()
    recorded = first[gate_state.GRADED_KEY]
    assert recorded["project_sha"] == state.begin_grading(pcb).project_sha  # the gate field after it is not stale


def test_a_change_during_the_run_stands_for_the_cosmetic_items_too(tmp_path, monkeypatch, stubbed):
    pcb = _project(tmp_path)

    def edits(*_a, **_k):
        _set_project(pcb, lambda d: d["board"]["design_settings"]["rules"].update(min_clearance=0.01))
        return dict(stubbed["gate"])

    monkeypatch.setattr(gate, "verify_board", edits)
    result = _run(pcb, tmp_path / "order")
    for name in ("silkscreen_minimums", "decoupling_distance", "revision_marking"):
        item = result["items"][name]
        why = next(r for r in item["reasons"] if "changed during the run" in r)
        assert poc.owner_report.side(name, why, item["state"]) == "stands", name


def test_a_view_file_that_goes_away_during_the_run_is_a_change(tmp_path, monkeypatch, stubbed):
    pcb = _project(tmp_path)
    prl = pcb.with_suffix(".kicad_prl")
    write_layer.save_project({}, prl)

    def gone(*_a, **_k):
        prl.unlink()
        return dict(stubbed["gate"])

    monkeypatch.setattr(gate, "verify_board", gone)
    assert "changed during the run" in _run(pcb, tmp_path / "order")["items"]["board_gate"]["reasons"][0]


def test_the_first_real_call_on_a_project_without_a_view_file_equals_the_second(tmp_path):
    pcb = _project(tmp_path)
    pcb.with_suffix(".kicad_prl").unlink(missing_ok=True)
    first = _run(pcb, tmp_path / "o1")
    assert pcb.with_suffix(".kicad_prl").is_file()  # the case: KiCad created it
    second = _run(pcb, tmp_path / "o2")
    assert (first["order"], first["states"]) == (second["order"], second["states"])


@pytest.mark.parametrize(("unclassified", "power_nets"), [([], None), ([{"net": "/RAIL_A"}], None), ([], ["A"])])
def test_decoupling_that_judged_nothing_stays_open(tmp_path, monkeypatch, unclassified, power_nets):
    answer = {"status": "nothing_checked", "threshold_mm": 1.5, "skipped": [], "capacitors": {}, "summary": {},
              "classification": {"excluded_by_reference_rule_on_supply_nets": [], "unclassified_shared_nets": unclassified,
                                 "unrecognised_voltage_nets": [], "capacitors": []}}
    monkeypatch.setattr(decoupling_check, "check_decoupling_placement", lambda *_a, **_k: answer)
    item = poc._decoupling(tmp_path / "b.kicad_pcb", power_nets, None)
    line, _, not_known = poc._order({"decoupling_distance": item}, "PASS")
    assert line.startswith("no blocker found in what was checked") and not_known, item


def test_the_tools_own_answer_says_the_order_first(tmp_path, stubbed):
    pcb = _project(tmp_path)
    result = poc.run_pre_order_check(pcb, tmp_path / "order", parity="required", detail=True, also_short=True)
    for detail in (False, True):
        assert next(iter(poc.tool_answer(result, detail=detail, project=pcb.parent))) == "order"


def test_the_standard_answer_says_each_point_once_and_detail_says_it_at_the_item_too(tmp_path, stubbed):
    pcb = _project(tmp_path)
    result = poc.run_pre_order_check(pcb, tmp_path / "order", parity="required", detail=True, also_short=True)
    short, full = (poc.tool_answer(result, detail=d, project=pcb.parent) for d in (False, True))
    assert "reasons" not in short["items"]["bom_fields"] and full["items"]["bom_fields"]["reasons"]
    assert any(p.startswith("Parts list: ") for p in short["small_or_to_judge"])
    listed = short["order"] + json.dumps([short["small_or_to_judge"], short["not_known"]])
    for name, item in full["items"].items():
        for reason in item["reasons"]:
            where = poc.owner_report.side(name, reason, item["state"])
            assert where is None or str(reason) not in json.dumps(short["items"]) and (
                str(reason) in listed or poc._point(reason) in listed), (name, reason)


def test_a_reason_the_line_had_to_cut_stays_at_its_item(tmp_path):
    long = poc._judged([("findings", "x" * 400)])
    assert poc._listed_once({"a": long})["a"]["reasons"] == long["reasons"]


@pytest.mark.parametrize("which", [".kicad_pro", ".kicad_dru"])
def test_a_rules_file_edited_during_the_run_is_a_change(tmp_path, monkeypatch, stubbed, which):
    pcb = _project(tmp_path)

    def edits(*_a, **_k):
        if which == ".kicad_pro":
            _set_project(pcb, lambda d: d["board"]["design_settings"]["rules"].update(min_clearance=0.01))
        else:
            write_layer.save_project({"x": 1}, pcb.with_suffix(which))
        return dict(stubbed["gate"])

    monkeypatch.setattr(gate, "verify_board", edits)
    assert "changed during the run" in _run(pcb, tmp_path / "order")["items"]["board_gate"]["reasons"][0]


def test_an_unused_given_position_is_a_change_needed(tmp_path, stubbed, monkeypatch):
    good = mf.export_manufacturing_package
    monkeypatch.setattr(mf, "export_manufacturing_package", lambda *a, **k: {**good(*a, **k), "position": {"unused_keys": ["X9"]}})
    assert "Order files: given positions without a part: X9" in _run(_project(tmp_path), tmp_path / "order")["order"]


@pytest.mark.parametrize("not_measured", [0, 3])
def test_an_edge_rule_of_zero_is_small_only_when_all_copper_was_measured(tmp_path, stubbed, monkeypatch, not_measured):
    real = poc.copper_edge.find_copper_near_edge
    monkeypatch.setattr(poc.copper_edge, "find_copper_near_edge", lambda *a, **k: {**real(*a, **k), "not_measured": not_measured})
    pcb = _project(tmp_path)
    _set_project(pcb, lambda d: d["board"]["design_settings"]["rules"].update(min_copper_edge_clearance=0.0))
    result = _run(pcb, tmp_path / "order")
    assert ("Copper to board edge" in result["order"]) == bool(not_measured), result["order"]
    assert any("Copper to board edge" in p for p in result["small_or_to_judge"]) != bool(not_measured), result


@pytest.mark.parametrize(("board_rev", "sheet_rev", "stands", "less", "unknown"), [
    ("", "", False, 0, 1),
    ("", "1.4", False, 0, 1),
    ("1.5", "1.4", True, 0, 0),
    ("1.4", "", False, 1, 0),
])
def test_only_a_different_revision_stands_against_the_order(tmp_path, stubbed, board_rev, sheet_rev, stands, less, unknown):
    pcb = _project(tmp_path)
    _title(pcb, board_rev)
    _title(pcb.with_suffix(".kicad_sch"), sheet_rev)
    item = _run(pcb, tmp_path / "order")["items"]["revision_marking"]
    line, small, not_known = poc._order({"revision_marking": item}, "PASS")
    assert line.startswith("not yet: Revision marking: ") == stands, item
    assert (len(small) >= less, len(not_known)) == (True, unknown), (small, not_known, item)


@pytest.mark.parametrize(("skipped", "unrecognised", "state"), [([], [], "warnings"), (["C1"], [], "incomplete"), ([], ["VX"], "incomplete")])
def test_a_declaration_over_unclassed_nets_is_a_warning_that_names_them(tmp_path, monkeypatch, skipped, unrecognised, state):
    answer = {"status": "nothing_checked", "threshold_mm": 1.5, "skipped": skipped, "capacitors": {}, "summary": {},
              "classification": {"excluded_by_reference_rule_on_supply_nets": [], "unclassified_shared_nets": [{"net": "/RAIL_A"}],
                                 "unrecognised_voltage_nets": unrecognised, "capacitors": []}}
    monkeypatch.setattr(decoupling_check, "check_decoupling_placement", lambda *_a, **_k: answer)
    item = poc._decoupling(tmp_path / "b.kicad_pcb", None, "tube amplifier")
    assert item["state"] == state, item
    if state == "warnings":
        assert "/RAIL_A" in item["reasons"][0] and "a declaration and not a measurement" in item["reasons"][0]
        line, _, not_known = poc._order({"decoupling_distance": item}, "PASS")
        assert "/RAIL_A" in not_known[0] and line.startswith("no blocker found in what was checked; not known: 1")


@pytest.mark.parametrize(("declared", "gaps", "state"), [
    ("pin in paste", ["nothing_checked"], "warnings"),
    (None, ["nothing_checked"], "incomplete"),
    ("pin in paste", ["nothing_checked", "unmeasured"], "incomplete"),
])
def test_a_declaration_settles_vias_in_pads_only_when_nothing_could_be_checked(tmp_path, monkeypatch, declared, gaps, state):
    from boardproof import pad_vias

    summary = {"coverage_gaps": gaps, "pads_not_judged": ["J1.1", "Q1.9"]}
    monkeypatch.setattr(pad_vias, "check_vias_in_pads", lambda *_a, **_k: {"status": "incomplete", "summary": summary, "findings": []})
    item = poc._vias_in_pads(tmp_path / "b.kicad_pcb", "jlcpcb", lambda: (2, 1.0, None), False, None, declared)
    assert item["state"] == state, item
    if state == "warnings":
        assert "J1.1, Q1.9" in item["reasons"][0] and "a declaration and not a measurement" in item["reasons"][0]


def test_the_call_takes_a_declaration_for_vias_in_pads(tmp_path, stubbed, monkeypatch):
    from boardproof import pad_vias

    answer = {"status": "incomplete", "summary": {"coverage_gaps": ["nothing_checked"]}, "findings": []}
    monkeypatch.setattr(pad_vias, "check_vias_in_pads", lambda *_a, **_k: answer)
    result = _run(_project(tmp_path), tmp_path / "order", not_applicable={"vias_in_pads": "looked at"})
    assert result["states"]["vias_in_pads"] == "warnings", result


def test_a_long_list_of_unjudged_pads_is_cut_with_its_count(tmp_path, monkeypatch):
    from boardproof import pad_vias

    summary = {"coverage_gaps": ["nothing_checked"], "pads_not_judged": [f"J{n}.1" for n in range(50)]}
    monkeypatch.setattr(pad_vias, "check_vias_in_pads", lambda *_a, **_k: {"status": "incomplete", "summary": summary, "findings": []})
    reason = poc._vias_in_pads(tmp_path / "b.kicad_pcb", "jlcpcb", lambda: (2, 1.0, None), False, None, "looked")["reasons"][0]
    assert reason.endswith("J19.1 and 30 more"), reason


# --------------------------------------------------------------------------- issue 847: what a review found


def test_every_warning_site_states_its_side():
    """An unmarked warning stands, a net for a site added later; today no site is unmarked."""
    tree = ast.parse(Path(poc.__file__).read_text(encoding="utf-8"))
    sites = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Tuple) and len(node.elts) == 2 and getattr(node.elts[0], "value", None) == "warnings":
            sites.append(node.elts[1])
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "_item" and getattr(node.args[0], "value", None) == "warnings":
            sites += node.args[1].elts
    assert len(sites) > 25
    for site in sites:
        kinds = [k.value for k in getattr(site, "keywords", []) if k.arg == "kind"]
        assert kinds and not any(isinstance(n, ast.Constant) and n.value is None for n in ast.walk(kinds[0])), site.lineno


@pytest.mark.parametrize(("item", "reason", "where"), [
    ("bom_fields", poc.Said("unmarked", level="warnings"), "stands"),
    ("revision_marking", poc.Said("raised", level="incomplete", kind="raised"), "stands"),
    ("decoupling_distance", poc.Said("raised", level="incomplete", kind="raised"), "unknown"),
])
def test_the_side_of_what_is_unmarked_or_raised(item, reason, where):
    assert poc.owner_report.side(item, reason, "incomplete") == where


@pytest.mark.parametrize(("verdict", "gate_item", "stands"), [
    ("PASS", poc._item("no_findings", []), False),
    ("PASS", poc._item("incomplete", [poc.Said("did not compare")]), True),
    ("FAIL", poc._item("findings", [poc.Said("the main board check failed: 1 violation(s)")]), True),
    ("INCOMPLETE", poc._item("incomplete", [_HEADER, _UNPINNED]), False),
    ("INCOMPLETE", poc._item("incomplete", [_HEADER, "a run failed"]), True),
])
def test_the_owner_has_a_standing_sentence_of_the_main_check_exactly_when_the_line_has_a_point(tmp_path, verdict, gate_item, stands):
    silk = {"type": "silk_over_copper", "items": []}
    graded = {"verdict": verdict, "runs": 1, "violations": [silk] if verdict == "FAIL" else [], "lowered_checks": [],
              "parity": {"status": "required"}, "under_width": {"status": "checked", "items": []},
              "rule_loosening": {"status": "loosened", "summary": {"loosened": 1}}}
    entries = poc.owner_report._pre_order_entries(graded, {"board_gate": gate_item}, tmp_path / "no.kicad_pcb", "jlcpcb", None, None, False)
    standing = [e for e in entries if poc.owner_report.sentence_side(e.kind) == "stands"]
    assert bool(standing) == stands == poc._order({"board_gate": gate_item}, verdict)[0].startswith("not yet"), standing


@pytest.mark.parametrize("name", [n for n in poc.ITEMS if n != "board_gate"])
def test_every_item_with_a_standing_point_has_a_standing_sentence(name):
    for item in (poc._item("findings", ["a"]), poc._item("incomplete", ["b"]), poc._item("findings", [])):
        stands = poc._order({name: item}, "PASS")[0].startswith("not yet")
        said = poc.owner_report._item_sentences(name, item, True, [])
        assert any(poc.owner_report.sentence_side(e.kind) == "stands" for e in said) == stands, (item, said)


def test_a_sentence_said_elsewhere_never_hides_what_was_not_measured():
    item = poc._judged([("findings", "copper closer"), ("incomplete", "pads may be closer")])
    edge = poc.Said("copper", kind="edge_close")
    said = poc.owner_report._item_sentences("copper_to_edge", item, True, [edge])
    assert [e.kind for e in said] == ["item:copper_to_edge:unrun:stands"] and "pads may be closer" in said[0]
    loose = poc._item("findings", [poc.Said("edge rule 0.1 mm", kind="minor")])
    assert poc.owner_report._item_sentences("copper_to_edge", loose, True, [poc.Said("1 rule: hole size", kind="looser")])


@pytest.mark.parametrize(("causes", "known"), [([_UNPINNED], False), ([_UNPINNED, "a run failed"], True)])
def test_a_missing_gate_run_is_not_known_only_when_nothing_but_the_rules_is_unrecorded(tmp_path, stubbed, causes, known):
    pcb = _project(tmp_path)
    graded = {"verdict": "INCOMPLETE", "incomplete_reasons": causes}
    item = poc._copper_to_edge(pcb, "jlcpcb", lambda: (2, 1.0, None), graded, False)
    reason = next(r for r in item["reasons"] if "copper_edge_clearance" in r)
    assert poc.owner_report.side("copper_to_edge", reason, item["state"]) == ("stands" if known else "unknown")


def test_drawings_not_measured_are_said_beside_a_loose_edge_rule(tmp_path, stubbed, monkeypatch):
    real = poc.copper_edge.find_copper_near_edge
    monkeypatch.setattr(poc.copper_edge, "find_copper_near_edge", lambda *a, **k: {**real(*a, **k), "not_measured": 3})
    pcb = _project(tmp_path)
    _set_project(pcb, lambda d: d["board"]["design_settings"]["rules"].update(min_copper_edge_clearance=0.0))
    item = poc._copper_to_edge(pcb, "jlcpcb", lambda: (2, 1.0, None), {"verdict": "PASS"}, False)
    assert any("were not measured" in r for r in item["reasons"]), item


@pytest.mark.parametrize("kind", ["barcode", "table"])
def test_a_barcode_or_table_on_copper_counts_as_not_measured(kind):
    layer = '(layer "F.Cu")'
    node = f"(barcode {layer})" if kind == "barcode" else f"(table (cells (table_cell {layer})))"
    tree = write_layer.parse_string(f"(kicad_pcb {node})")
    assert poc.copper_edge._unmeasured_copper(tree) == [kind]


@pytest.mark.parametrize(("distance", "max_error", "stands"), [
    (0.195, None, False), (0.1949, None, True), (0.198, 0.002, False), (0.1979, 0.002, True), (0.19, 0.01, True), (0.1949, 1, True),
    (0.0, 0.005, True),
])
def test_a_shortfall_within_kicads_error_for_curves_is_small(tmp_path, stubbed, monkeypatch, distance, max_error, stands):
    """Issue 847, the manager's limit: the board's max_error, never more than 0.005 mm; the fab's figure here is 0.2 mm."""
    row = {"kind": "zone_fill", "item": "z", "layer": "F.Cu", "footprint": None, "physical": "z", "net": "GND",
           "exact": True, "distance_mm": distance, "position_mm": [1.0, 2.0]}
    monkeypatch.setattr(poc.copper_edge, "find_copper_near_edge", lambda *_a, **_k: {"status": "complete", "findings": [row], "not_measured": 0})
    pcb = _project(tmp_path)
    if max_error is not None:
        _set_project(pcb, lambda d: d["board"]["design_settings"]["rules"].update(max_error=max_error))
    item = poc._copper_to_edge(pcb, "jlcpcb", lambda: (2, 1.0, None), {"verdict": "PASS"}, False)
    reason = next(r for r in item["reasons"] if "lie closer" in r)
    assert poc.owner_report.side("copper_to_edge", reason, item["state"]) == ("stands" if stands else "small"), reason
    assert f"{distance} mm" in reason
    said = poc.owner_report._edge(pcb, 0.2, None, "the fab", None)
    assert [poc.owner_report.sentence_side(e.kind) for e in said] == ["stands" if stands else "small"], said


@pytest.mark.parametrize(("value", "stands"), [(0.195, False), (0.1949, True)])
def test_an_edge_rule_within_kicads_error_of_the_fabs_figure_is_small(tmp_path, stubbed, monkeypatch, value, stands):
    monkeypatch.setattr(poc.copper_edge, "find_copper_near_edge", lambda *_a, **_k: {"status": "complete", "findings": [], "not_measured": 2})
    pcb = _project(tmp_path)
    _set_project(pcb, lambda d: d["board"]["design_settings"]["rules"].update(min_copper_edge_clearance=value))
    item = poc._copper_to_edge(pcb, "jlcpcb", lambda: (2, 1.0, None), {"verdict": "PASS"}, False)
    assert poc._order({"copper_to_edge": item}, "PASS")[0].startswith("not yet") == stands, item["reasons"]
    assert any(f"{value} mm" in r for r in item["reasons"]), item["reasons"]


def test_a_fail_of_cosmetic_errors_only_is_a_standing_sentence_of_the_owner(tmp_path):
    graded = {"verdict": "FAIL", "runs": 1, "violations": [{"type": "silk_over_copper", "items": []}], "lowered_checks": [],
              "parity": {"status": "required"}, "under_width": {"status": "checked", "items": []},
              "rule_loosening": {"status": "none_found"}}
    gate_item = poc._item("findings", [poc.Said("verify_board verdict FAIL: 1 violation(s)", owner="the main board check failed: 1 violation(s)")])
    entries = poc.owner_report._pre_order_entries(graded, {"board_gate": gate_item}, tmp_path / "no.kicad_pcb", "jlcpcb", None, None, False)
    standing = [str(e) for e in entries if poc.owner_report.sentence_side(e.kind) == "stands"]
    assert standing == ["The main board check failed: 1 violation(s)."], entries


def test_symbols_without_a_library_id_stand_against_the_order(tmp_path, stubbed, monkeypatch):
    pcb = _project(tmp_path)
    root = pcb.with_suffix(".kicad_sch")
    real = poc.bom_lcsc.check_bom
    monkeypatch.setattr(poc.bom_lcsc, "check_bom", lambda *a, **k: {**real(*a, **k), "skipped_counts": {"no_lib_id": 2}})
    item = poc._bom_fields(pcb, root, {"bom": "x.csv", "parts_without_part_number": []}, False)
    reason = next(r for r in item["reasons"] if "without a library id" in r)
    assert poc.owner_report.side("bom_fields", reason, item["state"]) == "stands", item


def test_the_further_warnings_no_item_says_are_named_with_the_call_that_shows_them():
    [entry] = [part for part in poc.NOT_CHECKED if "verify_board(detail=true)" in part]
    for kind in ("ground paths", "cut-off zones", "Default-class power nets", "test points", "passives"):
        assert kind in entry
