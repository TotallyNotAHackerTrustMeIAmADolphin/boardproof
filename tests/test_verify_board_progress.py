"""Issue 323: verify_board states its planned kicad-cli runs before the first one and reports
each run (n of m, finished or failed), through a callback (MCP progress notifications on the
server) and in the result. Reporting only: the verdict and the runs are unchanged.
pin_rule_baseline (issue 326 item 3) no longer refills zones for a run that only reads
ignored_checks, a setting the refill cannot change."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from mcp.client.client import Client

from boardproof import kicad_cli
from boardproof import verify_board as gate
from boardproof.server import build_server

FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN_PCB = FIXTURES / "golden_attiny1616_board" / "golden_attiny1616_board.kicad_pcb"


def _report() -> dict:
    return {"violations": [], "unconnected_items": [], "schematic_parity": [], "ignored_checks": []}


def _pinned() -> dict:
    # Pinned rules (issue 402 review): without them the verdict is INCOMPLETE whatever the runs do.
    return gate.snapshot_rules(GOLDEN_PCB, drc=lambda board, **_: _report())


class _Drc:
    def __init__(self, fail_on: int | None = None) -> None:
        self.calls = 0
        self.fail_on = fail_on
        self.messages_at_call: list[int] = []
        self.log: list[str] | None = None

    def __call__(self, board, *, refill_zones, schematic_parity) -> dict:
        self.calls += 1
        if self.log is not None:
            self.messages_at_call.append(len(self.log))
        if self.calls == self.fail_on:
            raise kicad_cli.KicadCliError("boom")
        return _report()


def test_plan_is_stated_before_the_first_run_and_each_run_is_reported() -> None:
    drc, messages = _Drc(), []
    drc.log = messages
    result = gate.verify_board(GOLDEN_PCB, parity="required", drc=drc, progress=messages.append)

    assert drc.messages_at_call[0] == 1, "exactly the plan precedes the first run"
    assert "3 kicad-cli run(s)" in messages[0] and "expected" in messages[0]
    assert [m.split(":")[0] for m in messages[1:]] == [
        "run 1 of 3 finished", "run 2 of 3 finished", "run 3 of 3 finished"
    ]
    assert "remaining" in messages[1]
    progress = result["progress"]
    assert progress["planned_runs"] == 3
    assert [(r["run"], r["status"]) for r in progress["runs"]] == [(1, "finished"), (2, "finished"), (3, "finished")]
    assert all(r["seconds"] >= 0 for r in progress["runs"])
    assert progress["plan"] == messages[0]


def test_a_failed_run_is_reported_failed_and_the_verdict_is_unchanged() -> None:
    messages: list[str] = []
    result = gate.verify_board(GOLDEN_PCB, parity="required", baseline=_pinned(), drc=_Drc(fail_on=2), progress=messages.append)

    # Issue 402: the runs run at once, so every run reports; one of them failed.
    assert sorted(m.split(":")[0].split(" ", 4)[-1] for m in messages[1:]) == ["failed", "finished", "finished"]
    assert sorted(r["status"] for r in result["progress"]["runs"]) == ["failed", "finished", "finished"]
    assert result["verdict"] == "INCOMPLETE"
    baseline = gate.verify_board(GOLDEN_PCB, parity="required", baseline=_pinned(), drc=_Drc(fail_on=2))
    assert {k: v for k, v in result.items() if k != "progress"} == {
        k: v for k, v in baseline.items() if k != "progress"
    }


def test_the_refill_comparison_counts_as_a_run(monkeypatch: pytest.MonkeyPatch) -> None:
    zone = {"uuid": "z", "filled_layers": ["F.Cu"], "intended_layers": ["F.Cu"]}
    monkeypatch.setattr(gate, "stored_fill_report", lambda _p: {"status": "ok", "zones": [zone], "problems": []})
    refilled: list[Path] = []
    messages: list[str] = []
    gate.verify_board(GOLDEN_PCB, parity="required", drc=_Drc(),
                      refill=refilled.append, progress=messages.append)
    assert refilled
    assert "5 kicad-cli run(s)" in messages[0]  # issue 480: one more, DRC on the stored fill
    assert messages[1].startswith("run 1 of 5 finished") and "stored fill" in messages[1]


def test_snapshot_rules_does_not_refill() -> None:
    calls = []

    def drc(board, *, refill_zones, schematic_parity):
        calls.append(refill_zones)
        return _report()

    gate.snapshot_rules(GOLDEN_PCB, drc=drc)
    assert calls == [False]


@pytest.mark.asyncio
async def test_server_sends_mcp_progress_notifications(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def fake(pcb_path, *, progress=None, **_kwargs):
        progress("plan: 3 kicad-cli run(s)")
        progress("run 1 of 3 finished: 1.0 s")
        return {"verdict": "FAIL", "unconnected": [], "violations": [], "incomplete_reasons": [], "notes": []}

    monkeypatch.setattr(gate, "verify_board", fake)
    for src in FIXTURES.glob("simple_led.*"):
        shutil.copy(src, tmp_path / src.name)
    seen: list[tuple] = []

    async def on_progress(progress, total, message):
        seen.append((progress, total, message))

    async with Client(build_server(), mode="auto") as client:
        result = await client.call_tool(
            "verify_board",
            {"pcb_path": str(tmp_path / "simple_led.kicad_pcb"), "parity": "not_applicable", "parity_reason": "t"},
            progress_callback=on_progress,
        )
    out = result.structured_content or json.loads(result.content[0].text)
    assert out["verdict"] == "FAIL"
    assert [s[2] for s in seen] == ["plan: 3 kicad-cli run(s)", "run 1 of 3 finished: 1.0 s"]
    assert [s[0] for s in seen] == [0, 1]


@pytest.mark.asyncio
async def test_hashing_and_grading_run_off_the_event_loop_in_order(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import threading

    from boardproof.gate_state import GateState

    order: list[tuple[str, bool]] = []
    loop_thread = threading.get_ident()
    begin, record = GateState.begin_grading, GateState.record_verdict

    def spy(name, real):
        def wrapped(self, *a, **k):
            order.append((name, threading.get_ident() == loop_thread))
            return real(self, *a, **k)
        return wrapped

    def fake(pcb_path, **_kwargs):
        order.append(("grade", threading.get_ident() == loop_thread))
        return {"verdict": "FAIL", "unconnected": [], "violations": [], "incomplete_reasons": [], "notes": []}

    monkeypatch.setattr(GateState, "begin_grading", spy("begin", begin))
    monkeypatch.setattr(GateState, "record_verdict", spy("record", record))
    monkeypatch.setattr(gate, "verify_board", fake)
    for src in FIXTURES.glob("simple_led.*"):
        shutil.copy(src, tmp_path / src.name)
    async with Client(build_server(), mode="auto") as client:
        await client.call_tool(
            "verify_board",
            {"pcb_path": str(tmp_path / "simple_led.kicad_pcb"), "parity": "not_applicable", "parity_reason": "t"},
        )
    graded = [o for o in order if o[0] in ("begin", "grade", "record")]
    assert graded[:3] == [("begin", False), ("grade", False), ("record", False)]


@pytest.mark.asyncio
async def test_the_description_states_the_measured_duration() -> None:
    async with Client(build_server(), mode="auto") as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    text = " ".join(tools["verify_board"].description.split())
    assert "about 9 minutes" in text
    assert "1.5 to 2.6 minutes per run on the 88.7 MB jetson demo (about 9 minutes in all on one machine;" in text
    assert "15 to 30 minutes on a large one" not in text
    assert "a user reported 15 to 30 minutes on their board" in text


@pytest.mark.asyncio
async def test_pin_rule_baseline_description_states_its_one_drc_run() -> None:
    async with Client(build_server(), mode="auto") as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    text = " ".join(tools["pin_rule_baseline"].description.split())
    # Issue 642: the run has the flags of the gate's runs, because the pin also stores the warnings.
    assert "Duration: one kicad-cli DRC run as verify_board makes it, with zone refill and, with a schematic beside the board, parity" in text
    assert "(a second one without them if that run fails)" in text
    assert "12 s on a 5.8 MB board with 8 sheets, 232 s on a 70 MB board with 37 sheets (26 s of it the sheet checks)" in text
    # Issue 394: measured figures only; the slow 233-footprint board has no measured cause.
    assert "seconds on a small board" not in text
    assert "grows with the board file size" not in text
    assert "Measured: 0.4 to 8 s on boards up to 2.7 MB" in text
    assert "No progress notification." in text


def test_snapshot_rules_runs_exactly_one_drc_without_refill(tmp_path) -> None:
    board = tmp_path / "simple_led.kicad_pcb"
    shutil.copy(FIXTURES / "simple_led.kicad_pcb", board)
    calls = []

    def fake_drc(path, **kwargs):
        calls.append(kwargs)
        return {"ignored_checks": []}

    gate.snapshot_rules(board, drc=fake_drc)
    assert len(calls) == 1
    assert calls[0]["refill_zones"] is False


def _outcome(result: dict) -> tuple:
    return result["verdict"], result["runs"], result["incomplete_reasons"], result["unconnected"], result["violations"]


def _raises_on(n: int, exc: Exception):
    calls = []

    def tell(_message):
        calls.append(1)
        if len(calls) >= n:
            raise exc

    return tell


@pytest.mark.parametrize("make", [lambda: _raises_on(1, RuntimeError("cb")), lambda: _raises_on(3, OSError("cb"))])
def test_a_failing_callback_never_changes_the_outcome(make) -> None:
    plain = gate.verify_board(GOLDEN_PCB, parity="required", drc=_Drc())
    told = gate.verify_board(GOLDEN_PCB, parity="required", drc=_Drc(), progress=make())
    assert _outcome(told) == _outcome(plain)
    assert "cb" in told["progress"]["callback_error"]
    assert len(told["progress"]["runs"]) == 3


def test_progress_is_kept_when_the_first_run_fails() -> None:
    result = gate.verify_board(GOLDEN_PCB, parity="required", baseline=_pinned(), drc=_Drc(fail_on=1))
    assert result["verdict"] == "INCOMPLETE"
    # Issue 402: the other parallel runs still finish; the failed one keeps the verdict INCOMPLETE.
    assert sorted(r["status"] for r in result["progress"]["runs"]) == ["failed", "finished", "finished"]


def test_progress_is_kept_when_the_copy_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_a, **_k):
        raise OSError("no copy")

    monkeypatch.setattr(gate, "_copy_project", broken)
    result = gate.verify_board(GOLDEN_PCB, parity="required", drc=_Drc())
    assert result["verdict"] == "INCOMPLETE"
    assert result["progress"]["planned_runs"] == 3 and result["progress"]["plan"]


def test_the_plan_names_the_parity_calls_it_does_not_count() -> None:
    messages: list[str] = []
    gate.verify_board(GOLDEN_PCB, parity="required", drc=_Drc(), progress=messages.append)
    assert "parity" in messages[0] and "not counted" in messages[0]


_ZONE = {"uuid": "z", "filled_layers": ["F.Cu"], "intended_layers": ["F.Cu"]}


@pytest.mark.parametrize(
    "stored",
    [
        {"status": "unreadable", "zones": [dict(_ZONE)]},
        {"status": "ok", "zones": []},
        {"status": "ok", "zones": [dict(_ZONE, filled_layers=[])]},
        {"status": "ok", "zones": [dict(_ZONE)]},
    ],
)
def test_the_plan_and_the_comparison_agree_on_the_refill(stored: dict) -> None:
    called: list[Path] = []
    gate.stored_fill_comparison(GOLDEN_PCB, stored, called.append)
    assert bool(called) == gate._refill_runs(stored, called.append)
    assert gate._refill_runs(stored, None) is False
