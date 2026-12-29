"""``propose_staged_freerouting`` (issue 766), by real runs: the pinned Freerouting, KiCad's exporter and
importer and ``kicad-cli`` DRC. Nothing stands in for the export, the router, the import or an open count; where a
test breaks one step on purpose, it is to see a refusal fire.

The board has six two-pad nets: GND is routed (a dogleg close to SIGA, class ``Wide``), SIGB has a stub (class
``Mid``), and the pair rule ``Default``/``Wide`` 2 mm forces SIGA into a detour.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path

import pytest
from kicad_tools.schema import PCB
from kicad_tools.sexp import parse_string

from boardproof import board_rules, kicad_cli, rung_backends, staged_routing, write_layer
from boardproof.server import build_server
from boardproof.toolsets import routing as routing_toolset
from tests._fixture_copy import copy_fixture
from tests._kicad_faults import rewrite_bytes
from tests.test_verify_board_muted_checks import _edit_project
from tests.test_freerouting_sandbox import needs_freerouting
from tests.test_pcbnew_specctra import _project_rule_changed, _rules_file_added, needs_kicad_python

FIXTURES = Path(__file__).parent / "fixtures"
NETS = {"VCC": ((5, 4), (35, 26)), "GND": ((5, 12.5), (35, 12.5)), "SIGA": ((5, 9), (35, 9)),
        "SIGB": ((5, 16), (35, 16)), "SIGC": ((20, 3), (20, 27)), "SIGD": ((5, 21), (35, 21))}
TRACKS = [((5, 12.5), (12, 10.8), "GND"), ((12, 10.8), (28, 10.8), "GND"), ((28, 10.8), (35, 12.5), "GND"),
          ((5, 16), (15, 16), "SIGB")]
TESTPOINT = "TestPoint:TestPoint_THTPad_1.5x1.5mm_Drill0.7mm"

real = [needs_freerouting, needs_kicad_python]


def _tool(name: str):
    mcp = build_server()

    async def load():
        from mcp.client.client import Client

        async with Client(mcp, mode="auto") as client:
            await client.call_tool("load_toolset", {"name": "routing"})

    asyncio.run(load())
    return mcp._tool_manager.get_tool(name).fn


def propose(pcb: Path, stages, **kwargs) -> dict:
    return _tool("propose_staged_freerouting")(str(pcb), stages, timeout_seconds=120, **kwargs)


def confirm(pcb: Path, result: dict, **kwargs) -> dict:
    return _tool("confirm_route")(str(pcb), result["revision_token"], **kwargs)


def _build(folder: Path) -> Path:
    project = folder / "src"
    project.mkdir()
    pcb = project / "b.kicad_pcb"
    board = PCB.create(width=40.0, height=30.0)
    for i, (net, ends) in enumerate(NETS.items()):
        for j, (x, y) in enumerate(ends):
            board.add_footprint(TESTPOINT, f"TP{2 * i + j + 1}", x, y)
            assert board.assign_net_to_footprint_pad(f"TP{2 * i + j + 1}", "1", net)
    for start, end, net in TRACKS:
        assert board.add_trace(start, end, width=0.25, layer="F.Cu", net=net)
    write_layer.save_pcb(board, pcb)
    shutil.copy(FIXTURES / "krt_stress_congestion.kicad_pro", pcb.with_suffix(".kicad_pro"))
    proposal = board_rules.propose_board_rules(
        pcb, netclasses=[{"name": "Wide", "clearance": 1.5, "nets": ["GND"], "priority": 1},
                         {"name": "Mid", "clearance": 0.6, "nets": ["SIGB"], "priority": 2}],
        pair_clearances=[{"a": "Wide", "b": "Default", "clearance": 2.0}], allow_loosen=True, allow_incoherent=True,
        output_dir=folder / "rev")
    assert proposal["status"] == "proposed", proposal
    done = board_rules.confirm_board_rules(pcb, proposal["revision_token"], parity="not_applicable",
                                           parity_reason="no schematic")
    assert done["status"] == "applied", done
    return Path(done["output_pcb"])


@pytest.fixture(scope="module")
def built(tmp_path_factory) -> Path:
    return _build(tmp_path_factory.mktemp("staged"))


@pytest.fixture
def board(built, tmp_path) -> Path:
    copy_fixture(built.parent, tmp_path / "proj")
    return tmp_path / "proj" / built.name


@pytest.fixture
def smd_board(tmp_path) -> Path:
    for suffix in (".kicad_pcb", ".kicad_pro"):
        shutil.copy(FIXTURES / f"krt_stress_congestion{suffix}", tmp_path)
    return tmp_path / "krt_stress_congestion.kicad_pcb"


def _copper(pcb: Path):
    return routing_toolset.raw_copper(write_layer.load(pcb))


def _nets_of(copper) -> set[str]:
    return {key[-1] for key in copper.elements()}


def _drc(pcb: Path) -> dict:
    kicad_cli.ensure_kicad_cli_on_path()
    return kicad_cli.run_drc(pcb, refill_zones=True)


def _clearance_findings(report: dict) -> list[dict]:
    return [v for v in report["violations"] if v["type"] in staged_routing.CLEARANCE_TYPES]


def _files(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


# --- the acceptance items, by real runs -----------------------------------------------------------


@needs_freerouting
@needs_kicad_python
def test_two_stages_route_only_their_nets_keep_clearances_and_count_as_kicad_cli_does(board, tmp_path):
    before, files = _copper(board), _files(board.parent)
    result = propose(board, [["SIGA"], ["VCC", "SIGD"]])
    assert result["status"] == "pending_confirmation", result
    assert _files(board.parent) == files  # the proposal writes nothing
    assert result["open_before"] == {"open_total": len(_drc(board)["unconnected_items"]),
                                     "open_by_net": {n: 1 for n in ("SIGA", "SIGB", "SIGC", "SIGD", "VCC")}}
    first, second = result["stages"]
    assert first["open_by_net"] == {"SIGB": 1, "SIGC": 1, "SIGD": 1, "VCC": 1}
    assert second["open_by_net"] == result["open_after"]["open_by_net"] == {"SIGB": 1, "SIGC": 1}

    alone = tmp_path / "alone"
    copy_fixture(board.parent, alone)
    one = propose(alone / board.name, [["SIGA"]])
    assert confirm(alone / board.name, one)["status"] == "confirmed"
    assert _nets_of(_copper(alone / board.name) - before) == {"SIGA"}
    assert len(_drc(alone / board.name)["unconnected_items"]) == first["open_total"] == 4

    nodes = Counter(c.to_string() for c in write_layer.load(board).children if not c.is_atom)
    done = confirm(board, result)
    assert done["status"] == "confirmed", done
    # no item the board had is changed or gone, on any net
    assert not nodes - Counter(c.to_string() for c in write_layer.load(board).children if not c.is_atom)
    added = _copper(board) - before
    assert _nets_of(added) == {"SIGA", "VCC", "SIGD"}
    assert not before - _copper(board)  # the routed GND and the SIGB stub are as they were
    assert sum(added[k] for k in added if k[-1] == "SIGA") > 1  # the pair rule to skipped GND forced a detour
    report = _drc(board)
    assert _clearance_findings(report) == []
    assert done["drc_after"]["unconnected_count"] == result["open_after"]["open_total"] \
        == len(report["unconnected_items"]) == 2


@needs_freerouting
@needs_kicad_python
def test_a_split_that_loses_the_pair_rule_is_refused_by_drc(board, monkeypatch):
    """The guard behind the DSN: the same run without the copied class_class rules violates, and is refused."""
    split = staged_routing.split_classes

    def without_copied_rules(text, targets):
        out, ignored = split(text, targets)
        return re.sub(r"\n    \(class_class \(classes .*", "", out), ignored

    monkeypatch.setattr(staged_routing, "split_classes", without_copied_rules)
    result = propose(board, [["SIGA"]])
    assert (result["status"], result["code"], result["stage"]) == ("refused", "new_drc_violations", 1), result
    assert {v["type"] for v in result["violations"]} == {"clearance"}
    assert "revision_token" not in result


@needs_freerouting
@needs_kicad_python
def test_a_stage_on_an_smd_board_adds_copper_only_on_its_nets(smd_board):
    before = _copper(smd_board)
    result = propose(smd_board, [["SIG1", "SIG2"]])
    assert result["status"] == "pending_confirmation", result
    assert result["stages"][0]["fanout_stage"].startswith("off")
    assert "fanout stage was off" in result["fanout_note"]
    named = result["open_connections_of_named_nets"]
    assert len(named) == result["open_connections_of_named_nets_count"]
    assert len(named) == sum(result["open_after"]["open_by_net"].get(n, 0) for n in ("SIG1", "SIG2"))
    assert confirm(smd_board, result, acknowledge_router_flags=True)["status"] == "confirmed"
    assert _nets_of(_copper(smd_board) - before) == {"SIG1", "SIG2"}


@needs_freerouting
@needs_kicad_python
def test_the_fanout_stage_left_on_is_refused_because_it_routes_skipped_nets(smd_board, monkeypatch):
    options = routing_toolset.freerouting_router_options

    def fanout_stays_on(**kwargs):
        return options(**{**kwargs, "fanout_enabled": None})

    monkeypatch.setattr(routing_toolset, "freerouting_router_options", fanout_stays_on)
    result = propose(smd_board, [["SIG1", "SIG2"]])
    assert (result["status"], result["code"]) == ("refused", "copper_on_other_nets"), result
    assert "GND" in result["reason"] or "VDD" in result["reason"]


@needs_freerouting
@needs_kicad_python
@pytest.mark.parametrize("damage", ["moved", "removed"])
def test_a_routed_copy_that_changed_or_lost_existing_copper_is_refused(board, monkeypatch, damage):
    """The real import, then one existing segment of the routed copy damaged before it is compared."""
    specctra = routing_toolset.run_kicad_specctra

    def damaged(command, *args, **kwargs):
        report = specctra(command, *args, **kwargs)
        if command == "import":
            root = write_layer.load(args[0])
            stub = next(c for c in root.children if not c.is_atom and c.name == "segment")
            if damage == "removed":
                root.remove(stub)
            else:
                write_layer.set_number(stub.find("width"), 0, 0.3)
            write_layer.save(root, args[0])
        return report

    monkeypatch.setattr(routing_toolset, "run_kicad_specctra", damaged)
    result = propose(board, [["SIGA"]])
    assert (result["status"], result["code"]) == ("refused", "existing_copper_removed"), result


@needs_freerouting
@needs_kicad_python
def test_a_flagged_stage_needs_the_acknowledgement_and_confirm_names_the_flag(board, monkeypatch):
    monkeypatch.setattr(routing_toolset, "_freerouting_flags", lambda attempt: ["ses_import_incomplete"])
    result = propose(board, [["SIGD"]])
    assert result["requires_acknowledgement"] is True and result["router_flags"] == ["ses_import_incomplete"]
    bytes_before = board.read_bytes()
    refused = confirm(board, result)
    assert refused["status"] == "refused" and board.read_bytes() == bytes_before, refused
    done = confirm(board, result, acknowledge_router_flags=True)
    assert done["router_flags_acknowledged"] == ["ses_import_incomplete"], done


def _board_edited(pcb: Path) -> None:
    board = write_layer.load_pcb(pcb)
    assert board.add_trace((5, 27), (8, 27), width=0.25, layer="F.Cu", net="VCC")
    write_layer.save_pcb(board, pcb)


@needs_freerouting
@needs_kicad_python
@pytest.mark.parametrize("change", [_board_edited, _project_rule_changed, _rules_file_added],
                         ids=["board", "project", "rules"])
def test_a_file_changed_during_the_run_refuses_the_proposal(board, monkeypatch, change):
    if change is _rules_file_added:
        board.with_suffix(".kicad_dru").unlink()
    run = routing_toolset.run_freerouting

    def run_then_change(*args, **kwargs):
        out = run(*args, **kwargs)
        change(board)
        return out

    monkeypatch.setattr(routing_toolset, "run_freerouting", run_then_change)
    result = propose(board, [["SIGD"]])
    assert (result["status"], result["code"]) == ("refused", "board_changed_during_routing"), result
    assert "revision_token" not in result


@needs_freerouting
@needs_kicad_python
def test_confirm_refuses_a_board_changed_since_the_staged_proposal(board):
    result = propose(board, [["SIGD"]])
    _board_edited(board)
    bytes_before = board.read_bytes()
    refused = confirm(board, result)
    assert (refused["status"], refused["code"]) == ("refused", "board_changed_since_proposal"), refused
    assert board.read_bytes() == bytes_before


def _severity(name: str, value: str):
    def edit(pcb: Path) -> None:
        project = json.loads(pcb.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
        severities = project["board"]["design_settings"].get("rule_severities", {})
        _edit_project(pcb, {**severities, name: value})

    return edit


def _rule(text: str):
    # a test-local .kicad_dru under tmp_path (CLAUDE.md P2): no tool writes such a rule
    def edit(pcb: Path) -> None:
        rewrite_bytes(pcb.with_suffix(".kicad_dru"), lambda data: data + text.encode("utf-8"))

    return edit


MUTED_RULE = ('\n(rule "hand" (severity ignore) (constraint clearance (min 2mm)) '
              '(condition "A.NetClass == \'Wide\'"))\n')


@needs_freerouting
@needs_kicad_python
@pytest.mark.parametrize(("edit", "said"), [
    (_severity("unconnected_items", "ignore"), ("unconnected_items", "project")),
    (_severity("clearance", "warning"), ("clearance", "project")),
    (_rule(MUTED_RULE), ("hand",)),
    (_rule('\n(rule broken (constraint nonsense (min 1mm)))\n'), (".kicad_dru",)),
], ids=["open-items-muted", "clearance-lowered", "rule-muted", "rules-file-not-loaded"])
def test_a_project_drc_cannot_see_is_refused_before_any_routing(board, monkeypatch, edit, said):
    edit(board)
    monkeypatch.setattr(routing_toolset, "run_freerouting", lambda *a, **k: pytest.fail("the router ran"))
    result = propose(board, [["SIGD"]])
    assert (result["status"], result["code"]) == ("refused", "drc_cannot_see"), result
    assert all(word in result["reason"] for word in said), result["reason"]


@needs_freerouting
@needs_kicad_python
def test_a_new_short_that_only_the_extra_run_shows_refuses_the_stage(board, monkeypatch):
    """The plain report is real; the extra run's gets one short the start board did not have."""
    blind = staged_routing.drc_blind_spots
    calls = []

    def with_a_short(pcb, report, drc):
        reasons, short = blind(pcb, report, drc)
        assert short is not None  # the managed pair rule makes the extra run necessary
        calls.append(1)
        if len(calls) > 1:
            short = {**short, "violations": [*short["violations"], {
                "type": "shorting_items", "items": [{"description": "new", "pos": {}}]}]}
        return reasons, short

    monkeypatch.setattr(staged_routing, "drc_blind_spots", with_a_short)
    result = propose(board, [["SIGD"]])
    assert (result["status"], result["code"]) == ("refused", "new_drc_violations"), result


@needs_freerouting
@needs_kicad_python
@pytest.mark.parametrize("call", [1, 2], ids=["start-board", "stage"])
def test_a_drc_list_at_kicads_limit_is_incomplete(board, monkeypatch, call):
    run_drc, seen = kicad_cli.run_drc, []

    def cut(path, **flags):
        report = run_drc(path, **flags)
        if flags == {"refill_zones": True}:  # the judged runs, not the extra run for shorts
            seen.append(1)
            if len(seen) == call:
                report = {**report, "unconnected_items": report["unconnected_items"][:1] * 499}
        return report

    monkeypatch.setattr(kicad_cli, "run_drc", cut)
    result = propose(board, [["SIGD"]])
    assert result["status"] == "incomplete" and "unconnected_items at 499" in result["reason"], result
    assert "revision_token" not in result


def test_pads_in_keepouts_reads_a_rule_area_inside_a_footprint_and_ignores_a_partial_one(tmp_path):
    pcb = tmp_path / "k.kicad_pcb"
    board = PCB.create(width=40.0, height=20.0)
    for ref, x in (("R1", 5.0), ("R2", 25.0)):
        board.add_footprint("Resistor_SMD:R_0805_2012Metric", ref, x, 10.0)
        assert board.assign_net_to_footprint_pad(ref, "1", "SIG")
    write_layer.save_pcb(board, pcb)
    read = {f.reference: f.pads[0].at_mm for f in staged_routing.raw_geometry.read_footprints(write_layer.load(pcb))}

    def area(number: int, at, half: float, tracks: str = "not_allowed") -> str:
        x, y = at
        points = " ".join(f"(xy {px} {py})" for px, py in
                          ((x - half, y - half), (x + half, y - half), (x + half, y + half), (x - half, y + half)))
        return (f'(zone (net 0) (net_name "") (layer "F.Cu") (uuid "77777777-0000-4000-8000-00000000000{number}") '
                f"(hatch edge 0.5) (connect_pads (clearance 0)) (min_thickness 0.25) (keepout (tracks {tracks}) "
                "(vias not_allowed) (pads allowed) (copperpour not_allowed) (footprints allowed)) "
                f"(fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon (pts {points})))")

    board = write_layer.load_pcb(pcb)
    footprints = [c for c in board._sexp.children if not c.is_atom and c.name == "footprint"]
    footprints[1].append(parse_string(area(2, read["R2"], 1.5)))  # inside R2's footprint: covers its pad 1
    board._sexp.append(parse_string(area(1, read["R1"], 0.2)))  # over R1's pad 1 only in part
    # covers R1's pad but allows tracks: a node paired with another zone's outline would name R1 or lose R2
    board._sexp.append(parse_string(area(3, read["R1"], 1.5, tracks="allowed")))
    write_layer.save_pcb(board, pcb)

    (pad,) = staged_routing.pads_in_keepouts(write_layer.load(pcb), {"SIG"})
    assert (pad["pad"], pad["layer"]) == ("R2.1", "F.Cu")


@needs_freerouting
@needs_kicad_python
def test_an_smd_pad_inside_a_pour_outline_is_reached(tmp_path):
    """The case of the issue 758 audit (R1.2 inside the GND pour): no keepout is laid over pours, so it routes."""
    for source in (FIXTURES / "zone_obstacle").iterdir():
        shutil.copy(source, tmp_path)
    result = propose(tmp_path / "zone_obstacle.kicad_pcb", [["LED_ANODE"]])
    assert result["status"] == "pending_confirmation", result
    assert "LED_ANODE" not in result["open_after"]["open_by_net"]
    assert result["open_pads_in_keepouts"] == []


@needs_freerouting
@needs_kicad_python
def test_a_stage_drc_cannot_judge_is_refused(board, monkeypatch):
    blind, calls = staged_routing.drc_blind_spots, []

    def blind_after_the_start(pcb, report, drc):
        reasons, short = blind(pcb, report, drc)
        calls.append(1)
        return (["the run for shorts gave no report"], None) if len(calls) > 1 else (reasons, short)

    monkeypatch.setattr(staged_routing, "drc_blind_spots", blind_after_the_start)
    result = propose(board, [["SIGD"]])
    assert (result["status"], result["code"], result["stage"]) == ("refused", "drc_cannot_see", 1), result


@needs_freerouting
@needs_kicad_python
@pytest.mark.parametrize("call", [1, 2], ids=["start-board", "stage"])
def test_a_cut_list_of_the_run_for_shorts_is_incomplete(board, monkeypatch, call):
    blind, calls = staged_routing.drc_blind_spots, []

    def cut(pcb, report, drc):
        reasons, short = blind(pcb, report, drc)
        calls.append(1)
        if len(calls) == call:
            entry = {"type": "shorting_items", "severity": "error", "items": []}
            short = {**short, "violations": [entry] * 199}
        return reasons, short

    monkeypatch.setattr(staged_routing, "drc_blind_spots", cut)
    result = propose(board, [["SIGD"]])
    assert result["status"] == "incomplete" and "shorting_items at 199" in result["reason"], result


@needs_freerouting
@needs_kicad_python
def test_a_board_reached_through_symlinks_of_another_name_is_not_taken_for_changed(board):
    alias = board.parent / "alias.kicad_pcb"
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_dru"):
        alias.with_suffix(suffix).symlink_to(board.with_suffix(suffix).name)
    result = propose(alias, [["SIGD"]])
    assert result["status"] == "pending_confirmation", result
    assert confirm(alias, result).get("code") != "board_changed_since_proposal"


@needs_freerouting
@needs_kicad_python
def test_an_open_smd_pad_inside_a_tracks_keepout_is_named_with_the_reason(tmp_path):
    pcb = tmp_path / "k.kicad_pcb"
    board = PCB.create(width=30.0, height=20.0)
    for ref, x in (("R1", 5.0), ("R2", 25.0)):
        board.add_footprint("Resistor_SMD:R_0805_2012Metric", ref, x, 10.0)
        assert board.assign_net_to_footprint_pad(ref, "1", "SIG")
    write_layer.save_pcb(board, pcb)
    root = write_layer.load(pcb)
    at = next(f for f in staged_routing.raw_geometry.read_footprints(root) if f.reference == "R1").pads[0].at_mm
    board = write_layer.load_pcb(pcb)
    x, y = at
    points = " ".join(f"(xy {px} {py})" for px, py in
                      ((x - 1.5, y - 1.5), (x + 1.5, y - 1.5), (x + 1.5, y + 1.5), (x - 1.5, y + 1.5)))
    board._sexp.append(parse_string(
        '(zone (net 0) (net_name "") (layer "F.Cu") (uuid "77777777-0000-4000-8000-000000000001") (hatch edge 0.5) '
        "(connect_pads (clearance 0)) (min_thickness 0.25) (keepout (tracks not_allowed) (vias not_allowed) "
        "(pads allowed) (copperpour not_allowed) (footprints allowed)) (fill (thermal_gap 0.5) "
        f"(thermal_bridge_width 0.5)) (polygon (pts {points})))"))
    write_layer.save_pcb(board, pcb)
    shutil.copy(FIXTURES / "krt_stress_congestion.kicad_pro", pcb.with_suffix(".kicad_pro"))

    result = propose(pcb, [["SIG"]])
    assert result["status"] == "pending_confirmation", result
    assert result["open_after"]["open_by_net"] == {"SIG": 1}
    (open_one,) = result["open_connections_of_named_nets"]
    assert any("R1" in item for item in open_one["items"]), open_one
    (pad,) = result["open_pads_in_keepouts"]
    assert (pad["pad"], pad["net"], pad["layer"]) == ("R1.1", "SIG", "F.Cu")
    assert "forbids tracks" in pad["reason"]


@needs_kicad_python
def test_the_dsn_differs_from_kicads_export_only_in_the_classes(board, tmp_path):
    pcb = write_layer.load_pcb(board)
    pcb.add_footprint(TESTPOINT, "J-1", 30, 27)
    assert pcb.assign_net_to_footprint_pad("J-1", "1", "SIGD")
    write_layer.save_pcb(pcb, board)
    export = routing_toolset.export_dsn_with_kicad(board, tmp_path / "dsn")
    before = Path(export["dsn_path"]).read_text(encoding="utf-8")
    after, ignored = staged_routing.split_classes(before, {"SIGA"})
    assert '"J-1"-1' in before and '"J-1"-1' in after
    head = before.index("(class ")
    assert after[:head] == before[:head]  # nothing before the classes
    tail = before.index("(wiring")
    assert after.endswith(before[tail:])
    assert ignored and all(name.startswith(staged_routing.SKIP_PREFIX) for name in ignored)
    # every class keeps its rules, and each net is still in exactly one class
    for net in NETS:
        assert len(re.findall(rf"\(class \S+(?: \S+)*? {net}(?=[ \n])", after)) == 1, net
    same, nothing = staged_routing.split_classes(before, set(NETS))
    assert (same, nothing) == (before, [])


@needs_freerouting
@needs_kicad_python
def test_a_run_reaches_no_server_even_with_no_proxy_naming_github(board, tmp_path, monkeypatch):
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "api.github.com,.github.com")
    export = routing_toolset.export_dsn_with_kicad(board, tmp_path / "dsn")
    run, output = subprocess.run, []

    def logged(args, **kwargs):
        args = [args[0], "-Djavax.net.debug=ssl:handshake", *args[1:]]
        done = run(args, **kwargs)
        output.append((done.stdout + done.stderr).decode("utf-8", "replace").lower())
        return done

    monkeypatch.setattr(routing_toolset.subprocess, "run", logged)
    routing_toolset.run_freerouting(export["dsn_path"], tmp_path / "b.ses", max_passes=2, timeout=120)
    assert "clienthello" not in output[-1]


def test_the_availability_probe_runs_behind_the_closed_proxy(monkeypatch, tmp_path):
    jar = tmp_path / "f.jar"
    jar.write_bytes(b"x")
    monkeypatch.setattr(routing_toolset, "find_java", lambda: Path("java"))
    monkeypatch.setattr(routing_toolset, "find_freerouting_jar", lambda: jar)
    monkeypatch.setattr(rung_backends, "_kicad_specctra_problem",
                        lambda: (None, {"available": True, "python": "kicad", "pcbnew_version": "10"}))
    monkeypatch.setenv("NO_PROXY", "api.github.com")
    seen = {}

    def fake_run(args, **kwargs):
        seen["args"], seen["env"] = list(args), kwargs["env"]
        return subprocess.CompletedProcess(args, 0, b"Freerouting v2.5.0", b"")

    monkeypatch.setattr(rung_backends.subprocess, "run", fake_run)
    rung_backends.freerouting_availability()
    assert "-Dhttps.proxyHost=127.0.0.1" in seen["args"][: seen["args"].index("-jar")]
    assert "-Dhttp.nonProxyHosts=" in seen["args"] and "NO_PROXY" not in seen["env"]


def test_the_offline_environment_drops_what_would_get_round_the_closed_proxy_and_names_it(monkeypatch):
    for name, value in (("NO_PROXY", "x"), ("https_proxy", "http://p:1"), ("_JAVA_OPTIONS", "-Xss2m"),
                        ("FREEROUTING__ROUTER__X", "1"), ("JAVA_TOOL_OPTIONS", "-Xmx1g")):
        monkeypatch.setenv(name, value)
    with routing_toolset.offline_jvm() as (flags, env, dropped):
        assert "-Dhttp.nonProxyHosts=" in flags and "-Dhttps.proxyHost=127.0.0.1" in flags
        assert not {"NO_PROXY", "https_proxy", "_JAVA_OPTIONS", "FREEROUTING__ROUTER__X"} & set(env)
        assert env["JAVA_TOOL_OPTIONS"] == "-Xmx1g" and env["PATH"] == os.environ["PATH"]
    assert dropped == ["FREEROUTING__ROUTER__X", "_JAVA_OPTIONS"]


@needs_freerouting
@needs_kicad_python
def test_a_run_result_names_the_variables_it_dropped(board, tmp_path, monkeypatch):
    monkeypatch.setenv("_JAVA_OPTIONS", "-Xss2m")
    export = routing_toolset.export_dsn_with_kicad(board, tmp_path / "dsn")
    log = routing_toolset.run_freerouting(export["dsn_path"], tmp_path / "b.ses", max_passes=1, timeout=120)
    assert log["environment_dropped"] == ["_JAVA_OPTIONS"] and log["environment_note"]


# --- refusals that need no run --------------------------------------------------------------------


@pytest.mark.parametrize("stages", [[], [[]], [["A", "A"]], [["A"], "B"], [[1]], "A"])
def test_stages_that_are_not_lists_of_distinct_net_names_are_incomplete(stages, smd_board):
    result = propose(smd_board, stages)
    assert result["status"] == "incomplete" and "revision_token" not in result, result


def test_a_project_without_a_project_file_is_refused(smd_board):
    smd_board.with_suffix(".kicad_pro").unlink()
    result = propose(smd_board, [["SIG1"]])
    assert result["code"] == "project_file_missing", result


DSN = """(pcb x (parser (string_quote ")) (network (net A (pins "J-1"-1)) (net "B b" (pins U-2))
    (class kicad_default A "B b" (rule (clearance 200)))) (wiring))"""


def test_split_reads_quoted_names_and_leaves_pin_references_as_written():
    out, ignored = staged_routing.split_classes(DSN, {"A"})
    assert ignored == ["boardproof_skip_0"]
    assert '"J-1"-1' in out and '(class boardproof_skip_0 "B b"\n' in out and "(class kicad_default A\n" in out


@pytest.mark.parametrize(("dsn", "targets", "said"), [
    (DSN, {"C"}, "not in the DSN's network"),
    (DSN.replace('A "B b" (rule', 'A (rule'), {"A"}, "not in exactly one DSN class"),
    (DSN.replace("kicad_default", "boardproof_skip_9"), {"A"}, "not distinct"),
    (DSN.replace("(wiring))", "(wiring)"), {"A"}, "ends inside"),
    (DSN.replace("(class kicad_default", "(via_rule x) (class kicad_default"), {"A"}, "not read"),
    (DSN.replace("(class kicad_default", "(class_class (classes a b c) (rule (clearance 1))) (class kicad_default"),
     {"A"}, "class_class"),
])
def test_split_refuses_what_it_does_not_read(dsn, targets, said):
    with pytest.raises(staged_routing.SplitRefused, match=said):
        staged_routing.split_classes(dsn, targets)


def test_only_the_splits_own_class_copies_can_be_ignored():
    with pytest.raises(routing_toolset.FreeroutingError):
        routing_toolset.freerouting_router_options(ignore_net_classes=["Power"])


def test_new_problems_are_errors_and_any_new_clearance_finding():
    def finding(kind, severity, text):
        return {"type": kind, "severity": severity, "description": text, "items": [{"description": text, "pos": {}}]}

    old = finding("clearance", "error", "old")
    after = {"violations": [old, finding("clearance", "warning", "a"), finding("track_dangling", "warning", "b"),
                            finding("starved_thermal", "error", "c")]}
    assert [v["type"] for v in staged_routing.new_problems({"violations": [old]}, after)] \
        == ["clearance", "starved_thermal"]
