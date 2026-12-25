"""What .claude/settings.json switches off in every session of this repository, and what must stay (issue 699)."""

import json
from fnmatch import fnmatchcase
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

DENIED = {"Artifact", "Workflow", "ReportFindings", "NotebookEdit", "ScheduleWakeup", "mcp__claude-artifacts"}
# A connector the cloud service attaches reaches a cloud session under a server name in the form of a UUID. This rule needs no id.
CONNECTORS = "mcp__*-*-*-*-*__*"
# The manager or a ticket session needs these. "Task" is the old name of Agent, and a rule on it hits Agent too.
USABLE = (
    "mcp__claude-code-remote__send_later",
    "mcp__boardproof__verify_board",
    *"CronCreate CronList CronDelete Agent Task SendMessage Monitor Skill ToolSearch WebFetch WebSearch".split(),
)


def settings():
    return json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))


def hits(rule, tool):
    name = rule.split("(", 1)[0]
    return fnmatchcase(tool, name) or (name.startswith("mcp__") and tool.startswith(name + "__"))


def test_denied_tools_and_the_tools_that_stay():
    permissions = settings()["permissions"]
    assert set(permissions) == {"deny"}, "this file grants no permission"
    assert set(permissions["deny"]) == DENIED | {CONNECTORS}
    assert hits(CONNECTORS, "mcp__00000000-0000-0000-0000-000000000000__read")
    assert not [(rule, tool) for rule in permissions["deny"] for tool in USABLE if hits(rule, tool)]


def test_project_skills_and_mcp_builder_stay_on():
    keep = {"mcp-builder", "anthropic-skills:mcp-builder"}
    keep |= {path.parent.name for path in (ROOT / ".claude" / "skills").glob("*/SKILL.md")}
    overrides = settings()["skillOverrides"]
    assert not keep & set(overrides)
    assert not [name for name in overrides if name.startswith(("mattpocock-skills:", "playbook:"))]


def test_synced_plugins_are_off_and_code_review_can_still_be_typed():
    plugins, overrides = settings()["enabledPlugins"], settings()["skillOverrides"]
    assert not [name for name in "legal data design engineering pdf-viewer".split() if plugins[name + "@synced"] is not False]
    assert overrides["code-review"] == "user-invocable-only"
    assert overrides["dataviz"] == overrides["anthropic-skills:docx"] == "off"
