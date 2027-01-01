"""Issue 781: verify_board shows what the other checks know, KiCad's checks that are off by default, and what did not run.

One board per kind, PASS under a DRC that reports nothing, with the warning at its place; the five KiCad checks are read with
the real kicad-cli. The boards are those of each check's own tests.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import time
from pathlib import Path

import pytest

from boardproof import copper_path_check, output_detail, own_checks, own_warnings, owner_report, verify_board, write_layer, zone_islands
from tests import test_copper_path_check as paths
from tests import test_default_class_nets as classes
from tests import test_pad_vias as vias
from tests import test_passive_distance as passive
from tests import test_testpoint_distance as testpoint
from tests import test_zone_islands as islands
from tests.test_verify_board_netlist_guard import _hierarchical_pass_board

real_kicad = pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="kicad-cli not installed")
FIXTURES = Path(__file__).parent / "fixtures"


def _clean(board, **kw) -> dict:
    return {"violations": [], "unconnected_items": [], "ignored_checks": []}


def _passes(pcb: Path, drc=_clean, parity: str = "not_applicable") -> dict:
    result = verify_board.verify_board(pcb, parity=parity, parity_reason="board only" if parity == "not_applicable" else None,
                                       baseline=verify_board.snapshot_rules(pcb, drc=drc), drc=drc,
                                       refill=verify_board.kicad_refill_in_place)
    assert result["verdict"] == "PASS", result["incomplete_reasons"]
    return result


def _row(kind: str, pcb: Path) -> dict:
    got: list[dict] = []
    [spec] = [k for k in own_checks.FURTHER if k.name == kind]
    own_checks._kind_row(spec, pcb, got.append)
    return got[0]


def _long_way_round(folder: Path) -> Path:
    """Two ground pads 2 mm apart, joined only by a track 20 mm out and back."""
    u1 = passive.fp("U1", 100, 100, passive.pad("1", 0, 0, "GND"), passive.pad("2", 2, 0, "GND"))
    corners = [(100, 100), (100, 80), (102, 80), (102, 100)]
    tracks = [f'(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width 0.25) (layer "F.Cu") (net "GND") '
              f'(uuid "{passive.uid()}"))' for a, b in zip(corners, corners[1:], strict=False)]
    return passive.board(folder, u1, *tracks)


BOARDS = {
    "via_in_pad": (lambda d: vias.board(d, vias.part("U1", vias.ep(), vias.hole(0, 0))), "pad U1.9 (front): open_hole_under_paste"),
    "ground_copper_path": (_long_way_round, "U1 ground pads 1-2 on GND: copper path 4"),
    "cut_off_zone_area": (lambda d: islands.island_board(d), "GND on B.Cu at ("),
    "default_class_power_net": (lambda d: classes.board(d, classes.passive("R1", "+24V", "/LED_A"), classes.seg("+24V")),
                                "net +24V (supply)"),
    "testpoint_distance": (lambda d: testpoint.board(d, testpoint.tp("TP1", 100, 40), testpoint.part("R1", 101.28, 40, 3)),
                           "TP1 pad 1, 0.28 mm to R1 pad 1"),
    "decoupling_distance": (lambda d: passive.board(d, passive.fp("U1", 100, 100, passive.pad("1", 0, 0, "+3V3")),
                                                    passive.two("C1", 130, 100, "+3V3", "GND")), "C1 pad 1 on +3V3: too_far"),
    "passive_distance": (lambda d: passive.board(d, passive.U1, passive.two("R1", 130, 100, "FB", "GND")),
                         "R1 30 mm from U1.1 on FB"),
}


def test_only_the_kinds_that_are_not_usual_on_good_boards_have_a_sentence() -> None:
    said = {k.name for k in own_checks.FURTHER if k.consequence} | {c for c, why in own_checks.IGNORED_CHECKS.items() if why}
    assert said == {"via_in_pad", "testpoint_distance", "tuning_profile_track_geometries"}


def test_every_further_kind_has_a_board() -> None:
    assert set(BOARDS) == {k.name for k in own_checks.FURTHER}


@pytest.mark.parametrize("kind", BOARDS)
def test_a_passing_board_shows_the_warning_at_its_place(tmp_path: Path, kind: str) -> None:
    build, where = BOARDS[kind]
    pcb = build(tmp_path)
    _passes(pcb)
    row = _row(kind, pcb)
    assert row["count"] >= 1 and any(where in p["where"] for p in row["places"]), row


_JUDGES_PARTS = ("via_in_pad", "ground_copper_path", "cut_off_zone_area", "testpoint_distance", "decoupling_distance",
                 "passive_distance")


def test_a_check_that_judged_nothing_is_partly_read_and_never_an_absence(tmp_path: Path) -> None:
    empty = passive.board(tmp_path)
    # an edge connector pad is no "smd" pad, and the via check still judges such pads
    edge = vias.board(tmp_path / "edge", vias.part("J1", vias.ep(layers='"F.Cu"').replace(" smd ", " connect ")))
    for pcb in (empty, edge):
        for kind in _JUDGES_PARTS:
            row = _row(kind, pcb)
            assert row["status"] == "partly_read" and row["reason"].startswith(("nothing was judged", "not all")), row
            assert "count" not in row, row
    cap = passive.board(tmp_path / "cap", passive.two("C1", 100, 100, "+3V3", "GND"))
    row = _row("ground_copper_path", cap)
    assert row["status"] == "partly_read" and "skipped" in row["reason"] and "nothing_recognised" not in row, row


def test_no_sentence_for_a_row_where_only_no_such_part_was_recognised() -> None:
    row = {"kind": "testpoint_distance", "status": "partly_read", "reason": "r", "tool": "check_testpoint_distances"}
    assert owner_report._own({own_warnings.KEY: {"kinds": [{**row, "nothing_recognised": True}]}}) == []
    assert "testpoint distance" in owner_report._own({own_warnings.KEY: {"kinds": [row]}})[0]


@pytest.mark.parametrize(("state", "said"), [("", True), ("(filling yes) (capping yes)", False)])
def test_a_filled_and_capped_via_gets_no_solder_sentence(tmp_path: Path, state: str, said: bool) -> None:
    pcb = vias.board(tmp_path, vias.part("U1", vias.ep()), vias.via(100, 80, extra=state))
    row = _row("via_in_pad", pcb)
    sentences = [e for e in owner_report._own({own_warnings.KEY: {"kinds": [row]}}) if "solder can run" in e]
    assert bool(sentences) is said, (row, sentences)
    assert all("not stated as filled" in e for e in sentences)


@pytest.mark.parametrize("kind", [k.name for k in own_checks.FURTHER])
def test_a_board_that_cannot_be_read_is_not_read(tmp_path: Path, kind: str) -> None:
    pcb = tmp_path / "b.kicad_pcb"
    pcb.mkdir()
    row = _row(kind, pcb)
    assert row["status"] == "not_read" and row["reason"] and "count" not in row and "places" not in row, row


# --- the five KiCad checks ---------------------------------------------------------------------------------------------


def _ignored(pcb: Path) -> dict[str, dict]:
    rows: list[dict] = []
    own_checks._ignored_rows(pcb, rows.append)
    return {r["kind"]: r for r in rows}


def _severities(pcb: Path, edit) -> None:
    path = pcb.with_suffix(".kicad_pro")
    data = json.loads(path.read_text(encoding="utf-8"))
    edit(data)
    write_layer.save_project(data, path)


@real_kicad
def test_missing_courtyard_and_footprint_type_and_via_off_centre(tmp_path: Path) -> None:
    # an SMD footprint with a through-hole pad and no courtyard; a track that ends inside a via, off its centre
    part = vias.part("U1", vias.hole(0, 0, size=1.0)).replace('(at 100 80) ', '(at 100 80) (attr smd) ', 1)
    track = '(segment (start 110 80) (end 115.2 80) (width 0.25) (layer "F.Cu") (net 0) (uuid "00000000-0000-4000-8000-00000000aaaa"))'
    pcb = vias.board(tmp_path, part, track, vias.via(115, 80))
    _passes(pcb)
    rows = _ignored(pcb)
    assert "Footprint U1" in rows["missing_courtyard"]["places"][0]["where"], rows
    assert "Footprint U1" in rows["footprint_type_mismatch"]["places"][0]["where"], rows
    assert "115" in rows["track_not_centered_on_via"]["places"][0]["where"], rows
    assert rows["footprint_filters_mismatch"]["status"] == "not_read", rows  # no schematic
    assert rows["tuning_profile_track_geometries"]["nothing_recognised"] is True, rows


@real_kicad
def test_a_check_the_project_has_on_is_left_to_kicads_lists(tmp_path: Path) -> None:
    pcb = vias.board(tmp_path, vias.part("U1", vias.hole(0, 0)))
    _severities(pcb, lambda d: d.setdefault("board", {}).setdefault("design_settings", {}).setdefault(
        "rule_severities", {}).update(missing_courtyard="warning"))
    assert _ignored(pcb)["missing_courtyard"]["status"] == "in_kicad_lists"


@real_kicad
def test_footprint_filters_are_read_against_the_schematic(tmp_path: Path) -> None:
    pcb = _hierarchical_pass_board(tmp_path)  # a real PASS with its schematic
    sheet = pcb.parent / "led.kicad_sch"
    root = write_layer.load(sheet)
    nodes = [root]
    while nodes:
        node = nodes.pop()
        nodes.extend(c for c in node.children if not c.is_atom)
        if node.name == "property" and node.get_string(0) == "ki_fp_filters" and node.get_string(1) == "R_*":
            write_layer.set_string(node, 1, "Nothing_*")
    write_layer.save(root, sheet)
    result = verify_board.verify_board(pcb, parity="required", baseline=verify_board.snapshot_rules(pcb))
    assert result["verdict"] == "PASS", (result["violations"], result["incomplete_reasons"])
    row = _ignored(pcb)["footprint_filters_mismatch"]
    assert row["count"] == 1 and row["places"][0]["where"].startswith("Footprint R1 at ("), row


@real_kicad
def test_a_tuning_profile_that_the_tracks_do_not_follow_is_found(tmp_path: Path) -> None:
    for name in (FIXTURES / "verify_pass_base").glob("verify_pass_base.kicad_*"):
        shutil.copy(name, tmp_path / name.name)
    pcb = tmp_path / "verify_pass_base.kicad_pcb"
    layer = {"signal_layer": "F.Cu", "top_reference_layer": "F.Cu", "bottom_reference_layer": "B.Cu", "diff_pair_gap": 0,
             "delay": 0, "width": 900000}

    def tune(data: dict) -> None:
        data["tuning_profiles"] = {"meta": {"version": 0}, "tuning_profiles_impedance_geometric": [{
            "profile_name": "P", "type": 0, "target_impedance": 50.0, "enable_time_domain_tuning": False,
            "via_prop_delay": 0, "via_overrides": [], "layer_entries": [layer]}]}
        data["net_settings"]["classes"][0]["tuning_profile"] = "P"
        data["net_settings"]["meta"] = {"version": 5}

    _severities(pcb, tune)
    _passes(pcb)
    row = _ignored(pcb)["tuning_profile_track_geometries"]
    assert row["count"] == 6 and "on F.Cu" in row["places"][0]["where"], row


# --- the section of the tool's call ------------------------------------------------------------------------------------


def _hashes(folder: Path) -> dict[str, str]:
    return {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.rglob("*")) if p.is_file()}


def _finish(pcb: Path, result: dict, **kw) -> dict:
    with own_checks.Run(pcb, **kw) as run:
        return run.finish(result[own_warnings.KEY])


@real_kicad
def test_the_worker_fills_the_section_and_leaves_the_project_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = vias.board(tmp_path, vias.part("U1", vias.ep(), vias.hole(0, 0)))
    monkeypatch.setattr(own_checks, "limit_s", lambda _gate_s: 300.0)
    result = _passes(pcb)
    before = _hashes(pcb.parent)
    section = _finish(pcb, result)
    assert _hashes(pcb.parent) == before
    rows = {r["kind"]: r for r in section["kinds"]}
    named = [*section.get("without_finding", []), *section.get("in_kicad_lists", [])]
    assert sorted([*rows, *named]) == sorted(["collinear_joint", "duplicate_track", "footprint_zone_against_library", "tidiness", *own_checks.IGNORED_CHECKS,
                                              *(k.name for k in own_checks.FURTHER)]), section
    assert not set(rows) & set(named) and section["kinds"][0]["count"]  # a finding first
    assert rows["via_in_pad"]["count"] and rows["missing_courtyard"]["count"] == 1, rows
    assert set(section["not_run"]) <= {"failed", "cut_off_by_time", "not_started_here", "not_part_of_this_tool"}
    # with nothing over five places the short answer leaves out only the places of the one-line kinds (issue 854)
    assert own_warnings.shorten(section) == {**section, "kinds": [
        {k: v for k, v in r.items() if r["kind"] not in _ONE_LINE or k != "places"} for r in section["kinds"]]}
    said = owner_report.section(owner_report.gate_entries(result | {own_warnings.KEY: section}))["entries"]
    assert any("via in pad: pad U1.9" in e and "solder" in e for e in said), said


def _child(monkeypatch: pytest.MonkeyPatch, code: str, limit: float = 120.0) -> None:
    """A stand-in for the worker; ``limit``: the seconds after the verdict, so that no test depends on the machine's speed."""
    monkeypatch.setattr(own_checks, "_worker_command", lambda: [sys.executable, "-c", code])
    monkeypatch.setattr(own_checks, "limit_s", lambda _gate_s: limit)


def _says(*lines: dict, then: str = "time.sleep(600)") -> str:
    text = "".join(json.dumps(x) + chr(10) for x in lines)
    return f"import sys,time; open(sys.argv[2],'w').write({text!r}); {then}"


def test_the_limit_after_the_verdict() -> None:
    assert [own_checks.limit_s(g) for g in (2, 35, 479)] == [10.0, 17.5, 60.0]


def test_every_tidiness_check_runs_here_or_is_named_as_not_started() -> None:
    from boardproof import board_tidiness

    assert sorted(own_checks.TIDY_HERE + own_checks.TIDY_NOT_HERE) == sorted(board_tidiness.CHECKS)


VIAS = {"kind": "via_in_pad", "status": "read", "count": 0, "places": [], "tool": "check_vias_in_pads"}
TIDY = {"tidy": "detours", "count": 2, "gap": None}


@pytest.mark.parametrize("marker", [False, True])
def test_what_the_limit_cuts_stands_in_not_run_and_tidiness_alone_is_not_waited_for(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marker: bool) -> None:
    lines = [VIAS, TIDY, *([{"before_tidiness": "done"}] if marker else [])]
    _child(monkeypatch, _says(*lines), limit=300.0 if marker else 5.0)  # with the marker the limit is never reached
    pcb = passive.board(tmp_path)
    section = _finish(pcb, {own_warnings.KEY: own_warnings.read(pcb)})
    cut = section["not_run"]["cut_off_by_time"]
    assert "via_in_pad" not in cut and "passive_distance" in cut and "missing_courtyard" in cut, section
    assert section["not_run"]["not_started_here"] == {"tool": "report_board_tidiness", "sub_checks": list(own_checks.TIDY_NOT_HERE)}
    [tidy] = [r for r in section["kinds"] if r["kind"] == "tidiness"]
    assert tidy["status"] == "partly_read" and tidy["counts"] == {"detours": 2} and "via_lines" in tidy["reason"], tidy
    assert ("alone" in tidy["reason"]) is marker, tidy
    assert "count" not in next(r for r in section["kinds"] if r["kind"] == "passive_distance")


def _alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def _wait_for(done, what: str) -> None:
    for _ in range(600):
        if done():
            return
        time.sleep(0.05)
    raise AssertionError(what)


@pytest.mark.skipif(not Path("/proc/self/stat").is_file(), reason="reads /proc")
@pytest.mark.parametrize("end", ["finish", "error", "cancel", "died"])
def test_the_worker_and_what_it_started_are_gone_however_the_call_ends(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, end: str) -> None:
    pids = tmp_path / "pids"
    _child(monkeypatch, "import os,subprocess,sys,time; c=subprocess.Popen([sys.executable,'-c','import time; time.sleep(600)']); "
                        f"open({str(pids)!r},'w').write(f'{{os.getpid()}} {{c.pid}} '); "
                        + ("sys.exit(3)" if end == "died" else "time.sleep(600)"), limit=0.2)
    pcb = passive.board(tmp_path)
    try:
        with own_checks.Run(pcb) as run:
            _wait_for(lambda: pids.is_file() and pids.read_text().endswith(" "), "the stand-in did not start")
            if end == "error":
                raise KeyError("the gate failed")
            if end == "cancel":
                run.cancel()
            run.finish(own_warnings.read(pcb))
    except KeyError:
        pass
    _wait_for(lambda: not any(_alive(int(p)) for p in pids.read_text().split()), "a process is left over")
    assert not Path(run.tmp.name).exists()


def test_a_worker_that_dies_is_failed_and_tidiness_can_be_switched_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _child(monkeypatch, "raise SystemExit('boom')")
    pcb = passive.board(tmp_path)
    section = _finish(pcb, {own_warnings.KEY: own_warnings.read(pcb)}, tidiness=False)
    assert section["not_run"]["switched_off"] == ["tidiness"] and "tidiness" not in [r["kind"] for r in section["kinds"]]
    assert "via_in_pad" in section["not_run"]["failed"] and section["status"] == "partly_read"
    assert all("boom" in r["reason"] for r in section["kinds"][len(own_warnings.KINDS):]), section
    said = owner_report.gate_entries({"runs": 3, "under_width": {"status": "checked", "items": []}, "lowered_checks": [],
                                      "parity": {"status": "required"}, own_warnings.KEY: section})
    assert sum("further check(s)" in e for e in said) == 1, said


@pytest.mark.parametrize("verdict", ["PASS", "FAIL", "INCOMPLETE"])
def test_the_tools_verdict_is_the_same_with_the_section_on_off_and_failing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                           verdict: str) -> None:
    import asyncio

    from boardproof.server import build_server

    pcb = passive.board(tmp_path, passive.U1, passive.two("R1", 130, 100, "FB", "GND"))
    errors = [{"type": "clearance", "severity": "error", "description": "x", "items": []}] if verdict == "FAIL" else []

    def drc(board, **kw):
        return {"violations": errors, "unconnected_items": [], "ignored_checks": []}

    baseline = None if verdict == "INCOMPLETE" else verify_board.snapshot_rules(pcb, drc=drc)
    real = verify_board.verify_board
    monkeypatch.setattr(verify_board, "verify_board", lambda path, **kw: real(path, drc=drc, **kw))
    [tool] = [t for t in build_server()._tool_manager.list_tools() if t.name == "verify_board"]

    def call() -> dict:
        return asyncio.run(tool.fn(str(pcb), "not_applicable", None, parity_reason="board only", baseline=baseline))

    on = call()
    with monkeypatch.context() as m:
        m.setattr(own_checks.Run, "finish", lambda self, section: section)
        off = call()
    with monkeypatch.context() as m:
        _child(m, "raise SystemExit(1)")
        failing = call()
    for result in (on, off, failing):
        assert result["verdict"] == verdict, result["incomplete_reasons"]
        assert result["incomplete_reasons"] == on["incomplete_reasons"]
        assert result["warnings_grouped"] == on["warnings_grouped"] and result["lowered_checks"] == on["lowered_checks"]
    assert "not_run" in on[own_warnings.KEY] and "not_run" not in off[own_warnings.KEY]
    assert "passive_distance" in failing[own_warnings.KEY]["not_run"]["failed"]


def test_every_read_only_board_tool_is_a_kind_or_named_as_not_run() -> None:
    from boardproof import server
    from boardproof.toolsets.registry import ToolsetRegistry
    from mcp.server.mcpserver import MCPServer

    mcp = MCPServer("t")
    registry = ToolsetRegistry(mcp)
    server._register_all_toolsets(registry)
    for toolset in registry.list_toolsets():
        registry.load_toolset(toolset["name"])
    tools = {t.name: t for t in mcp._tool_manager.list_tools()}
    boards = {n for n, t in tools.items() if t.annotations and t.annotations.read_only_hint
              and not n.startswith(("propose_", "render_")) and any(p.endswith(("pcb_path", "pcb_paths")) for p in t.parameters.get("properties", {}))}
    kinds = {k.tool for k in (*own_warnings.KINDS, *own_checks.FURTHER)} | {own_checks.TIDINESS_TOOL}
    said = set(own_checks.NOT_PART) | set(own_checks.TIDY_TOOLS.values())
    gate = {"pcb_run_drc"}  # the gate runs DRC itself
    assert boards - kinds - said - gate == set(), "a read-only board tool is neither a kind nor in own_checks.NOT_PART"
    assert said <= set(tools) and not said & kinds, sorted(said - set(tools))
    assert {"sch_run_erc", "find_floating_connections"} <= said


def test_a_cancelled_tool_call_ends_the_worker_at_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import anyio

    from boardproof.server import build_server

    pcb = passive.board(tmp_path)
    started = tmp_path / "started"
    _child(monkeypatch, f"import time; open({str(started)!r},'w').close(); time.sleep(600)")
    seen: list[own_checks.Run] = []
    real = verify_board.verify_board

    def slow(path, **kw):  # the gate goes on after the cancel; the worker must not
        _wait_for(started.is_file, "the stand-in did not start")
        _wait_for(lambda: seen[0].child.poll() is not None, "the worker outlived the cancel")
        return real(path, drc=_clean, **kw)

    class Seen(own_checks.Run):
        def __init__(self, *a, **kw) -> None:
            super().__init__(*a, **kw)
            seen.append(self)

    monkeypatch.setattr(own_checks, "Run", Seen)
    monkeypatch.setattr(verify_board, "verify_board", slow)
    [tool] = [t for t in build_server()._tool_manager.list_tools() if t.name == "verify_board"]

    async def cancelled() -> None:
        async with anyio.create_task_group() as group:
            group.start_soon(lambda: tool.fn(str(pcb), "not_applicable", None, parity_reason="board only"))
            await anyio.to_thread.run_sync(_wait_for, started.is_file, "not started")
            group.cancel_scope.cancel()

    anyio.run(cancelled)
    assert seen[0].child.poll() is not None and seen[0].cancelled.is_set()


# --- every guard of the readers and of the raised checks ----------------------------------------------------------------


def _fake_drc(monkeypatch: pytest.MonkeyPatch, *reports: dict) -> None:
    """``kicad-cli`` gives these reports, one per run, the last one again for any further run."""
    from boardproof import kicad_cli

    left = list(reports)

    def run_drc(_pcb, **_kw):
        return {"violations": [], "ignored_checks": [], "kicad_version": "10.0.9", "schematic_parity": [],
                **(left.pop(0) if len(left) > 1 else left[0])}

    monkeypatch.setattr(kicad_cli, "run_drc", run_drc)


def _finding(kind: str, text: str = "x", **more) -> dict:
    return {"type": kind, "severity": "warning", "description": text, "items": [{"description": text, "pos": {"x": 1, "y": 2}}], **more}


@pytest.mark.parametrize(("report", "why"), [
    ({"ignored_checks": [{"key": "missing_courtyard"}]}, "still ignored"),
    ({"kicad_version": "11.0.0"}, "not measured on KiCad"),
    ({"violations": None}, "no list"),
])
def test_a_drc_run_that_proves_nothing_is_not_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report: dict, why: str) -> None:
    _fake_drc(monkeypatch, report)
    row = _ignored(vias.board(tmp_path))["missing_courtyard"]
    assert row["status"] == "not_read" and why in row["reason"] and "count" not in row, row


def test_an_excluded_finding_is_left_out_and_a_capped_kind_says_more(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from boardproof import drc_limits

    _fake_drc(monkeypatch, {"violations": [_finding("missing_courtyard"), _finding("missing_courtyard", severity="exclusion")]})
    monkeypatch.setattr(drc_limits, "truncated_codes", lambda _report: ["footprint_type_mismatch"])
    rows = _ignored(vias.board(tmp_path))
    assert rows["missing_courtyard"]["count"] == 1, rows
    assert rows["footprint_type_mismatch"]["status"] == "partly_read" and "more" in rows["footprint_type_mismatch"]["reason"], rows


def test_only_what_the_raised_tuning_check_adds_is_its_own(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = vias.board(tmp_path)
    _severities(pcb, lambda d: (d["net_settings"]["classes"][0].update(tuning_profile="P"), d.update(
        tuning_profiles={"tuning_profiles_impedance_geometric": [{"profile_name": "P"}]})))
    monkeypatch.setattr(own_checks.rule_files, "problem", lambda *_a, **_k: None)
    old, new = _finding("track_width", "board minimum"), _finding("track_width", "profile")
    _fake_drc(monkeypatch, {"violations": [old]}, {"violations": [old, new, _finding("clearance", "other")]})
    row = _ignored(pcb)["tuning_profile_track_geometries"]
    assert row["count"] == 1 and "profile" in row["places"][0]["where"], row


def test_footprint_filters_without_a_proven_comparison_are_partly_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = vias.board(tmp_path)
    pcb.with_suffix(".kicad_sch").touch()
    monkeypatch.setattr(verify_board, "_parity_doubts", lambda _sheet: ["the sheet was not read"])
    _fake_drc(monkeypatch, {})
    row = _ignored(pcb)["footprint_filters_mismatch"]
    assert row["status"] == "partly_read" and "not proven" in row["reason"] and "count" not in row, row


_PARTLY = {"coverage_complete": False, "coverage_gaps": ["skipped"], "skipped": 1, "checked": 1, "passives_found": 1}
_ROW = {"ic": "U1", "net": "GND", "status": "incomplete", "reasons": ["no fill"]}


@pytest.mark.parametrize(("kind", "module", "answer", "unproven"), [
    ("ground_copper_path", "copper_path_check", {"ics": {"items": [_ROW]}, "capacitors": {"items": []}}, True),
    ("testpoint_distance", "testpoint_distance", {"rows": [{"testpoint": "TP1", "pad": "1", "result": "unknown"}]}, True),
    ("testpoint_distance", "testpoint_distance", {"rows": [], "incomplete_reasons": ["copper not measured"]}, False),
    ("default_class_power_net", "default_class_nets", {"findings": [], "incomplete_reasons": ["a pad without pintype"]}, False),
    ("cut_off_zone_area", "zone_islands", {"areas": []}, False),
])
def test_what_a_check_did_not_read_is_never_a_count_of_zero(monkeypatch: pytest.MonkeyPatch, kind: str, module: str,
                                                            answer: dict, unproven: bool) -> None:
    import importlib

    name = {"ground_copper_path": "check_ground_copper_paths", "testpoint_distance": "check_testpoint_distances",
            "default_class_power_net": "find_default_class_power_nets", "cut_off_zone_area": "find_cut_off_zone_areas"}[kind]
    monkeypatch.setattr(importlib.import_module(f"boardproof.{module}"), name,
                        lambda *_a, **_k: {"status": "incomplete", "summary": _PARTLY, **answer})
    row = _row(kind, Path("b.kicad_pcb"))
    assert row["status"] == "partly_read" and "count" not in row and bool(row.get("unproven")) is unproven, row


def test_an_incomplete_decoupling_row_and_rows_left_out_are_said(monkeypatch: pytest.MonkeyPatch) -> None:
    from boardproof import decoupling_check

    def check(_pcb, *, every):
        every["capacitors"] = {"total": 3, "items": [{"capacitor": "C1", "supply_pad": "1", "net": "+3V3", "status": "incomplete"}]}
        return {"status": "incomplete", "summary": {"coverage_complete": True, "coverage_gaps": [], "checked": 3}}

    monkeypatch.setattr(decoupling_check, "check_decoupling_placement", check)
    row = _row("decoupling_distance", Path("b.kicad_pcb"))
    assert row["status"] == "partly_read" and row["unproven"] and "only 1 of 3 rows" in row["reason"], row


def test_a_tidiness_check_that_read_only_a_part_is_said(monkeypatch: pytest.MonkeyPatch) -> None:
    from boardproof import board_tidiness

    monkeypatch.setattr(board_tidiness, "report_board_tidiness", lambda *_a, **_k: {
        "status": "incomplete", "checks": {"detours": {"status": "incomplete", "count": 0}}, "not_measured": []})
    row = own_checks._tidiness_row([own_checks._tidy_part("detours", Path("b"))], None)
    assert row["status"] == "partly_read" and row["counts"] == {} and "detours" in row["reason"], row


def test_the_sentence_on_vias_counts_only_the_holes_that_take_solder(monkeypatch: pytest.MonkeyPatch) -> None:
    from boardproof import pad_vias

    findings = [{"pad": "U1.9", "side": "front", "kind": "free_via_in_pad"},
                {"pad": "U2.1", "side": "front", "kind": "open_hole_under_paste"},
                {"pad": "U3.1", "side": "front", "kind": "open_hole_under_paste", "accepted_reason": "wanted"}]
    monkeypatch.setattr(pad_vias, "check_vias_in_pads", lambda *_a, **_k: {
        "status": "findings", "summary": {"coverage_complete": True, "coverage_gaps": []}, "findings": findings})
    row = _row("via_in_pad", Path("b.kicad_pcb"))
    assert row["count"] == 2, row
    [sentence] = owner_report._own({own_warnings.KEY: {"kinds": [row]}})
    assert sentence.startswith("1 finding(s)") and "U2.1" in sentence and "U1.9" not in sentence, sentence
    assert owner_report._own({own_warnings.KEY: {"kinds": [{**row, "places": row["places"][1:]}]}}) == []
    partly = {"kind": "via_in_pad", "status": "partly_read", "reason": "r", "tool": "check_vias_in_pads"}
    assert "via in pad (read only in part)" in owner_report._own({own_warnings.KEY: {"kinds": [partly]}})[0]


def test_a_finder_that_tidiness_ran_is_not_named_as_not_run() -> None:
    ran = own_checks.combined({"kinds": []}, [], tidiness=True, tidied=frozenset({"detours"}))["not_run"]["not_part_of_this_tool"]
    assert "find_track_detours" not in ran and {"find_alignment_offsets", "find_track_width_changes"} <= set(ran)


def test_a_list_that_a_check_cut_is_said(monkeypatch: pytest.MonkeyPatch) -> None:
    from boardproof import pad_vias

    monkeypatch.setattr(pad_vias, "check_vias_in_pads", lambda *_a, **_k: {
        "status": "findings", "summary": {"coverage_complete": True, "coverage_gaps": []}, "findings": [], "findings_truncated": True})
    row = _row("via_in_pad", Path("b.kicad_pcb"))
    assert row["status"] == "partly_read" and "only a part" in row["reason"] and "count" not in row, row


def test_a_tidiness_check_that_failed_leaves_its_finder_named_as_not_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    failed = {"tidy": "detours", "gap": "RuntimeError: x"}
    _child(monkeypatch, _says(failed, {"before_tidiness": "done"}, then="pass"))
    pcb = passive.board(tmp_path)
    section = _finish(pcb, {own_warnings.KEY: own_warnings.read(pcb)})
    assert "find_track_detours" in section["not_run"]["not_part_of_this_tool"], section


@pytest.mark.skipif(sys.platform == "win32", reason="needs a symlink")
def test_the_worker_gets_the_folder_the_caller_named(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = passive.board(tmp_path)
    link = tmp_path / "link"
    link.mkdir()
    (link / pcb.name).symlink_to(pcb)  # the gate copies the folder of the path it was given, and so must the worker
    seen = tmp_path / "argv"
    _child(monkeypatch, f"import sys; open({str(seen)!r},'w').write(sys.argv[1])")
    _finish(link / pcb.name, {"kinds": []} | {own_warnings.KEY: {"kinds": []}})
    assert seen.read_text() == str(link / pcb.name)


@pytest.mark.parametrize("status", ["nothing_checked", "not_measured", "incomplete"])
def test_a_tidiness_check_that_judged_nothing_gives_no_count(monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    from boardproof import board_tidiness

    monkeypatch.setattr(board_tidiness, "report_board_tidiness", lambda *_a, **_k: {
        "status": status, "checks": {"detours": {"status": status, "count": 0}}, "not_measured": []})
    part = own_checks._tidy_part("detours", Path("b"))
    row = own_checks._tidiness_row([part], None)
    assert "count" not in part and row["status"] == "partly_read" and row["counts"] == {}, row


def test_an_empty_board_has_no_tidiness_count(tmp_path: Path) -> None:
    pcb = passive.board(tmp_path)
    parts = [own_checks._tidy_part(c, pcb) for c in own_checks.TIDY_HERE]
    assert not [p for p in parts if "count" in p], parts


@pytest.mark.parametrize(("profiles", "status"), [([], "partly_read"), ([{"profile_name": "P"}], "partly_read")])
def test_a_tuning_profile_that_is_not_defined_is_never_without_finding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                       profiles: list, status: str) -> None:
    pcb = vias.board(tmp_path)
    _severities(pcb, lambda d: (d["net_settings"]["classes"].extend(
        [{**d["net_settings"]["classes"][0], "name": n, "tuning_profile": n} for n in ("P", "Q")]),
        d.update(tuning_profiles={"tuning_profiles_impedance_geometric": profiles})))
    monkeypatch.setattr(own_checks.rule_files, "problem", lambda *_a, **_k: None)
    _fake_drc(monkeypatch, {})
    row = _ignored(pcb)["tuning_profile_track_geometries"]
    assert row["status"] == status and "not define" in row["reason"] and "count" not in row, row
    assert "nothing_recognised" not in row


def test_the_workers_group_is_ended_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from boardproof.routers import kicad_placer_tools

    real, killed = kicad_placer_tools._kill_tree, []
    monkeypatch.setattr(kicad_placer_tools, "_kill_tree", lambda child: (killed.append(child.pid), real(child)))
    _child(monkeypatch, "import time; time.sleep(600)")
    with own_checks.Run(passive.board(tmp_path)) as run:
        run.cancel()
    assert len(killed) == 1, killed


def test_a_count_of_a_check_that_measured_only_a_part_is_said_as_partly(monkeypatch: pytest.MonkeyPatch) -> None:
    from boardproof import board_tidiness

    monkeypatch.setattr(board_tidiness, "report_board_tidiness", lambda *_a, **_k: {
        "status": "findings", "checks": {"detours": {"status": "findings", "count": 2}}, "not_measured": [{"check": "detours"}]})
    row = own_checks._tidiness_row([own_checks._tidy_part("detours", Path("b"))], None)
    assert row["counts"] == {"detours": 2} and row["status"] == "partly_read" and "detours" in row["reason"], row


def test_a_capacitor_row_of_the_ground_paths_names_both_parts_with_their_pads(tmp_path: Path) -> None:
    pcb = paths.build(tmp_path, [(105, 95, 119, 105)])  # no copper path from C1's ground pad to U1
    wheres = [p["where"] for p in _row("ground_copper_path", pcb)["places"]]
    assert any(w.startswith("C1 pad 2 to U1 pad 1 on GND: no copper path") for w in wheres), wheres
    assert any(w.startswith("U1 ground pads 1-2 on GND") for w in wheres), wheres


def test_an_unproven_capacitor_row_is_named_by_the_capacitor(monkeypatch: pytest.MonkeyPatch) -> None:
    row = {"capacitor": "C1", "ic": "U1", "net": "GND", "status": "incomplete", "reasons": ["no fill"]}
    monkeypatch.setattr(copper_path_check, "check_ground_copper_paths", lambda *_a, **_k: {
        "status": "findings", "summary": _PARTLY, "ics": {"items": []}, "capacitors": {"items": [row]}})
    assert _row("ground_copper_path", Path("b.kicad_pcb"))["unproven"][0]["where"].startswith("C1 (to U1) on GND")


# --- one short line per kind in the standard answer (issue 854) -----------------------------------------------------------

_ONE_LINE = ("ground_copper_path", "cut_off_zone_area", "default_class_power_net", "testpoint_distance", "passive_distance")


def _section(*rows: dict) -> dict:
    return {"status": "partly_read", "kinds": list(rows), "note": own_warnings.NOTE}


@pytest.mark.parametrize("kind", [k.name for k in own_checks.FURTHER])
def test_the_standard_answer_has_the_places_of_two_kinds_only(tmp_path: Path, kind: str) -> None:
    row = _row(kind, BOARDS[kind][0](tmp_path))
    [short] = own_warnings.shorten(_section(row))["kinds"]
    if kind not in _ONE_LINE:
        assert short["places"] == row["places"][:5]
        return
    assert set(short) <= {"kind", "status", "count", "with_via_room", "without_via_room", "reason", "unproven_count", "tool"}
    assert {k: short[k] for k in ("kind", "status", "count", "tool")} == {k: row[k] for k in ("kind", "status", "count", "tool")}
    assert row["places"], "the complete row keeps its places"


@pytest.mark.parametrize("kind", _ONE_LINE)
def test_a_line_that_was_not_read_whole_never_reads_like_nothing_found(kind: str) -> None:
    partly = {"kind": kind, "status": "partly_read", "unproven": [{"where": "x"}] * 7, "reason": "why", "tool": "t"}
    missing = {"kind": kind, "status": "not_read", "reason": "why", "tool": "t"}
    one, two = own_warnings.shorten(_section(partly, missing))["kinds"]
    assert one == {"kind": kind, "status": "partly_read", "unproven_count": 7, "reason": "why", "tool": "t"}
    assert two == missing


def test_areas_without_room_for_a_via_are_counted_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    def area(via: dict | None, why: str | None = None) -> dict:
        return {"net": "GND", "layer": "F.Cu", "centre": [1, 2], "area_mm2": 3.0, "proposed_via": via,
                **({"reason": why} if why else {})}

    areas = [area({"x": 1}), area(None, zone_islands.CROWDED), area(None, zone_islands.NO_ROOM), area(None, zone_islands.NO_ROOM)]
    monkeypatch.setattr(zone_islands, "find_cut_off_zone_areas", lambda *_a, **_k: {
        "status": "findings", "summary": {"coverage_complete": True, "coverage_gaps": []}, "areas": areas})
    row = _row("cut_off_zone_area", Path("b.kicad_pcb"))
    [short] = own_warnings.shorten(_section(row))["kinds"]
    assert (short["count"], short["with_via_room"], short["without_via_room"]) == (4, 2, 2), short
    assert [p["via_room"] for p in row["places"]] == [True, True, False, False]


def test_the_answer_says_how_many_places_it_left_out_and_detail_shows_them(tmp_path: Path) -> None:
    row = _row("passive_distance", BOARDS["passive_distance"][0](tmp_path))
    result = {"verdict": "PASS", "warnings": [], "runs": 1, own_warnings.KEY: _section(row)}
    short = verify_board.tool_answer(result, {}, detail=False, project=tmp_path)
    assert "places" not in short[own_warnings.KEY]["kinds"][0]
    assert short["truncated"][f"{own_warnings.KEY}.kinds[].places"] == {"count": row["count"], "shown": 0}
    assert Path(short["full_lists"]["path"]).is_file()
    full = verify_board.tool_answer(result, {}, detail=True, project=tmp_path)
    assert full[own_warnings.KEY]["kinds"][0]["places"] == row["places"] and "truncated" not in full


def test_the_size_guard_leaves_every_kind_its_line(tmp_path: Path) -> None:
    rows = [{"kind": k, "status": "read", "count": 40, "places": [{"where": "x" * 60}] * 40, "tool": "t"}
            for k in [*_ONE_LINE, "via_in_pad", "decoupling_distance", "duplicate_track"]]
    many = [{"net": f"N{n}", "items": ["pad " + "y" * 1900] * 3} for n in range(200)]
    result = {"verdict": "FAIL", "warnings": [], "runs": 1, "unconnected": many, own_warnings.KEY: _section(*rows)}
    out = verify_board.tool_answer(result, {}, detail=False, project=tmp_path)
    assert output_detail.size(out) <= output_detail.ANSWER_LIMIT and len(out["unconnected"]) < len(rows)  # the guard cut lists this short
    shown = out[own_warnings.KEY]["kinds"]
    assert [(r["kind"], r["count"]) for r in shown] == [(r["kind"], 40) for r in rows]
    assert f"{own_warnings.KEY}.kinds" not in out["truncated"]


def test_the_places_of_the_warnings_go_before_a_list_of_the_verdict_gets_shorter(tmp_path: Path) -> None:
    rows = [{"kind": f"kind_{n}", "status": "read", "count": 9, "places": [{"where": "x" * 900}] * 9, "tool": "t"} for n in range(12)]
    many = [{"net": f"N{n}", "items": ["pad " + "y" * 1500]} for n in range(200)]
    base = {"verdict": "FAIL", "warnings": [], "runs": 1, "violations": many}
    without = verify_board.tool_answer(base, {}, detail=False, project=tmp_path)
    out = verify_board.tool_answer(base | {own_warnings.KEY: _section(*rows)}, {}, detail=False, project=tmp_path)
    assert output_detail.size(out) <= output_detail.ANSWER_LIMIT
    assert len(out["violations"]) == len(without["violations"]) > 0
    assert [r["kind"] for r in out[own_warnings.KEY]["kinds"]] == [r["kind"] for r in rows]


def _crowded(violations: int, kinds: tuple = (*_ONE_LINE, "via_in_pad", "decoupling_distance", *"abcdefgh")) -> dict:
    """A result whose answer is over the limit: the sizes at which a review found places lost without a word (issue 854)."""
    rows = [{"kind": k, "status": "read", "count": 9, "places": [{"where": "x" * 100}] * 9, "tool": f"tool_{k}"} for k in kinds]
    many = [{"net": f"N{n}", "items": ["pad " + "y" * 650]} for n in range(violations)]
    return {"verdict": "FAIL", "warnings": [], "runs": 1, "violations": many, own_warnings.KEY: _section(*rows)}


@pytest.mark.parametrize("detail", [False, True])
@pytest.mark.parametrize("violations", [40, 44, 400])
def test_places_give_way_before_a_list_of_the_verdict_and_every_row_says_so(tmp_path: Path, detail: bool,
                                                                          violations: int) -> None:
    result = _crowded(violations)
    out = verify_board.tool_answer(result, {}, detail=detail, project=tmp_path)
    alone = verify_board.tool_answer({k: v for k, v in result.items() if k != own_warnings.KEY}, {}, detail=detail,
                                     project=tmp_path)
    assert output_detail.size(out) <= output_detail.ANSWER_LIMIT
    assert len(out["violations"]) >= min(len(alone["violations"]), 20)
    shown = out[own_warnings.KEY]["kinds"]
    assert [r["kind"] for r in shown] == [r["kind"] for r in result[own_warnings.KEY]["kinds"]]
    for row in shown:
        assert len(row.get("places", [])) + row.get("places_left_out", 0) == 9, row
        assert row.get("places") != [] and (row.get("places_in") == "full_lists.path") is bool(row.get("places_left_out")), row


def test_without_a_file_a_row_names_the_tool_that_shows_its_places(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(output_detail.ENV_VAR, "relative")
    out = verify_board.tool_answer(_crowded(400), {}, detail=False, project=tmp_path)
    assert [r["places_in"] for r in out[own_warnings.KEY]["kinds"]] == [r["tool"] for r in out[own_warnings.KEY]["kinds"]]


def test_an_answer_that_fits_shows_the_places_of_via_in_pad_and_decoupling(tmp_path: Path) -> None:
    out = verify_board.tool_answer(_crowded(3), {}, detail=False, project=tmp_path)
    rows = {r["kind"]: r for r in out[own_warnings.KEY]["kinds"]}
    for kind in ("via_in_pad", "decoupling_distance"):
        assert len(rows[kind]["places"]) == 5 and rows[kind]["places_left_out"] == 4, rows[kind]
    assert "places" not in rows["passive_distance"] and rows["passive_distance"]["places_left_out"] == 9


def test_dropping_places_alone_is_enough_where_it_is_enough(tmp_path: Path) -> None:
    """Sixty violations fit once the places are gone: none of them is cut to make room for a place."""
    rows = [{"kind": f"kind_{n}", "status": "read", "count": 9, "places": [{"where": "x" * 100}] * 9, "tool": "t"} for n in range(14)]
    many = [{"net": f"N{n}", "items": ["pad " + "y" * 500]} for n in range(60)]
    result = {"verdict": "FAIL", "warnings": [], "runs": 1, "violations": many, own_warnings.KEY: _section(*rows)}
    out = verify_board.tool_answer(result, {}, detail=False, project=tmp_path)
    assert output_detail.size(out) <= output_detail.ANSWER_LIMIT and len(out["violations"]) == 60, len(out["violations"])
