"""Every tool refuses an argument it does not have, by name and before it runs (issue 645).

The MCP library drops such an argument, so ``dryrun`` instead of ``dry_run`` once wrote the file. The sweep calls every
registered tool, those of every toolset included, twice in one server process: the body of each tool is replaced by one
that only says that it ran, so no KiCad starts and no file can change. The call with one extra argument must be refused
without reaching the body; the same call without it must reach the body, which shows that the extra argument alone
was the reason. There is no list of exceptions.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import pytest
from mcp.client.client import Client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.func_metadata import UntitledJsonSchema
from pydantic import BaseModel

from boardproof import argument_hints
from boardproof.server import build_server

FIXTURES = Path(__file__).parent / "fixtures"
RAN = "the body ran"


def _text(result) -> str:
    return "\n".join(part.text for part in result.content)


def _call(server: MCPServer, tool: str, args: dict, load: str | None = None, **kwargs):
    async def go():
        async with Client(server, mode="auto") as client:
            if load:
                await client.call_tool("load_toolset", {"name": load})
            return await client.call_tool(tool, args, **kwargs)

    return asyncio.run(go())


def _only_says_that_it_ran(tool) -> None:
    if tool.is_async:
        async def body(**_kwargs):
            raise ToolError(RAN)
    else:
        def body(**_kwargs):
            raise ToolError(RAN)
    tool.fn = body


def test_every_registered_tool_refuses_an_argument_it_does_not_have_before_it_runs():
    server = build_server()

    async def sweep() -> tuple[int, list]:
        wrong = []
        async with Client(server, mode="auto") as client:
            toolsets = (await client.call_tool("list_toolsets", {})).structured_content["result"]
            for toolset in toolsets:
                loaded = await client.call_tool("load_toolset", {"name": toolset["name"]})
                assert not loaded.is_error, (toolset["name"], _text(loaded))
            tools = server._tool_manager.list_tools()
            for tool in tools:
                _only_says_that_it_ran(tool)
                names = list(tool.parameters.get("properties", {}))
                extra = names[-1] + "x" if names else "bogus"  # the last one: optional where the tool has such a one
                hint = f"unknown argument '{extra}'" + (" (did you mean '" if names else "; the tool takes no arguments")
                args = argument_hints.example_arguments(tool.parameters)
                refused = await client.call_tool(tool.name, {**args, extra: 1})
                reached = await client.call_tool(tool.name, args)
                if not refused.is_error or RAN in _text(refused) or hint not in _text(refused) or "Example call" not in _text(refused):
                    wrong.append((tool.name, "not refused by name", _text(refused)[:300]))
                if RAN not in _text(reached):
                    wrong.append((tool.name, "the call without the extra argument did not run", _text(reached)[:300]))
                if tool.parameters.get("additionalProperties") is not False:
                    wrong.append((tool.name, "the schema does not say it"))
        return len(tools), wrong

    count, wrong = asyncio.run(sweep())
    assert count > 100 and not wrong, wrong


def test_dryrun_instead_of_dry_run_leaves_the_file_as_it_was(tmp_path):
    sheet = tmp_path / "s.kicad_sch"
    shutil.copyfile(FIXTURES / "simple_led.kicad_sch", sheet)
    before = sheet.read_bytes()
    args = {"sch_path": str(sheet), "items": [{"x": 20, "y": 100, "text": "hi"}], "dryrun": True}
    result = _call(build_server(), "add_text", args, load="schematic")
    assert result.is_error and "unknown argument 'dryrun' (did you mean 'dry_run'?)" in _text(result)
    assert sheet.read_bytes() == before and [p.name for p in tmp_path.iterdir()] == ["s.kicad_sch"]


class _Params(BaseModel):
    width_mm: float | None = None


def _toy() -> MCPServer:
    server = MCPServer("toy")

    @server.tool()
    def early(nets: list[str]) -> dict:
        """Registered before the install."""
        return {"nets": nets}

    argument_hints.install(server)

    @server.tool()
    def toy(nets: list[str], params: _Params | None = None, dry_run: bool = False) -> dict:
        """Toy.

        Args:
            nets: The nets.
        """
        return {"dry_run": dry_run}

    return server


def test_what_a_client_sends_beside_the_arguments_is_no_argument():
    """The progress token and a client's own keys travel in ``_meta`` of the request, not among the arguments."""
    async def progress(*_args):
        pass

    result = _call(_toy(), "toy", {"nets": []}, meta={"example.com/own": 1}, progress_callback=progress)
    assert not result.is_error and json.loads(_text(result)) == {"dry_run": False}


def test_one_answer_names_the_unknown_and_the_missing_argument():
    text = _text(_call(_toy(), "toy", {"net": ["GND"], "dryrun": True}))
    assert text == (
        "Error executing tool toy: unknown arguments 'dryrun' (did you mean 'dry_run'?), 'net' (did you mean 'nets'?); "
        "the arguments are ['dry_run', 'nets', 'params']; missing required field `nets` (The nets). "
        "The tool did not run. Example call: toy(nets=[])"
    )


def test_an_unknown_argument_beside_a_wrong_type_is_named_too():
    text = _text(_call(_toy(), "toy", {"nets": 5, "dryrun": True}))
    assert "Input should be a valid list" in text and "\nunknown argument 'dryrun' (did you mean 'dry_run'?); the arguments are [" in text
    assert "unknown key" not in text  # named once


def test_a_key_of_an_object_argument_sent_beside_it_is_told_where_it_belongs():
    text = _text(_call(_toy(), "toy", {"nets": [], "width_mm": 1}))
    assert "unknown argument 'width_mm' (it belongs inside 'params'); the arguments are" in text


def test_a_tool_registered_before_the_install_refuses_as_well():
    result = _call(_toy(), "early", {"nets": [], "net": 1})
    assert result.is_error and "unknown argument 'net'" in _text(result)


@pytest.mark.parametrize("name", ["toy", "early"])
def test_the_published_schema_is_the_one_the_server_checks_by(name):
    tool = _toy()._tool_manager.get_tool(name)
    schema = tool.fn_metadata.arg_model.model_json_schema(by_alias=True, schema_generator=UntitledJsonSchema)
    schema.pop("title")
    assert schema == tool.parameters and schema["additionalProperties"] is False
