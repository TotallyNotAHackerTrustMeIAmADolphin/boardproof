"""The MCP surface of the pair clearance rules (GitHub issue 131): tool text pins, schemas and a call through the server.

The tools expose no test seam (``drc`` is never a parameter; tests/test_layout_tools.py scans server.py for it).
"""

from __future__ import annotations


import pytest
from mcp.client.client import Client

from boardproof.server import build_server


async def _tools() -> dict:
    async with Client(build_server(), mode="auto") as client:
        return {t.name: t for t in (await client.list_tools()).tools}


@pytest.mark.asyncio
async def test_propose_board_rules_text_and_schema_name_the_pair_rules() -> None:
    tools = await _tools()
    propose, confirm = tools["propose_board_rules"], tools["confirm_board_rules"]
    props = propose.input_schema["properties"]
    assert "pair_clearances" in props and "remove_pair_clearances" in props
    assert not {"drc", "_clock", "revision_token"} & set(props)
    text = propose.description
    for phrase in (
        "pair_clearances: [{a, b, clearance}]",
        "managed block at the end of the board's .kicad_dru",
        "hand-written rules are never touched",
        "REPLACES the class clearance and the board minimum",
        "loosening",
        "silently ignores a whole rules file",
        "refuses (the source stays untouched)",
        "report_clearance_coverage",
        "Freerouting does not read the .kicad_dru itself",
        "the plain two-class pair rules of the managed block are passed to Freerouting as class_class rules",
        "applied_pair_rules and pairs_not_applied",
        "unrouted nets may follow",
        "the kicad_routing_tools backend and hand-written rules never reach a router",
        "kicad-cli DRC flags that copper afterwards",
        "never the router's own report",
        "measured on one 5-net board with Freerouting 2.5.0: the copper the router laid then kept the pair clearance, except pad-to-pad at fixed input geometry, at the price of more unrouted nets",
    ):
        assert phrase in text, phrase
    assert ".kicad_dru included" in confirm.description
