"""Every tool-shaped name a project skill writes in backticks is a registered tool (build tickets 485, 501).

A skill that names a tool which does not exist (a planned one, a renamed one) sends the agent to
call nothing. A backticked snake_case word whose first part is the first part of some registered
tool name (the prefixes come from the live registry, issue 501) must be registered;
planned tools are written as "planned, issue N" without a backticked name.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from mcp.client.client import Client

from boardproof.server import build_server

SKILLS = Path(__file__).resolve().parents[1] / ".claude" / "skills"
# Tool-shaped words that are neither tools nor schema parameters: result codes, result fields and
# a script name. Hand-typed, so kept small; schema parameter names come from _registry instead.
_NOT_TOOLS = {
    "place_simple": "KiCadRoutingTools' placer script",
    "pin_map": "key of a replace_symbols item (the item schema is untyped)",
    "pin_ambiguous": "refusal code", "pin_connected": "refusal code", "pin_hidden": "refusal code",
    "pin_unmapped": "refusal code", "pin_on_pin": "result code", "pin_on_wire": "result code",
    "pin_name_mismatch": "warning code", "pin_not_in_netlist": "result code",
    "pin_not_joined": "change type of replace_symbols",
    "pin_not_connected": "kicad-cli ERC code", "pin_not_driven": "kicad-cli ERC code",
    "pin_numbering": "result field of the datasheet reader",
    "pin_pad_acknowledgement_required": "result field of the sourcing propose",
    "set_env": "result field of refresh_parts_index",
    "check_incomplete": "status of refresh_parts_index",
}
_SNAKE = re.compile(r"`([a-z0-9]+)_([a-z0-9_]+)(?:\([^`]*\))?`")  # `name` or `name(...)`


async def _registry() -> tuple[set[str], set[str]]:
    """(tool names, parameter names) of every tool with all toolsets loaded. The parameter names
    are the allow-list (pcb_path, place_simple, compare_values): read from the schemas, so it
    cannot drift from the tools (build ticket 495)."""
    async with Client(build_server(), mode="auto") as client:
        listed = await client.call_tool("list_toolsets", {})
        toolsets = listed.structured_content["result"] if listed.structured_content is not None \
            else json.loads(listed.content[0].text)["result"]
        for toolset in toolsets:
            await client.call_tool("load_toolset", {"name": toolset["name"]})
        tools = (await client.list_tools()).tools
    names = {t.name for t in tools}
    params: set[str] = set()
    for tool in tools:
        _property_names(tool.input_schema or {}, params)
    return names, params - names


def _property_names(schema: object, out: set[str]) -> None:
    """Every property name at any depth (nested items such as pin_map count too)."""
    if isinstance(schema, dict):
        out.update(schema.get("properties", {}) if isinstance(schema.get("properties"), dict) else ())
        for value in schema.values():
            _property_names(value, out)
    elif isinstance(schema, list):
        for value in schema:
            _property_names(value, out)


def _unknown(text: str, registered: set[str], params: frozenset[str] | set[str] = frozenset(),
             prefixes: set[str] | None = None) -> set[str]:
    """Tool-shaped names in ``text`` that are not registered; the prefixes default to those of ``registered``."""
    prefixes = {name.split("_", 1)[0] for name in registered} if prefixes is None else prefixes
    names = {f"{head}_{tail}" for head, tail in _SNAKE.findall(text) if head in prefixes}
    return {name for name in names if name not in registered and name not in params and name not in _NOT_TOOLS}


@pytest.mark.asyncio
async def test_every_backticked_tool_name_in_a_skill_is_registered() -> None:
    registered, params = await _registry()
    assert {"pcb_path", "compare_values"} <= params, "the schema allow-list came back empty"
    offenders = {
        str(path.relative_to(SKILLS)): sorted(unknown)
        for path in sorted(SKILLS.glob("*/SKILL.md"))
        if (unknown := _unknown(path.read_text(encoding="utf-8"), registered, params))
    }
    assert not offenders, offenders


@pytest.mark.asyncio
async def test_a_misspelled_pcb_tool_name_goes_red() -> None:
    """Kills: the six re-added prefixes missing, or the allow-list swallowing tool-shaped typos."""
    registered, params = await _registry()
    assert "pcb_run_drc" in registered
    text = "Call `pcb_run_drcc` with `pcb_path`; `pcb_run_drc` is fine."
    assert _unknown(text, registered, params) == {"pcb_run_drcc"}


def test_an_unregistered_tool_name_is_flagged() -> None:
    """Kills: a pattern that matches nothing (the guard above would pass vacuously)."""
    text = "Use `propose_track_end_snaps` then `confirm_track_edit`; `detail=true` and `jog` are not tools."
    assert _unknown(text, {"confirm_track_edit", "propose_x"}) == {"propose_track_end_snaps"}


@pytest.mark.asyncio
async def test_a_misspelled_tool_of_a_prefix_outside_the_old_list_goes_red() -> None:
    """Kills: a hand-kept prefix list again (issue 501: sch_, delete_, snap_ ... were not checked)."""
    registered, params = await _registry()
    assert {"sch_run_erc", "delete_wires", "snap_to_grid"} <= registered
    assert len({name.split("_", 1)[0] for name in registered}) > 18
    text = "Run `sch_run_ercc`, `delete_wiress()` and `snap_to_gridd(...)`; `sch_run_erc()` is fine."
    assert _unknown(text, registered, params) == {"sch_run_ercc", "delete_wiress", "snap_to_gridd"}


def test_step_8_names_every_case_in_which_target_pitch_is_null() -> None:
    """Kills: a null list in step 8 that drops a branch of track_bundles._target_pitch (lines 90-103)."""
    text = (SKILLS / "kicad-route-finishing" / "SKILL.md").read_text(encoding="utf-8")
    step8 = " ".join(text.split("8. **Follow each net pad to pad.**", 1)[1].split("\n9. ", 1)[0].split())
    for case in ("the widths differ", "a width is unreadable", "a .kicad_dru exists",
                 "the .kicad_pro is missing or unreadable", "a net class pattern is unsupported",
                 "a clearance is unreadable"):
        assert case in step8, case
