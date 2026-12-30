"""The server with every toolset loaded, and one call through it."""

from __future__ import annotations

import asyncio

from tests.test_read_from import _load_full_server, _parse_call_result

FOOTPRINT = "Resistor_SMD:R_0603_1608Metric"


def server():
    return _load_full_server()[0]


def call(mcp, tool: str, args: dict) -> dict:
    return _parse_call_result(asyncio.run(mcp.call_tool(tool, args)))
