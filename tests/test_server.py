"""End-to-end smoke test for the server/toolset-registry wiring itself.

Uses the MCP SDK's in-memory Client (no subprocess/transport) against the
real server built by build_server(), covering the actual protocol path a
client would take: list tools, load a toolset, see it appear, unload it,
see it disappear.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from mcp.client.client import Client

from boardproof.server import build_server


@pytest.mark.asyncio
async def test_starter_kit_loaded_by_default():
    server = build_server()
    async with Client(server, mode="auto") as client:
        tools = await client.list_tools()
        names = {t.name for t in tools.tools}
        assert {"list_toolsets", "load_toolset", "unload_toolset"} <= names
        # "project" is a starter toolset (see server.STARTER_TOOLSETS) and
        # should already be registered without an explicit load_toolset call.
        assert "project_create" in names
        assert "project_open" in names


@pytest.mark.asyncio
async def test_load_toolset_publishes_tools_changed():
    server = build_server()
    async with Client(server, mode="auto") as client:
        before = {t.name for t in (await client.list_tools()).tools}
        assert "verification" not in before  # not a starter toolset

        result = await client.call_tool("load_toolset", {"name": "verification"})
        assert result.structured_content is not None or result.content

        after = {t.name for t in (await client.list_tools()).tools}
        assert after - before  # something new appeared

        unload_result = await client.call_tool("unload_toolset", {"name": "verification"})
        assert unload_result is not None

        after_unload = {t.name for t in (await client.list_tools()).tools}
        assert after_unload == before


@pytest.mark.asyncio
async def test_unknown_toolset_reports_error_not_exception():
    server = build_server()
    async with Client(server, mode="auto") as client:
        result = await client.call_tool("load_toolset", {"name": "does_not_exist"})
        # Should surface as tool content the model can read, not a protocol error.
        assert result is not None


# --------------------------------------------------------------------------- BOARDPROOF_TOOLSETS (issue 724)


async def _listing(client) -> dict:
    return {t["name"]: t for t in (await client.call_tool("list_toolsets", {})).structured_content["result"]}


async def _surface(client) -> dict:
    return {t.name: t.model_dump() for t in (await client.list_tools()).tools}


@pytest.mark.asyncio
async def test_toolsets_named_in_the_environment_are_loaded_at_the_start(monkeypatch):
    """Kills: a toolset marked loaded without its tools, other schemas than a later load gives, a second copy."""
    monkeypatch.delenv("BOARDPROOF_TOOLSETS", raising=False)
    async with Client(build_server(), mode="auto") as client:
        plain_listing, plain = await _listing(client), await _surface(client)
        for name in ("diagnostics", "verification"):
            await client.call_tool("load_toolset", {"name": name})
        by_hand = await _surface(client)

    monkeypatch.setenv("BOARDPROOF_TOOLSETS", " diagnostics, verification ,diagnostics,project,, ")
    async with Client(build_server(), mode="auto") as client:
        listing = await _listing(client)
        assert await _surface(client) == by_hand
        assert set(listing) == set(plain_listing)
        assert {n for n, t in listing.items() if t["loaded"]} == {"project", "diagnostics", "verification"}
        again = json.loads((await client.call_tool("load_toolset", {"name": "diagnostics"})).content[0].text)
        assert again["status"] == "already_loaded"
        assert len((await client.list_tools()).tools) == len(by_hand)
        await client.call_tool("unload_toolset", {"name": "diagnostics"})
        await client.call_tool("unload_toolset", {"name": "verification"})
        assert await _surface(client) == plain


@pytest.mark.asyncio
async def test_an_unknown_toolset_name_is_listed_and_logged(monkeypatch, capsys):
    monkeypatch.setenv("BOARDPROOF_TOOLSETS", "Diagnostics,routing placement,library,Diagnostics")
    async with Client(build_server(), mode="auto") as client:
        listing = await _listing(client)
    log = capsys.readouterr().err
    assert log.count("No such toolset") == 2  # each unknown name once
    known = sorted(n for n, t in listing.items() if not t.get("unknown"))
    assert listing["library"]["loaded"] and not listing["diagnostics"]["loaded"]
    assert [n for n, t in listing.items() if t.get("unknown")] == ["Diagnostics", "routing placement"]
    for name in ("Diagnostics", "routing placement"):
        assert listing[name]["loaded"] is False
        assert ", ".join(known) in listing[name]["description"]
        assert repr(name) in log
    assert ", ".join(known) in log


@pytest.mark.asyncio
async def test_a_name_that_is_no_utf8_is_listed_and_does_not_end_the_answer(monkeypatch):
    monkeypatch.setenv("BOARDPROOF_TOOLSETS", "a\udcff")
    async with Client(build_server(), mode="auto") as client:
        assert "a?" in await _listing(client)


def _removed_tools() -> list[str]:
    """The names docs/HISTORY.md lists as removed by issue 800, so that no second list of them exists."""
    history = (Path(__file__).resolve().parents[1] / "docs" / "HISTORY.md").read_text(encoding="utf-8")
    line = history.split("## Six tools removed (issue 800", 1)[1].split("Removed: ", 1)[1].split("\n", 1)[0]
    return [name for name in re.findall(r"`(\w+)`", line) if "_" in name]


@pytest.mark.asyncio
async def test_no_description_names_what_issue_800_removed():
    names = _removed_tools()
    assert len(names) == 6, names
    async with Client(build_server(), mode="auto") as client:
        toolsets = await _listing(client)
        for name in toolsets:
            await client.call_tool("load_toolset", {"name": name})
        texts = {f"toolset {n}": t["description"] for n, t in toolsets.items()}
        texts |= {t.name: t.description or "" for t in (await client.list_tools()).tools}
    stale = re.compile("|".join(map(re.escape, names)) + r"|ratsnest quer|simulat(?:e|ion) (?:export|toolset)|paneli[sz]", re.IGNORECASE)
    assert not {n: stale.findall(text) for n, text in texts.items() if stale.search(text)}


@pytest.mark.asyncio
async def test_no_description_names_what_issue_802_removed():
    """The removed editing tools are also promised in other words than their names (issue 802, review)."""
    async with Client(build_server(), mode="auto") as client:
        toolsets = await _listing(client)
        for name in toolsets:
            await client.call_tool("load_toolset", {"name": name})
        texts = {f"toolset {n}": t["description"] for n, t in toolsets.items()}
        texts |= {t.name: t.description or "" for t in (await client.list_tools()).tools}
    texts["README.md"] = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    stale = re.compile(r"alignment/distribution|grid-snap/|dense-packing|packs and aligns|move this group|group and pack parts", re.IGNORECASE)
    assert not {n: stale.findall(text) for n, text in texts.items() if stale.search(text)}


# --------------------------------------------------------------------------- issue 942: what load_toolset says


# No promise that the tools will be listed: issue 944 has a second case in which they are not announced.
NEW_LINE = ("The tools of a loaded set are listed with your next step at the earliest: make one more call, then search "
            "by name, e.g. {}; if that still finds nothing, say so to the owner.")
AGAIN_LINE = ("For a tool of the set that is not in your list, make one more call, then search again by name (the names "
              "are under `tools`); if that still finds nothing, say so to the owner.")


async def _load(client, name) -> dict:
    return json.loads((await client.call_tool("load_toolset", {"name": name})).content[0].text)


async def _names(client) -> set[str]:
    return {t.name for t in (await client.list_tools()).tools}


@pytest.mark.asyncio
@pytest.mark.parametrize(("earlier", "asked"), [
    (None, "routing"), (None, "schematic"), (None, ["does_not_exist", "project", "routing"]),
    ("routing", ["routing", "sourcing"]), ("schematic", ["schematic", "placement"])])
async def test_the_example_is_a_tool_this_call_loaded(monkeypatch, earlier, asked):
    monkeypatch.delenv("BOARDPROOF_TOOLSETS", raising=False)
    async with Client(build_server(), mode="auto") as client:
        if earlier:
            await _load(client, earlier)
        before = await _names(client)
        line = (await _load(client, asked))["next_step"]
        new = await _names(client) - before
        assert line in {NEW_LINE.format(name) for name in new}


@pytest.mark.asyncio
@pytest.mark.parametrize(("preloaded", "asked"), [
    ("", "project"), ("placement,routing", "routing"), ("placement,routing", ["placement", "does_not_exist"])])
async def test_a_call_that_loads_nothing_gets_the_line_without_an_example(monkeypatch, preloaded, asked):
    monkeypatch.setenv("BOARDPROOF_TOOLSETS", preloaded)
    async with Client(build_server(), mode="auto") as client:
        assert (await _load(client, asked))["next_step"] == AGAIN_LINE


@pytest.mark.asyncio
async def test_a_repeated_load_gets_the_line_without_an_example(monkeypatch):
    monkeypatch.delenv("BOARDPROOF_TOOLSETS", raising=False)
    async with Client(build_server(), mode="auto") as client:
        await _load(client, "routing")
        assert (await _load(client, "routing"))["next_step"] == AGAIN_LINE


@pytest.mark.asyncio
async def test_load_toolset_gives_no_line_for_a_set_it_does_not_have():
    async with Client(build_server(), mode="auto") as client:
        assert "next_step" not in await _load(client, "does_not_exist")


@pytest.mark.asyncio
async def test_load_toolset_names_the_commit_of_the_server(monkeypatch):
    from boardproof import server_commit

    monkeypatch.setattr(server_commit, "server_commit", lambda: "0123456789ab of 2027-01-01")
    async with Client(build_server(), mode="auto") as client:
        for asked in ("verification", ["project", "does_not_exist"]):
            assert (await _load(client, asked))["server_commit"] == "0123456789ab of 2027-01-01"


def test_the_instructions_say_when_loaded_tools_appear_and_that_no_own_client_is_needed():
    from boardproof.server import INSTRUCTIONS

    assert len(INSTRUCTIONS) < 2048
    assert "listed with your next step at the earliest" in INSTRUCTIONS
    assert "say so to the owner" in INSTRUCTIONS
    assert "Write no client of your own and keep no saved tool list" in INSTRUCTIONS


@pytest.mark.asyncio
async def test_the_commit_is_the_one_read_at_the_server_start(monkeypatch):
    from boardproof import server_commit

    monkeypatch.setattr(server_commit, "server_commit", lambda: "0123456789ab of 2027-01-01")
    server = build_server()
    monkeypatch.setattr(server_commit, "server_commit", lambda: "ba9876543210 of 2027-01-02")  # a later checkout
    async with Client(server, mode="auto") as client:
        assert (await _load(client, "verification"))["server_commit"] == "0123456789ab of 2027-01-01"


def test_the_example_skips_a_single_tool_of_the_start_that_is_registered_first():
    """No real set registers its single starter tool first, so only a set of its own shows the filter."""
    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets.registry import ToolsetRegistry

    def starter() -> None:
        pass

    def further_tool() -> None:
        pass

    def build(mcp: MCPServer) -> list[str]:
        mcp.add_tool(starter)
        mcp.add_tool(further_tool)
        return ["starter", "further_tool"]

    registry = ToolsetRegistry(MCPServer("t942"))
    registry.register("fake", "a set", build)
    registry.add_at_start({"fake": ("starter",)})
    status = registry.load_toolset("fake")["status"]
    assert registry.next_step([("fake", status)])["next_step"].endswith(
        "e.g. further_tool; if that still finds nothing, say so to the owner.")
