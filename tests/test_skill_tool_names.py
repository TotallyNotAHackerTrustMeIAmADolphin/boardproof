"""Every tool a project skill names in backticks is a registered tool (build ticket 485).

A skill that names a tool which does not exist (a planned one, a renamed one) sends the agent to
call nothing. Tool-shaped backticked words (a tool verb prefix, snake_case) must be registered;
planned tools are written as "planned, issue N" without a backticked name.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.test_description_gate_wording import _descriptions

SKILLS = Path(__file__).resolve().parents[1] / ".claude" / "skills"
_PREFIXES = ("propose", "confirm", "find", "report", "check", "render", "query", "verify", "get",
             "compare", "align", "export")
# Tool-shaped words that are parameters, never tools, each with where it belongs.
_NOT_TOOLS = {"compare_values": "a parameter of compare_spice_netlist"}
_TOOL_SHAPED = re.compile(r"`((?:" + "|".join(_PREFIXES) + r")_[a-z0-9_]+)`")


def _unknown(text: str, registered: set[str]) -> set[str]:
    return {name for name in _TOOL_SHAPED.findall(text) if name not in registered and name not in _NOT_TOOLS}


@pytest.mark.asyncio
async def test_every_backticked_tool_name_in_a_skill_is_registered() -> None:
    registered = set(await _descriptions())
    offenders = {
        str(path.relative_to(SKILLS)): sorted(unknown)
        for path in sorted(SKILLS.glob("*/SKILL.md"))
        if (unknown := _unknown(path.read_text(encoding="utf-8"), registered))
    }
    assert not offenders, offenders


def test_an_unregistered_tool_name_is_flagged() -> None:
    """Kills: a pattern that matches nothing (the guard above would pass vacuously)."""
    text = "Use `propose_track_end_snaps` then `confirm_track_edit`; `detail=true` and `jog` are not tools."
    assert _unknown(text, {"confirm_track_edit"}) == {"propose_track_end_snaps"}


def test_step_8_names_every_case_in_which_target_pitch_is_null() -> None:
    """Kills: a null list in step 8 that drops a branch of track_bundles._target_pitch (lines 90-103)."""
    text = (SKILLS / "kicad-route-finishing" / "SKILL.md").read_text(encoding="utf-8")
    step8 = " ".join(text.split("8. **Follow each net pad to pad.**", 1)[1].split("\n9. ", 1)[0].split())
    for case in ("the widths differ", "a width is unreadable", "a .kicad_dru exists",
                 "the .kicad_pro is missing or unreadable", "a net class pattern is unsupported",
                 "a clearance is unreadable"):
        assert case in step8, case
