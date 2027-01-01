"""The router gets the clearance KiCad applies to each net (issue 659).

``--clearance`` is one value for every net the router puts in ``Default`` and a floor for each pair, so the board minimum
there lost a larger Default. KRT reads the other classes itself, but not one given by a regular expression, and of a list
only the first that is not ``Default``. The three tools now hand it every net's clearance as this project resolves it. The rung
backend does not: that changes the scored command line (issue 665).

Board: ``simple_led`` with a minimum of 0.1 mm and two GND pads 1.0 mm apart on the direct way of LED_ANODE, so a track
through the gap keeps 0.375 mm at most; as a wall, the gap is the only way.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import board_rules, kicad_cli, pour_step, rung_backends, via_reduction, write_layer
from boardproof import verify_board as gate
from boardproof.routers import kicad_routing_tools as krt
from boardproof.toolsets import routing
from tests._fixture_copy import copy_files
from tests.test_track_jogs import board as led_board
from tests.test_track_jogs import seg, via
from tests.test_verify_board_project_form import _set

REPO = Path(__file__).parent.parent
NETS = ("VCC", "LED_ANODE", "GND")
PARITY = {"parity": "not_applicable", "parity_reason": "fixture"}
DETOUR = (seg(149.5, 85.5, 149.5, 81, net=2), via(149.5, 81, net=2), seg(149.5, 81, 157.27, 81, layer="B.Cu", net=2),
          via(157.27, 81, net=2), seg(157.27, 81, 157.27, 87.5, net=2))


def _part(number: int, x: float, y: float, *pads: tuple) -> str:
    text = " ".join(f'(pad "{i}" smd rect (at {px} {py}) (size {w} {h}) (layers "{side}.Cu") (net {net}))'
                    for i, (px, py, w, h, side, net) in enumerate(pads, 1))
    return (f'(footprint "t:W{number}" (layer "F.Cu") (uuid "00000000-0000-4000-9000-{number:012d}")'
            f' (at {x} {y}) (fp_text reference "W{number}" (at 0 0) (layer "F.Fab")'
            f' (effects (font (size 1 1) (thickness 0.15)))) {text})')


GAP = _part(1, 152, 86.5, (0, -2, 1, 3, "F", '3 "GND"'), (0, 2, 1, 3, "F", '3 "GND"'))
WALL = _part(1, 152, 86.5, *((0, y, 1, h, side, '3 "GND"') for side in "FB" for y, h in ((-4.5, 8), (5.5, 10))))
SLOT = _part(2, 145, 92, (0, 0, 0.4, 0.4, "F", '3 "GND"'), (-1.35, 0, 1, 3, "F", '1 "VCC"'), (1.35, 0, 1, 3, "F", '1 "VCC"'))
# Default, the other classes (clearance, priority), who is in them, what each net then has
CASES: dict[str, tuple[float, dict, dict, tuple]] = {
    "Default": (0.6, {}, {}, (0.6, 0.6, 0.6)),
    "a regular expression": (0.2, {"Wide": (0.6, 1)}, {"netclass_patterns": [{"netclass": "Wide", "pattern": "(GND|XYZ)"}]},
                             (0.2, 0.2, 0.6)),
    "the second of a list": (0.2, {"Wide": (0.6, 0), "Low": (0.2, 1)}, {"netclass_assignments": {"GND": ["Low", "Wide"]}},
                             (0.2, 0.2, 0.6)),
    "finer than Default": (0.6, {"Fine": (0.1, 1)},
                           {"netclass_patterns": [{"netclass": "Fine", "pattern": n} for n in NETS]}, (0.1, 0.1, 0.1)),
    "finer beside Default": (0.2, {"Fine": (0.1, 1)}, {"netclass_patterns": [{"netclass": "Fine", "pattern": "A*"}]},
                             (0.2, 0.2, 0.2)),
}


def _board(tmp_path: Path, case: str, *nodes: str, minimum: float = 0.1) -> Path:
    default, others, members, _ = CASES[case]
    pcb = led_board(tmp_path, *nodes)
    [own] = json.loads(pcb.with_suffix(".kicad_pro").read_text(encoding="utf-8"))["net_settings"]["classes"]
    _set(pcb, "net_settings.classes", [{**own, "clearance": default}, *(
        {**own, "name": name, "clearance": mm, "priority": rank} for name, (mm, rank) in others.items())])
    for key, value in members.items():
        _set(pcb, f"net_settings.{key}", value)
    _set(pcb, "board.design_settings.rules.min_clearance", minimum)
    return pcb


def _propose_route(pcb: Path, **options: Any) -> dict:
    server = MCPServer("routing")
    routing.build(server)
    return server._tool_manager.get_tool("propose_route_with_retry").fn(
        str(pcb), backend="kicad_routing_tools", timeout_seconds=90, **{"max_attempts": 1, **options})


def _reduce_vias(pcb: Path) -> dict:
    return via_reduction.propose_via_reduction(pcb, ["LED_ANODE"], baseline=gate.snapshot_rules(pcb), **PARITY)


def _pour(pcb: Path) -> dict:
    out = pcb.parent.parent / "poured"
    token = pour_step.propose_pour_step(pcb, pours={"GND": "B.Cu"}, output_dir=out)["revision_token"]
    return pour_step.confirm_pour_step(pcb, token, baseline=gate.snapshot_rules(pcb), timeout=90, **PARITY)


def _spied(monkeypatch: pytest.MonkeyPatch, keep: Path) -> dict[str, Any]:
    """The real router; its --clearance and --net-clearances, and in ``keep`` its board with the project beside it."""
    seen: dict[str, Any] = {}
    real = krt.run_router_script

    def run(script: str, args: list[str], **kwargs: Any) -> dict:
        nets = Path(args[args.index("--net-clearances") + 1]) if "--net-clearances" in args else None
        seen["given"] = (args[args.index("--clearance") + 1], nets and json.loads(nets.read_text(encoding="utf-8")))
        result = real(script, args, **kwargs)
        keep.mkdir()
        copy_files(Path(kwargs["output_pcb"]).parent, keep, "*.kicad_p*", shutil.copy)
        return result

    monkeypatch.setattr(krt, "run_router_script", run)
    return seen


def _drc(pcb: Path) -> tuple[list[str], int]:
    report = kicad_cli.run_drc(pcb)
    return [v["description"] for v in report["violations"] if v["type"] == "clearance"], len(report["unconnected_items"])


@pytest.mark.parametrize("case", CASES)
def test_each_net_has_the_clearance_of_its_class(tmp_path: Path, case: str) -> None:
    assert krt.net_clearances(_board(tmp_path, case)) == dict(zip(NETS, CASES[case][3], strict=True))


# Every case reaches the router as the same kind of file, so few are routed for real: each tool once, the route also for
# the finer class, which needs --clearance at the minimum. All twelve were measured once (issue 659).
@pytest.mark.needs_krt
@pytest.mark.parametrize(("case", "node"), [("a regular expression", GAP), ("finer than Default", WALL)])
def test_the_route_keeps_each_class_and_finds_the_way_a_finer_class_allows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, node: str
) -> None:
    pcb = _board(tmp_path, case, node)
    seen = _spied(monkeypatch, tmp_path / "kept")
    result = _propose_route(pcb)
    assert result["status"] == "pending_confirmation", result
    assert seen["given"] == ("0.1", dict(zip(NETS, CASES[case][3], strict=True)))
    assert _drc(tmp_path / "kept" / pcb.name) == ([], 0)


def _finer_rows(tmp_path: Path) -> Path:
    """Two rows of eight pads in reversed order: nets of a 0.1 mm class beside nets of a Default of 0.2 mm."""
    pcb = _board(tmp_path, "finer beside Default")
    root = write_layer.load(pcb)
    last = max(i for i, node in enumerate(root.children) if not node.is_atom and node.name == "net")
    for i in range(8):
        root.children.insert(last + 1 + i, parse_string(f'(net {4 + i} "A{i}")'))
    for number, y, order in ((1, 90.5, range(8)), (2, 95.5, range(7, -1, -1))):
        pads = [((x - 3.5) * 0.5, 0, 0.25, 1, "F", f'{4 + i} "A{i}"') for x, i in enumerate(order)]
        root.append(parse_string(_part(number, 148, y, *pads)))
    write_layer.save(root, pcb)
    return pcb


@pytest.mark.needs_krt
def test_a_net_of_a_finer_class_beside_default_nets_is_not_left_open(tmp_path: Path) -> None:
    """KRT prices every obstacle of a call at the widest clearance handed over for a net it routes."""
    result = _propose_route(_finer_rows(tmp_path))
    first, second = result["attempts"]
    assert (first["score"]["unconnected"], second["score"]["unconnected"]) == (1, 0), result
    assert result["best_attempt"] == 2 and second["label"] == "baseline_without_net_clearances"
    assert (first["clearance_errors"], second["clearance_errors"]) == (0, 0)


@pytest.mark.needs_krt
def test_a_rerun_with_more_clearance_errors_is_not_taken(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real, runs = routing._drc_summary, []

    def drc(pcb: Path) -> dict:
        runs.append(pcb)
        extra = [{"type": "clearance", "description": "test"}] if len(runs) == 2 else []
        report = real(pcb)
        return {**report, "violations": report["violations"] + extra}

    monkeypatch.setattr(routing, "_drc_summary", drc)
    result = _propose_route(_finer_rows(tmp_path))
    assert result["best_attempt"] == 1 and result["attempts"][1]["not_eligible"], result


@pytest.mark.parametrize(("outcomes", "best", "not_eligible"), [
    # (clearance errors, other violations, open nets) per run, None: the router failed, "drc": the DRC failed
    pytest.param([(0, 0, 1), (1, 0, 0), (1, 0, 1), (1, 0, 0)], 1, [2, 4], id="measured against every earlier attempt"),
    pytest.param([(0, 0, 1), None, (0, 0, 0)], 3, [], id="a failed rerun does not end the retries"),
    pytest.param([(0, 0, 1), None, (0, 0, 1), (0, 0, 0)], 4, [], id="a rerun after a failed one is measured"),
    pytest.param([(0, 0, 1), "drc", (0, 0, 0)], 3, [], id="a rerun that cannot be graded does not end the retries"),
    pytest.param([(0, 0, 1), (0, 1, 0)], 2, [], id="nothing open after the rerun, so no further plan"),
])
def test_which_attempts_follow_a_rerun_and_which_one_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcomes: list, best: int, not_eligible: list[int]
) -> None:
    left = list(outcomes)

    def run(*_args: Any, **_kwargs: Any) -> dict:
        if left[0] is None:
            left.pop(0)
            raise krt.KicadRoutingToolsError("not run")
        return {"exit_code": 0, "elapsed_s": 0, "log": {}}

    def drc(_pcb: Path) -> dict:
        outcome = left.pop(0)
        if outcome == "drc":
            raise RuntimeError("no report")
        errors, others, unconnected = outcome
        violations = [{"type": "clearance"}] * errors + [{"type": "silk_overlap"}] * others
        return {"violations": violations, "violation_count": len(violations), "unconnected_count": unconnected, "short_count": 0}

    monkeypatch.setattr(krt, "check_availability", lambda: {"status": "complete"})
    monkeypatch.setattr(krt, "run_kicad_routing_tools", run)
    monkeypatch.setattr(krt, "route_delta", lambda *_a: {
        "trace_specs": [], "via_specs": [], "removed_segment_count": 0, "removed_via_count": 0})
    monkeypatch.setattr(routing, "lost_copper", lambda *_a: [])  # the stub router writes no routed copy
    monkeypatch.setattr(routing, "_drc_summary", drc)
    monkeypatch.setattr(routing, "_diagnose_krt_routing", lambda summary, *_a: {"categories": [
        {"category": "unrouted_net", "routing_adjustable": True}] if summary["unconnected_count"] else []})
    result = _propose_route(_finer_rows(tmp_path), max_attempts=3)
    assert (len(result["attempts"]), left) == (len(outcomes), []), result
    assert result["best_attempt"] == best
    assert [a["attempt"] for a in result["attempts"] if "not_eligible" in a] == not_eligible


@pytest.mark.needs_krt
def test_the_via_reduction_keeps_the_default_class(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _board(tmp_path, "Default", GAP, *DETOUR)
    seen = _spied(monkeypatch, tmp_path / "kept")
    result = _reduce_vias(pcb)
    assert [(n["status"], n["vias_after"]) for n in result["nets"]] == [("kept", 0)], result
    assert seen["given"] == ("0.1", dict.fromkeys(NETS, 0.6))
    assert _drc(tmp_path / "kept" / pcb.name)[0] == []


@pytest.mark.needs_krt
def test_the_pour_keeps_the_default_class(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _board(tmp_path, "Default", SLOT)
    seen = _spied(monkeypatch, tmp_path / "kept")
    result = _pour(pcb)
    assert result["status"] == "poured", result
    assert seen["given"] == ("0.1", dict.fromkeys(NETS, 0.6))
    assert _drc(tmp_path / "kept" / pcb.name)[0] == []


@pytest.mark.parametrize("call", [_propose_route, _reduce_vias, _pour])
def test_a_net_without_a_known_clearance_is_named_and_the_router_does_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, call: Any
) -> None:
    pcb = _board(tmp_path, "Default", GAP, *DETOUR)
    monkeypatch.setattr(krt, "check_availability", lambda: {"status": "complete"})
    monkeypatch.setattr(krt, "run_router_script", lambda *_a, **_k: pytest.fail("the router ran"))
    real = board_rules._net_value
    monkeypatch.setattr(board_rules, "_net_value", lambda data, net, key: (
        (None, None) if (net, key) == ("LED_ANODE", "clearance") else real(data, net, key)))
    result = call(pcb)
    assert result["status"] == "incomplete" and "'LED_ANODE'" in result["reason"], result


@pytest.mark.needs_krt
def test_the_fab_escalation_may_still_go_below_the_default_class(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list = []

    def stop(_script: str, args: list[str], **_kwargs: Any) -> dict:
        seen.append(args)
        raise krt.KicadRoutingToolsError("not run")

    monkeypatch.setattr(krt, "run_router_script", stop)
    result = _propose_route(_board(tmp_path, "Default", GAP), escalation="fab")
    assert len(seen) == 1 and "--net-clearances" not in seen[0], result


def test_a_pattern_that_cannot_be_resolved_is_refused_with_the_net(tmp_path: Path) -> None:
    pcb = _board(tmp_path, "Default")
    _set(pcb, "net_settings.netclass_patterns", [{"netclass": "Default", "pattern": "(?<=x)GND"}])
    with pytest.raises(krt.KicadRoutingToolsError, match="the clearance of net '(VCC|LED_ANODE|GND)' is not known"):
        krt.net_clearances(pcb)


def test_a_project_kicad_does_not_apply_as_written_is_refused(tmp_path: Path) -> None:
    pcb = _board(tmp_path, "Default")
    _set(pcb, "net_settings.classes.0.clearance", "0.6")
    with pytest.raises(krt.KicadRoutingToolsError, match="the net clearances are not known"):
        krt.net_clearances(pcb)


def test_without_a_project_there_is_nothing_to_hand_over(tmp_path: Path) -> None:
    pcb = tmp_path / "alone.kicad_pcb"
    write_layer.save(write_layer.load(led_board(tmp_path)), pcb)
    assert krt.net_clearances(pcb) is None


@pytest.mark.needs_krt
@pytest.mark.parametrize(("pcb", "expected"), [
    # rung 1: the pinned board itself
    ("evals/rung1/layout_run/07_poured/rung1_usbc_attiny1616.kicad_pcb",
     ("route.py IN OUT --nets * --escalation board --no-fix-drc-settings --strict-sizes --clearance 0.127"
      " --fab-overrides FLOORS --json-out SUMMARY --layers F.Cu B.Cu --layer-costs 1 4 --via-size 0.6 --via-drill 0.3",
      ["clearance = 0.127", "track_width = 0.127", "via_diameter = 0.45", "via_drill = 0.2"])),
    # rung 2: a stand-in with the classes, minimums and nets of the pinned board, which is staged from KiCad's demo
    ("tests/fixtures/uw/r2krt/in/pic_programmer.kicad_pcb",
     ("route.py IN OUT --nets * --escalation board --no-fix-drc-settings --strict-sizes --clearance 0.28"
      " --fab-overrides FLOORS --json-out SUMMARY --via-size 1.6 --via-drill 0.6",
      ["clearance = 0.28", "track_width = 0.25", "via_diameter = 0.9", "via_drill = 0.5", "hole_to_hole = 0.25",
       "annular = 0.05", "board_edge = 0.01"])),
])
def test_the_rung_backend_hands_over_the_command_line_of_protocol_10(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pcb: str, expected: tuple
) -> None:
    """Any difference changes what a scored attempt runs with: that is a protocol change (docs/TESTING.md, issue 665)."""
    seen: list = []

    def stop(script: str, args: list[str], **_kwargs: Any) -> dict:
        floors = Path(args[args.index("--fab-overrides") + 1]).read_text(encoding="utf-8").splitlines()
        paths = {args[0]: "IN", args[1]: "OUT", args[args.index("--fab-overrides") + 1]: "FLOORS",
                 args[args.index("--json-out") + 1]: "SUMMARY"}
        seen.append((" ".join([script, *(paths.get(a, a) for a in args)]), [f for f in floors if not f.startswith("#")]))
        raise krt.KicadRoutingToolsError("not run")

    monkeypatch.setattr(krt, "run_router_script", stop)
    rung_backends.krt_backend()(REPO / pcb, {"escalation": "board"}, 90, tmp_path / "log")
    assert seen == [expected]
