"""Via reduction with KRT (src/boardproof/via_reduction.py; GitHub issue 414).

Fixture: the ``simple_led`` board (nets VCC 1, LED_ANODE 2, GND 3) with VCC routed from J1.1 (141, 86.23) to R1.1
(147.5, 85.5) through two vias, and a GND track. The router and kicad-cli are stubbed; the stub router replaces the VCC
copper through the write layer, as KRT's output would.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import verify_board as gate
from boardproof import via_reduction, write_layer
from boardproof.placement_anchor import is_locked
from boardproof.raw_geometry import net_name, net_table
from boardproof.routers import kicad_routing_tools as krt
from tests.test_track_jogs import board, seg, via

GND_TRACK = seg(141, 88.77, 141, 95, net=3)


def _board(tmp_path: Path) -> Path:
    return board(
        tmp_path,
        seg(141, 86.23, 143, 80), via(143, 80), seg(143, 80, 146, 80, layer="B.Cu"), via(146, 80),
        seg(146, 80, 147.5, 85.5), GND_TRACK,
    )


def _drc(pcb, **kwargs):
    return {"violations": [], "schematic_parity": [], "unconnected_items": [], "ignored_checks": []}


def _router(new_vcc: list[str], *, also=None, seen=None):
    def run(trial, routed, *, net, via_cost, **kwargs):
        root = write_layer.load(trial)
        table = net_table(root)
        if seen is not None:
            seen.append({n.name: is_locked(n) for n in root.children if not n.is_atom and n.name in ("segment", "via")
                         and net_name(n, table) != net})
        root.children[:] = [c for c in root.children if c.is_atom or c.name not in ("segment", "via")
                            or net_name(c, table) != net]
        for text in new_vcc:
            root.append(parse_string(text))
        if also:
            also(root)
        Path(routed).parent.mkdir(parents=True, exist_ok=True)
        write_layer.save(root, routed)
        return {"exit_code": 0, "strict_sizes_violated": False}

    return run


def _propose(pcb: Path, router, **kw) -> dict:
    return via_reduction.propose_via_reduction(pcb, kw.pop("nets", ["VCC"]), parity="not_applicable",
                                               parity_reason="fixture",
                                               baseline=gate.snapshot_rules(pcb, drc=_drc), router=router, drc=_drc, **kw)


def _copper(pcb: Path, net: str) -> list[str]:
    root = write_layer.load(pcb)
    table = net_table(root)
    return sorted(write_layer.serialise(n, compact=True) for n in root.children
                  if not n.is_atom and n.name in ("segment", "via") and net_name(n, table) == net)


def test_a_net_with_fewer_vias_is_kept_and_confirmed_other_nets_untouched(tmp_path):
    pcb = _board(tmp_path)
    gnd_before = _copper(pcb, "GND")
    seen: list = []
    result = _propose(pcb, _router([seg(141, 86.23, 147.5, 85.5)], seen=seen), nets=["VCC", "GND", "NOPE"])
    assert result["status"] == "proposed", result
    by_net = {r["net"]: r for r in result["nets"]}
    assert by_net["VCC"] == {"net": "VCC", "vias_before": 2, "vias_after": 0, "narrower_than_required": [], "status": "kept"}
    assert by_net["GND"]["status"] == "skipped" and "no via" in by_net["GND"]["reason"]
    assert by_net["NOPE"]["status"] == "skipped"
    assert result["vias_removed"] == 2
    assert seen == [{"segment": True}]  # the GND track was locked for the run
    confirmed = via_reduction.confirm_via_reduction(pcb, result["revision_token"])
    assert confirmed["status"] == "reduced", confirmed
    out = Path(confirmed["output_pcb"])
    assert _copper(out, "GND") == gnd_before and not any("locked" in t for t in _copper(out, "GND"))
    assert len(_copper(out, "VCC")) == 1
    assert _copper(pcb, "GND") == gnd_before and len(_copper(pcb, "VCC")) == 5  # source untouched


def test_a_router_that_changes_another_nets_copper_refuses_the_proposal(tmp_path):
    pcb = _board(tmp_path)

    def move_gnd(root):
        table = net_table(root)
        gnd = next(n for n in root.children if not n.is_atom and n.name == "segment" and net_name(n, table) == "GND")
        write_layer.set_number(gnd.find("end"), 1, 96)

    result = _propose(pcb, _router([seg(141, 86.23, 147.5, 85.5)], also=move_gnd))
    assert result["status"] == "blocked" and "other nets" in result["reason"], result


def test_a_reroute_with_as_many_vias_is_rejected(tmp_path):
    pcb = _board(tmp_path)
    new = [seg(141, 86.23, 143, 81), via(143, 81), seg(143, 81, 146, 81, layer="B.Cu"), via(146, 81), seg(146, 81, 147.5, 85.5)]
    result = _propose(pcb, _router(new))
    assert result["status"] == "nothing_to_do"
    assert result["nets"][0]["status"] == "rejected" and "did not drop" in result["nets"][0]["reason"]


def test_a_reroute_that_shorts_is_rejected(tmp_path):
    pcb = _board(tmp_path)
    result = _propose(pcb, _router([seg(141, 86.23, 141, 90), seg(141, 90, 147.5, 85.5)]))  # crosses GND J1.2
    assert result["nets"][0]["status"] == "rejected" and "find_copper_shorts" in result["nets"][0]["reason"], result


def test_a_reroute_that_opens_the_net_is_rejected_by_verify_board(tmp_path, monkeypatch):
    pcb = _board(tmp_path)
    grades = iter([{"verdict": "PASS", "unconnected": [], "violations": [], "incomplete_reasons": []},
                   {"verdict": "FAIL", "unconnected": [{"net": "VCC", "items": []}], "violations": [], "incomplete_reasons": []}])
    monkeypatch.setattr(via_reduction, "_grade", lambda pcb, args: next(grades))
    result = _propose(pcb, _router([seg(141, 86.23, 143, 86)]))
    assert result["nets"][0]["status"] == "rejected" and "unconnected items on net VCC: 0 -> 1" in result["nets"][0]["reason"]


def test_a_size_below_the_requested_one_is_rejected(tmp_path):
    pcb = _board(tmp_path)
    inner = _router([seg(141, 86.23, 147.5, 85.5)])
    result = _propose(pcb, lambda *a, **k: {**inner(*a, **k), "strict_sizes_violated": True})
    assert result["nets"][0]["status"] == "rejected"


def test_bad_net_lists_are_refused():
    for nets in ([], ["V*"], ["-x"], ["A", "A"], "VCC"):
        assert via_reduction._check_nets(nets), nets


def test_confirm_self_check_fires_on_a_corrupted_write(tmp_path, monkeypatch):
    pcb = _board(tmp_path)
    result = _propose(pcb, _router([seg(141, 86.23, 147.5, 85.5)]))
    real = via_reduction._replace_net_copper

    def corrupt(target, texts):
        real(target, {**texts, "GND": []})  # also drops the GND track

    monkeypatch.setattr(via_reduction, "_replace_net_copper", corrupt)
    confirmed = via_reduction.confirm_via_reduction(pcb, result["revision_token"])
    assert confirmed["ok"] is False and confirmed["code"] == "write_not_verified", confirmed
    assert not Path(result["output_pcb"]).exists()


def test_force_reroute_is_emitted_only_by_the_via_reduction_path_with_rips_pinned_off(monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="denied"):
        krt.build_route_args("i", "o", advanced_flags={"--force-reroute": True})
    args = krt.via_reduction_args("i", "o", net="VCC", via_cost=300)
    assert args[args.index("--nets") + 1] == "VCC" and args[-3:] == ["--force-reroute", "--via-cost", "300"]
    with pytest.raises(ValueError):
        krt.via_reduction_args("i", "o", net="V*", via_cost=300)
    captured = {}

    def fake(script, args, **kw):
        captured.update(kw)
        return {"exit_code": 0, "stdout_text": ""}

    monkeypatch.setattr(krt, "run_router_script", fake)
    monkeypatch.setattr(krt, "load_cli_snapshot", lambda: {})
    krt.run_via_reduction(tmp_path / "i.kicad_pcb", tmp_path / "o.kicad_pcb", net="VCC", via_cost=300)
    assert captured["env_overrides"] == {"KICAD_RIP_PREEXISTING": "0", "KICAD_FINALIZE_RIP": "0"}
    pinned = krt.SNAPSHOT_PATH.read_text(encoding="utf-8")
    assert '"--force-reroute"' in pinned and '"--via-cost"' in pinned


def test_env_overrides_win_over_the_callers_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("KICAD_RIP_PREEXISTING", "1")
    seen = {}

    class Proc:
        def __init__(self, args, env=None, **kw):
            seen.update(env)
            self.returncode = 0

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(krt, "find_kicad_routing_tools", lambda: tmp_path)
    monkeypatch.setattr(krt, "find_kicad_routing_tools_python", lambda: tmp_path / "python")
    monkeypatch.setattr(krt.subprocess, "Popen", Proc)
    try:
        krt.run_router_script("route.py", [], output_pcb=tmp_path / "o.kicad_pcb", original_pcb=tmp_path / "i.kicad_pcb",
                              env_overrides=krt.VIA_REDUCTION_ENV)
    except Exception:  # noqa: BLE001 - no output file is written; only the environment matters here
        pass
    assert seen["KICAD_RIP_PREEXISTING"] == "0" and seen["KICAD_FINALIZE_RIP"] == "0"


@pytest.mark.parametrize("status", ["incomplete", "nothing_checked", "findings"])
def test_a_short_check_that_is_not_none_found_rejects_the_net(tmp_path, monkeypatch, status):
    pcb = _board(tmp_path)
    monkeypatch.setattr(via_reduction.copper_shorts, "find_copper_shorts", lambda *a, **k: {"status": status})
    result = _propose(pcb, _router([seg(141, 86.23, 147.5, 85.5)]))
    assert result["status"] == "nothing_to_do", result
    assert result["nets"][0]["status"] == "rejected" and status in result["nets"][0]["reason"]


def _grades(monkeypatch, *grades):
    it = iter(grades)
    monkeypatch.setattr(via_reduction, "_grade", lambda pcb, args: next(it))


def _g(verdict="PASS", unconnected=(), violations=(), incomplete=(), diffs=()):
    return {"verdict": verdict, "unconnected": list(unconnected), "violations": list(violations),
            "incomplete_reasons": list(incomplete), "net_differences": list(diffs)}


def test_an_incomplete_candidate_grade_rejects_the_net(tmp_path, monkeypatch):
    pcb = _board(tmp_path)
    _grades(monkeypatch, _g(), _g("INCOMPLETE", incomplete=["kicad-cli timed out"]))
    result = _propose(pcb, _router([seg(141, 86.23, 147.5, 85.5)]))
    assert result["nets"][0]["status"] == "rejected" and "incomplete" in result["nets"][0]["reason"], result


def test_an_incomplete_baseline_blocks_the_proposal(tmp_path, monkeypatch):
    pcb = _board(tmp_path)
    _grades(monkeypatch, _g("INCOMPLETE", incomplete=["kicad-cli timed out"]))
    result = _propose(pcb, _router([seg(141, 86.23, 147.5, 85.5)]))
    assert result["status"] == "blocked" and "incomplete" in result["reason"], result


def test_a_new_net_difference_rejects_the_net(tmp_path, monkeypatch):
    pcb = _board(tmp_path)
    diff = {"uuid": "x", "file_net": "VCC", "kicad_net": "GND"}
    _grades(monkeypatch, _g(), _g("FAIL", diffs=[diff]))
    result = _propose(pcb, _router([seg(141, 86.23, 147.5, 85.5)]))
    assert result["nets"][0]["status"] == "rejected" and "net difference" in result["nets"][0]["reason"], result


def _violation(x):
    return {"type": "clearance", "items": [{"description": "Track [VCC] on F.Cu", "pos": {"x": x, "y": 1.0}}]}


def test_a_new_violation_is_worse_even_when_one_of_its_type_vanished(tmp_path, monkeypatch):
    pcb = _board(tmp_path)
    _grades(monkeypatch, _g("FAIL", violations=[_violation(1.0)]), _g("FAIL", violations=[_violation(2.0)]))
    result = _propose(pcb, _router([seg(141, 86.23, 147.5, 85.5)]))
    assert result["nets"][0]["status"] == "rejected" and "clearance" in result["nets"][0]["reason"], result


def test_the_same_violation_kept_is_not_worse(tmp_path, monkeypatch):
    pcb = _board(tmp_path)
    _grades(monkeypatch, _g("FAIL", violations=[_violation(1.0)]), _g("FAIL", violations=[_violation(1.0)]))
    assert _propose(pcb, _router([seg(141, 86.23, 147.5, 85.5)]))["status"] == "proposed"


def test_an_edit_made_while_the_plan_is_computed_is_drift_at_the_confirm(tmp_path):
    """Issue 772: the token stands for the bytes the plan was made from, not for those present when it is issued."""
    pcb = _board(tmp_path)
    inner = _router([seg(141, 86.23, 147.5, 85.5)])

    def user_edits_then_routes(*args, **kwargs):
        root = write_layer.load(pcb)
        table = net_table(root)
        first = next(n for n in root.children if not n.is_atom and n.name == "segment" and net_name(n, table) == "VCC")
        write_layer.set_number(first.find("width"), 0, 0.4)
        write_layer.save(root, pcb)
        return inner(*args, **kwargs)

    result = _propose(pcb, user_edits_then_routes)
    assert result["status"] == "proposed", result
    confirmed = via_reduction.confirm_via_reduction(pcb, result["revision_token"])
    assert confirmed["status"] == "error" and confirmed["reason"] == via_reduction._DRIFT, confirmed
