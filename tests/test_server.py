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


NEXT_STEP = ("The tools of a loaded set appear with your next step: if they are not there then, make one more call "
             "and search again by name, e.g. ")


async def _load(client, name) -> dict:
    return json.loads((await client.call_tool("load_toolset", {"name": name})).content[0].text)


@pytest.mark.asyncio
@pytest.mark.parametrize("asked", ["routing", ["does_not_exist", "routing", "placement"]])
async def test_load_toolset_says_when_the_tools_appear(monkeypatch, asked):
    """The example is an exact tool name of a loaded set, not one that was there from the start."""
    monkeypatch.delenv("BOARDPROOF_TOOLSETS", raising=False)
    async with Client(build_server(), mode="auto") as client:
        before = {t.name for t in (await client.list_tools()).tools}
        for _ in range(2):  # loaded, then already_loaded
            line = (await _load(client, asked))["next_step"]
            assert line.startswith(NEXT_STEP) and "\n" not in line
            example = line.removeprefix(NEXT_STEP).removesuffix(".")
            assert example in {t.name for t in (await client.list_tools()).tools} - before


@pytest.mark.asyncio
async def test_load_toolset_gives_no_example_for_a_set_it_does_not_have():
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
    assert "appear with your next step" in INSTRUCTIONS
    assert "write no client of your own and keep no saved tool list" in INSTRUCTIONS


@pytest.mark.asyncio
@pytest.mark.parametrize(("preloaded", "asked"), [
    ("", "schematic"), ("", ["project", "routing"]), ("", ["manufacturing", "schematic"]),
    ("placement,routing", ["placement", "sourcing"]), ("placement,routing", "routing")])
async def test_the_example_is_never_a_tool_listed_at_the_start(monkeypatch, preloaded, asked):
    """Finding it would prove nothing; without a new tool there is no line."""
    monkeypatch.setenv("BOARDPROOF_TOOLSETS", preloaded)
    async with Client(build_server(), mode="auto") as client:
        start = {t.name for t in (await client.list_tools()).tools}
        answer = await _load(client, asked)
        new = {t.name for t in (await client.list_tools()).tools} - start
        if new:
            assert answer["next_step"].removeprefix(NEXT_STEP).removesuffix(".") in new
        else:
            assert "next_step" not in answer


@pytest.mark.asyncio
@pytest.mark.parametrize("asked", ["project", "routing"])
async def test_a_set_of_the_start_gets_the_line_again_once_unloaded_and_loaded(monkeypatch, asked):
    monkeypatch.setenv("BOARDPROOF_TOOLSETS", "routing")
    async with Client(build_server(), mode="auto") as client:
        assert "next_step" not in await _load(client, asked)
        await client.call_tool("unload_toolset", {"name": asked})
        assert (await _load(client, asked))["next_step"].startswith(NEXT_STEP)


@pytest.mark.asyncio
async def test_the_commit_is_the_one_read_at_the_server_start(monkeypatch):
    from boardproof import server_commit

    monkeypatch.setattr(server_commit, "server_commit", lambda: "0123456789ab of 2027-01-01")
    server = build_server()
    monkeypatch.setattr(server_commit, "server_commit", lambda: "ba9876543210 of 2027-01-02")  # a later checkout
    async with Client(server, mode="auto") as client:
        assert (await _load(client, "verification"))["server_commit"] == "0123456789ab of 2027-01-01"
