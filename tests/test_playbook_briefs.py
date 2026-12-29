"""The standing brief templates exist and carry the fail-open checklist and the hand-back rules.

Drift guard for build ticket 148 (moved by issue 155): the fail-open checklist and both templates under
docs/dispatch/briefs must keep the required sentences. The reviewer-worktree and merge-order
sentences must also match the rule files in docs/dispatch word for word (one source of truth).
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BRIEFS = ROOT / "docs" / "dispatch" / "briefs"
AGENTS = ROOT / "docs" / "dispatch"
FORK = AGENTS / "fail-open-checklist.md"
HEADING = "## Fail-open checklist for sheet writing tools"

# Checklist items 1-14 and the closing rule, as phrases that appear in both templates.
CHECKLIST = [
    "multi-unit part",
    "each unit's uuid",
    "KiCad's pick of a multi-unit part's properties is undetermined",
    "same reference on another sheet",
    "subfolder",
    "root_sch",
    "a call never waits for a file above its own parent (the rule in `sheet_pins._run`)",
    "hidden pins and power symbols",
    "lib_name symbols",
    "every self-check key",
    "goes red when that line is broken",
    "a no-op or refusal writes nothing",
    "file bytes compared",
    "the result must not say ok when the netlist or ERC did not follow: read back what kicad-cli reports. A mismatch returns `ok: false` with `write_not_verified`.",  # noqa: E501
    "no-connect markers and local power symbols change which pins count as members of a net",
    "label scope: local, global and child-sheet labels",
    "text input classes: line breaks, Unicode separators, edge whitespace in names",
    "a refusal reason or tool text that is false for a case the tool handles",
    "a spec guard that now refuses forms the base accepted",
    "an unreadable tree file or an undiscoverable root must refuse or note, never silently fall back to one sheet",  # noqa: E501
    "a tool that deletes has a self-check",
    "A second fail-open of the same family means refuse everything not proven.",
]

# How every agent runs tests (owner, 2026-12-22; issue 542): it stands in docs/TESTING.md, "How agents run tests", only (CLAUDE.md P6 names it), the rule files and
# templates point there (issue 646; test_agent_definitions.py checks both).
RUNS = "Run tests in the foreground as small separate runs with `-n 4`, each aimed at under 4 minutes (under 5 with the wait for the lock: a reviewer's prompt cache lasts 5 minutes) and ending with its own summary line; one test run at a time per machine or container, a running batch gate included: `python scripts/run_tests.py <paths>` takes the lock (exit 75: busy, do other work and try again); never end a turn or idle on a background test run, except an ordered batch gate. A run killed by a timeout prints no summary line and is no result: split it."  # noqa: E501

# Sentences both templates carry (whole sentences, so removing one goes red).
COMMON = [
    "Report ONCE, then stop.",
    "If the hand-back tool fails, retry the same tool once, then state the report as the final message; do not invent another channel.",  # noqa: E501
    "Use private log and scratch file names that contain your ticket number",
    "keep log paths and undo patches OUTSIDE every worktree (the scratchpad directory the session names, or a `*.log` file in the directory that holds the ticket worktrees), never in the tree: a dirty tree voids the gate's clean-tree check.",  # noqa: E501
    "Never kill a process you did not start; if a foreign process blocks you (lock, port), report it to whoever dispatched you.",  # noqa: E501
]

MERGE_ORDER = "(1) finish the fixes, (2) merge `origin/main` into your ticket branch (`git fetch origin main`, `git merge origin/main`, no rebase, no force; this is allowed and counts as the prompt's merge instruction, merging into `main` stays forbidden), (3) run the targeted tests (CLAUDE.md P6) once, on the merged tree (in a fix round after a review only the tests of the fixed lines), (4) the batch gate only when your prompt orders one (owner rule of 2026-12-07), on a clean tree, (5) hand back the head sha (the gated sha when a gate ran)."  # noqa: E501

BUILDER_ONLY = [
    "What runs, the time budget and how to run it: CLAUDE.md P6.",
    "If `main` moves after the hand-back whoever dispatched you decides whether a re-merge is needed.",
    "Never touch another ticket's worktree.",  # issue 186 (former 151), item 5
    "Anything unproven never reports success: an input that is unknown, unreadable, unresolved or unmeasured, and a subprocess that failed, yields incomplete or refused, never ok, pass or clean.",  # noqa: E501
    "Break each guard once: break every key line you added or changed, see a test go red, restore it, and report each mutation with its result in the hand-back.",  # noqa: E501
    "Name what you accept, not what you reject.",
    "A result that only notes what it could not read is incomplete, not clean.",
    "Never mutate while any run on your worktree is in progress.",
    "(every build ticket, probe both before hand-back)",
]

REVIEWER_BRIEF = ["each run with its summary line, and what you took over from the builder's runs."]

REVIEWER_ONLY = [
    "Review the full sha your prompt names in your OWN detached git worktree of that sha, never in the builder's worktree and never in a `git archive` export",  # noqa: E501
    "`git worktree add --detach <worktrees dir>/rev-<ticket>-<sha7> <sha>`; remove it at the end.",
    "restore with `git checkout -- .` after each. Never mutate a worktree while a batch gate runs on it.",
    "Judge the sha you were given. If `main` moved since, that is not a finding unless it conflicts.",
    "Never mutate while ANY run on that worktree is in progress; restore only after it has ended.",
    "If `git worktree add` fails, report it to whoever dispatched you, or use a `git init` copy with `git add -A` and a committed baseline, labelled as such in your report; never silently an export without `.git`.",  # noqa: E501
    "limit the delta to the ticket's own paths (`git diff <reviewed> <head> -- <ticket paths>`, or the commits since the reviewed sha authored for the ticket). Report a merge conflict; never resolve it.",  # noqa: E501
    "`git worktree add` and `git worktree remove` write only metadata under `.git`.",
]

PLACEHOLDERS = ["<TICKET>", "<WORKTREE>", "<MERGE INSTRUCTION>"]


def _flat(text: str) -> str:
    return " ".join(text.split())


def _read(path: Path) -> str:
    assert path.is_file(), f"{path} is missing"
    return _flat(path.read_text(encoding="utf-8"))


def _all_sentences() -> list[tuple[str, str]]:
    cases = [("builder.md", s) for s in CHECKLIST + COMMON + BUILDER_ONLY + PLACEHOLDERS]
    cases += [("reviewer.md", s) for s in CHECKLIST + COMMON + REVIEWER_ONLY + REVIEWER_BRIEF + PLACEHOLDERS]
    return cases


@pytest.mark.parametrize(("name", "tree"), [("builder.md", "<WORKTREE>"), ("reviewer.md", "<review worktree>")])
def test_template_names_the_test_command_instead_of_a_placeholder(name: str, tree: str) -> None:
    # issue 569: the lock is code, so no dispatch fills in a lock command
    text = _read(BRIEFS / name)
    assert f"test runs (CLAUDE.md P6): `python {tree}/scripts/run_tests.py <paths>`;" in text
    assert "LOCK COMMAND" not in text


@pytest.mark.parametrize(("name", "sentence"), _all_sentences())
def test_template_carries_sentence(name: str, sentence: str) -> None:
    assert sentence in _read(BRIEFS / name), f"{name} lacks: {sentence}"


def test_reviewer_worktree_rule_is_word_for_word_in_the_rule_file() -> None:
    definition = _read(AGENTS / "reviewer.md")
    for sentence in REVIEWER_ONLY:
        assert sentence in definition, sentence


def test_builder_merge_order_stands_in_the_rule_file_and_the_brief_points_to_it() -> None:
    assert MERGE_ORDER in _read(AGENTS / "builder.md")
    assert "Order before hand-back: `docs/dispatch/builder.md`, Git." in _read(BRIEFS / "builder.md")


def test_templates_do_not_override_the_agent_definitions() -> None:
    for name in ["builder.md", "reviewer.md"]:
        text = _read(BRIEFS / name)
        assert "win over this page" not in text
        assert "overrides the export rule" not in text
        assert "do not merge, do not push" not in text.lower()


def test_fail_open_checklist_has_all_items() -> None:
    text = FORK.read_text(encoding="utf-8")
    assert HEADING in text
    section = _flat(text.split(HEADING, 1)[1].split("\n## ", 1)[0])
    for marker in [
        "**Multi-unit part.**",
        "**Same reference on another sheet, and a sheet in a subfolder.**",
        "**Hidden pins and power symbols.**",
        "**`lib_name` symbols.**",
        "**Every self-check key and guard has a red test.**",
        "**No-op and refusal write nothing.**",
        "**Do not say ok when KiCad did not follow.**",
        "**Net members.**",
        "**Label scope.**",
        "**Text input classes.**",
        "**Reason and tool text are true.**",
        "**Spec guard versus base.**",
        "**Unreadable tree.**",
        "**Delete has a self-check.**",
        "**Second fail-open of the same family:**",
        "refusing everything not proven",
        "docs/dispatch/briefs/builder.md",
        "docs/dispatch/briefs/reviewer.md",
        "a call never waits for a file above its own parent",
        'must not pin "lowest" across sheets',
    ]:
        assert marker in section, marker
    assert "Five of the six" not in section


@pytest.mark.parametrize("name", ["builder.md", "reviewer.md"])
def test_brief_points_to_its_rule_file_first_and_does_not_forbid_the_push(name: str) -> None:
    text = (BRIEFS / name).read_text(encoding="utf-8")
    first = [line for line in text.splitlines() if line.strip()][1]
    assert first.startswith(f"Read `docs/dispatch/{name}` first"), first
    assert "no push" not in _flat(text)
    if name == "builder.md":
        assert "push only `ticket-<TICKET>` (CLAUDE.md P12)" in _flat(text)


# Issue 783: three reviewers stopped because no dispatch named a scratch directory.
SCRATCH = [
    "scratch directory `<SCRATCH>` (required: never dispatched unfilled)",
    "If `PLAYBOOK_SCRATCH` already names an existing directory, never overwrite it: the builders' worktrees live under it.",
    "Outside every checkout it is `<SCRATCH>`; inside one, make `<SCRATCH>` as below and set nothing.",
    "keeping what the file already holds. A running session takes it over.",
    "If the write is refused, do not work around it: dispatch with the filled field.",
    "In a cloud session `<worktrees dir>` is `<SCRATCH>/work`, and the logs go under `<SCRATCH>`.",
    "`mktemp -d /tmp/boardproof-rev-<TICKET>.XXXXXX`",
    '`{"env": {"PLAYBOOK_SCRATCH": "<SCRATCH>"}}`',
    "the uncommitted `.claude/settings.local.json` of the checkout",
    "`<SCRATCH>` is the `<scratch>` of the agent definition.",
    "If it is unfilled, not absolute, not an existing directory or inside a checkout, stop and report that.",
]


@pytest.mark.parametrize("sentence", SCRATCH)
def test_reviewer_brief_requires_a_scratch_directory(sentence: str) -> None:
    assert sentence in _read(BRIEFS / "reviewer.md"), sentence


def test_the_dispatch_rule_names_the_reviewers_scratch_directory() -> None:
    sentence = "Before it dispatches the reviewer it fills the brief's required scratch directory (`docs/dispatch/briefs/reviewer.md`, \"Scratch directory\")."  # noqa: E501
    assert sentence in _read(AGENTS / "dispatching.md")
    assert "## Scratch directory" in (BRIEFS / "reviewer.md").read_text(encoding="utf-8")


def test_the_overrides_list_the_reviewers_scratch_directory() -> None:
    text = (AGENTS / "dispatching.md").read_text(encoding="utf-8")
    section = _flat(text.split("## Overrides of the playbook", 1)[1].split("\n## ", 1)[0])
    assert "The plugin's reviewer stops without `PLAYBOOK_SCRATCH`; with the brief's filled scratch directory it does not" in section
