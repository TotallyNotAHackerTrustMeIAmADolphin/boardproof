"""Server-level tests for the layout checkpoint tools (ticket 21): schematic import,
board rules, board outline and silkscreen minimums.

Seam: the MCP call path (``build_server`` + ``Client``). kicad-cli's DRC (board rules,
board outline) and the gate's grading are replaced ONLY by monkeypatching inside this
module; the tools expose and forward no test seam.
"""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path

import pytest
from mcp.client.client import Client

from boardproof import board_outline, board_rules, isolation
from boardproof import verify_board as gate
from boardproof.server import build_server
from test_board_rules import _build as build_rules_board
from test_silk_minimums import _build as build_silk_board
from tests._table import pick
from tests._fixture_copy import copy_fixture

FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN_DIR = FIXTURES / "golden_attiny1616_board"
GOLDEN_NAME = "golden_attiny1616_board.kicad_pcb"
RUNG1 = Path(__file__).resolve().parents[1] / "evals" / "rung1"
RUNG1_NAME = "rung1_usbc_attiny1616"

TOOLS = [
    "propose_schematic_import", "confirm_schematic_import",
    "propose_board_rules", "confirm_board_rules",
    "propose_board_outline", "confirm_board_outline",
    "propose_silkscreen_minimums", "confirm_silkscreen_minimums",
    "propose_keepouts_and_slots", "confirm_keepouts_and_slots",
]
SEAMS = {"drc", "footprint_dirs", "netlist_exporter", "_clock", "router", "fill"}
_EMPTY = {"violations": [], "unconnected_items": [], "schematic_parity": [], "ignored_checks": []}


def _kicad_cli_available() -> bool:
    try:
        from boardproof.kicad_cli import find_kicad_cli

        find_kicad_cli()
        return True
    except Exception:  # noqa: BLE001
        return False


@pytest.fixture(autouse=True)
def fake_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Seams added HERE only: the DRC of rules/outline, and the gate's grading."""
    for module, name in (
        (board_rules, "confirm_board_rules"), (board_outline, "confirm_board_outline"),
        (isolation, "confirm_keepouts_and_slots"),
    ):
        original = getattr(module, name)

        def seamed(pcb_path, token, *args, _original=original, **kwargs):
            return _original(pcb_path, token, *args, **kwargs, drc=lambda p, **_k: _EMPTY)

        monkeypatch.setattr(module, name, seamed)

    def fake_verify(pcb_path, **_kwargs):
        return {
            "verdict": "PASS", "unconnected": [], "violations": [], "unstable": False,
            "list_complete": True, "incomplete_reasons": [],
        }

    monkeypatch.setattr(gate, "verify_board", fake_verify)


async def _call(client: Client, tool: str, **kwargs) -> dict:
    result = await client.call_tool(tool, kwargs)
    if result.structured_content is not None:
        return result.structured_content
    return json.loads(result.content[0].text)


def _digest(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*")) if p.is_file()
    }


def _rules_case(tmp: Path):
    board = build_rules_board(tmp / "proj")
    args = dict(
        min_clearance=0.3, min_track_width=0.25,
        netclasses=[{"name": "Default", "via_diameter": 0.8, "via_drill": 0.4, "clearance": 0.3}],
    )
    return board, "propose_board_rules", args, "confirm_board_rules", {"parity": "required"}, "applied"


def _outline_case(tmp: Path):
    copy_fixture(GOLDEN_DIR, tmp / "proj")
    args = dict(outline={"x": 100.0, "y": 70.0, "width": 100.0, "height": 70.0})
    return (tmp / "proj" / GOLDEN_NAME, "propose_board_outline", args,
            "confirm_board_outline", {}, "built")


def _isolation_case(tmp: Path):
    copy_fixture(GOLDEN_DIR, tmp / "proj")
    args = dict(
        keepouts=[{"name": "MAINS", "rect": {"x": 138, "y": 95, "width": 20, "height": 5}, "layers": ["F.Cu"]}],
        slots=[{"x1": 140, "y1": 112, "x2": 156, "y2": 112, "width_mm": 1.5, "ends": "round"}],
    )
    return (tmp / "proj" / GOLDEN_NAME, "propose_keepouts_and_slots", args, "confirm_keepouts_and_slots", {}, "built")


def _silk_case(tmp: Path):
    board = build_silk_board(tmp / "proj")
    return board, "propose_silkscreen_minimums", {}, "confirm_silkscreen_minimums", {}, "applied"


def _import_case(tmp: Path):
    if not _kicad_cli_available():
        pytest.skip("kicad-cli not installed")
    copy_fixture(RUNG1 / "project", tmp / "proj")
    return (tmp / "proj" / f"{RUNG1_NAME}.kicad_pcb", "propose_schematic_import", {},
            "confirm_schematic_import", {}, "imported")


CASES = {
    "rules": _rules_case, "outline": _outline_case, "silk": _silk_case, "import": _import_case,
    "isolation": _isolation_case,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", pick(list(CASES), 1, 2, 4))
async def test_dry_run_writes_nothing_and_carries_the_gate(case: str, tmp_path: Path) -> None:
    board, propose, args, *_ = CASES[case](tmp_path)
    before = _digest(tmp_path)
    async with Client(build_server(), mode="auto") as client:
        out = await _call(client, propose, pcb_path=str(board), **args)

    assert out["status"] == "proposed", out
    assert out["revision_token"]
    assert out["gate"]["verdict"] == "NOT_RUN" and out["gate"]["stale"] is True
    assert _digest(tmp_path) == before
    assert not Path(out["output_pcb"]).exists()


def _calls_in(source: str) -> list[ast.Call]:
    return [n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Call)]


def test_source_scan_guard_no_registered_tool_forwards_a_seam() -> None:
    server = Path(__file__).parent.parent / "src" / "boardproof" / "server.py"
    callees = set(TOOLS)
    seen: set[str] = set()
    offenders: list[str] = []
    for call in _calls_in(server.read_text(encoding="utf-8")):
        func = call.func
        if not isinstance(func, ast.Attribute) or func.attr not in callees:
            continue  # only calls into the modules (module.fn), not the registered wrappers
        seen.add(func.attr)
        for kw in call.keywords:
            if kw.arg is None or kw.arg in SEAMS:
                offenders.append(f"line {call.lineno} {func.attr} passes {kw.arg or '**kwargs'}")
    assert seen == callees  # the guard really scanned every call
    assert offenders == []


def test_the_seam_guard_would_catch_a_forwarding_call() -> None:
    (call,) = _calls_in("board_rules.confirm_board_rules(p, t, drc=drc)")
    assert any(kw.arg in SEAMS for kw in call.keywords)
