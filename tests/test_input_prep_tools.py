"""Server-level tests for the input-preparation tools (ticket 11).

Seam: the MCP call path (``build_server`` + ``Client``), as test_gate_field.py.
Only the gate's grading (``verify_board.verify_board`` / ``snapshot_rules``,
the kicad-cli boundary) is replaced; the preparation itself runs for real on a
fixture built through ``kicad_tools`` nodes from the golden board.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from mcp.client.client import Client

from boardproof import write_layer
from boardproof.server import build_server
from tests._fixture_copy import copy_fixture

FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN_DIR = FIXTURES / "golden_attiny1616_board"
GOLDEN_NAME = "golden_attiny1616_board.kicad_pcb"


def _build_board(dest: Path, texts: list[tuple[str, str]]) -> Path:
    from kicad_tools.schema import PCB
    from kicad_tools.sexp import SExp

    copy_fixture(GOLDEN_DIR, dest)
    pcb = dest / GOLDEN_NAME
    board = PCB.load(pcb)
    for index, (text, layer) in enumerate(texts):
        node = SExp.list("gr_text", text)
        node.append(SExp.list("at", 20.0 + index, 20.0, 0))
        node.append(SExp.list("layer", layer))
        node.append(SExp.list("uuid", f"00000000-0000-4000-8000-0000000000{index:02d}"))
        node.append(SExp.list("effects", SExp.list("font", SExp.list("size", 1, 1), SExp.list("thickness", 0.15))))
        board._sexp.append(node)
    write_layer.save_pcb(board, pcb)
    return pcb


@pytest.fixture
def board(tmp_path: Path) -> Path:
    return _build_board(tmp_path / "proj", [("NOTE-TOP", "F.Cu"), ("NOTE-BOT", "B.Cu")])


@pytest.fixture(autouse=True)
def fake_gate(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """The kicad-cli boundary: a PASS verdict and an empty baseline. Returns the
    list of calls the gate received (path plus keyword arguments)."""
    from boardproof import verify_board as gate

    calls: list[dict] = []

    def fake_verify(pcb_path, **kwargs):
        calls.append({"pcb_path": str(pcb_path), **kwargs})
        return {
            "verdict": "PASS", "unconnected": [], "violations": [], "unstable": False,
            "list_complete": True, "incomplete_reasons": [],
        }

    monkeypatch.setattr(gate, "verify_board", fake_verify)
    monkeypatch.setattr(gate, "snapshot_rules", lambda pcb_path, **_kw: {})
    return calls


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


@pytest.mark.asyncio
async def test_both_tools_are_listed_without_loading_a_toolset() -> None:
    async with Client(build_server(), mode="auto") as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}

    assert {"propose_input_preparation", "confirm_input_preparation"} <= tools.keys()
    propose, confirm = tools["propose_input_preparation"], tools["confirm_input_preparation"]
    assert propose.annotations.read_only_hint is True
    assert propose.annotations.idempotent_hint is True
    assert confirm.annotations.destructive_hint is True
    assert confirm.annotations.read_only_hint is False
    assert set(confirm.input_schema["properties"]) == {
        "pcb_path", "revision_token", "parity", "parity_reason",
    }
    assert "drc" not in propose.input_schema["properties"]


@pytest.mark.asyncio
async def test_descriptions_say_once_before_the_pin_and_point_to_the_gate() -> None:
    async with Client(build_server(), mode="auto") as client:
        tools = {t.name: t.description for t in (await client.list_tools()).tools}

    for name in ("propose_input_preparation", "confirm_input_preparation"):
        text = tools[name]
        assert "once" in text and "before" in text and "pin_rule_baseline" in text
        assert "attempt" in text
        assert "unhandled" in text
        assert "verify_board" in text


@pytest.mark.asyncio
async def test_unhandled_copper_text_is_listed_and_floor_is_not_clean(tmp_path: Path) -> None:
    pcb = _build_board(tmp_path / "proj", [("NOTE-TOP", "F.Cu"), ("INNER", "In1.Cu")])
    async with Client(build_server(), mode="auto") as client:
        proposal = await _call(client, "propose_input_preparation", pcb_path=str(pcb))
        out = await _call(
            client, "confirm_input_preparation", pcb_path=str(pcb),
            revision_token=proposal["revision_token"], parity="required",
        )

    assert [u.get("text") for u in proposal["unhandled"]] == ["INNER"]
    assert [u.get("text") for u in out["unhandled"]] == ["INNER"]
    assert out["input_floor"]["router_text_check_ok"] is False
