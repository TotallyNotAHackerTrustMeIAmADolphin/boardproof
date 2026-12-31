"""Publish-prep ticket 03a, part C: the issue workflow is written down and CLAUDE.md keeps its rules.

CLAUDE.md is critical-class text. The hard-rules block is pinned by hash (taken from the text as
merged before this ticket), so a reword of rules 1 to 3 turns this test red; every other rule of the
working convention is pinned by its opening words, in the file that holds it since issue 698.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OLD_PLANNING_DIR = "." + "scratch"  # built, so this file names no quoted path
# Changed on purpose (tidy, 2026-10-29): rule 3 names the testing doc by its path under docs/; nothing else.
# Changed on purpose (557e37c, pinned by issue 547): rule 4, the freeze of one external board, was removed
# whole; rules 1 to 3 are byte identical.
# Changed on purpose (issue 880): rule 1's sentence on how to change a file names ``write_layer.guarded`` for scripts;
# the ban on text edits and rules 2 and 3 are byte identical.
# Changed on purpose (issue 903, 6 KB): reasons shorter in rules 1 and 2 (old text: docs/HISTORY.md), rule 3 tightened in
# wording; no requirement left out.
HARD_RULES_SHA256 = "3feddba8df7d26380d4799b5162a41b05cb8b210e2b827dbb7ea5e82065a3678"


def _text(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8").replace("\r\n", "\n")


def test_hard_rules_are_byte_identical():
    text = _text("CLAUDE.md")
    block = text[text.index("## Hard rules") : text.index("## Working convention")]
    assert hashlib.sha256(block.encode()).hexdigest() == HARD_RULES_SHA256


def test_claude_md_fits_its_limit():
    # Issue 698 (owner, 2026-12-25): every session loads this file whole, again after each compaction. A rule that
    # does not fit goes to the file its reader opens anyway, and one line here names that file. Issue 903: 6 KB.
    size = len(_text("CLAUDE.md").encode("utf-8"))
    assert size <= 6000, f"CLAUDE.md has {size} bytes"


def test_every_other_working_rule_is_still_there():
    # Issue 698 cut CLAUDE.md: a rule stands in the file named here, in the same meaning.
    dispatching, workflow = "docs/dispatch/dispatching.md", "docs/WORKFLOW.md"
    for rel, opening in (
        (dispatching, "- Work a map's frontier in parallel: dispatch each unblocked, unclaimed ticket as its own session."),
        ("CLAUDE.md", "- **Every build ticket gets an adversarial review**"),
        (workflow, "- **Findings** are recorded at once: in the known facts (`docs/known-facts/`)"),
        ("CLAUDE.md", "Committing, pushing your own ticket or research branch, and landing with `LAND` need no question."),
        ("CLAUDE.md", "- **A rule that was broken once becomes a test or a hook.**"),
        ("CLAUDE.md", "- **Batch tools, not one-item-per-call.**"),
        ("CLAUDE.md", "Ask only when truly blocked"),
        ("CLAUDE.md", "A job past about 3x its expected duration is stopped and escalated."),
        ("docs/dispatch/builder.md", "Use the `mcp-builder` skill for tool schemas."),
        ("CLAUDE.md", "Nothing is merged without CLEAN."),
        # Issue 903: these left CLAUDE.md for the file their reader opens.
        ("docs/dispatch/review-rules.md", "There is no limit on the number of delta reviews"),
        ("docs/dispatch/review-rules.md", "**Each BLOCKS finding becomes a failing test before its fix;"),
        ("docs/dispatch/review-rules.md", "fixed on the ticket's branch before the merge"),
        ("CLAUDE.md", "(`docs/dispatch/review-rules.md`)"),
        ("docs/TESTING.md", "Only exit code 0 is a pass"),
        ("docs/TESTING.md", "(with the `.venv` interpreter)"),
        ("docs/HISTORY.md", "including \"mounting holes 30-90 mm off the board\" when they were not."),
        ("CLAUDE.md", "Limits, models, briefs, risk classes: `docs/dispatch/dispatching.md`."),
        ("CLAUDE.md", "pad angles are stored board-absolute"),
        ("docs/TESTING.md", "allowed skips are only those of `scripts/known-skips.toml`."),
        ("docs/TESTING.md", "A new entry in either file needs its own ticket and an adversarial review."),
        ("CLAUDE.md", "licences, downloads: `THIRD_PARTY.md`; never vendor KiCad's demos."),
        ("THIRD_PARTY.md", "A download of the jar is the pinned release, checked against the recorded SHA-256."),
        ("CLAUDE.md", "- P2: Never by hand (hard rule 1), with one exception: a test-local `.kicad_dru` under `tmp_path`."),
        ("CLAUDE.md", "Planning and tickets are public GitHub issues"),
        ("CLAUDE.md", "The batch gate (full suite,"),
        ("docs/WORKFLOW.md", "End it with the trailer lines of the session's attribution block."),
        ("docs/WORKFLOW.md", "every open owner decision gets it"),
        ("docs/WORKFLOW.md", "`QUESTION` as the first word when the session is blocked"),
        ("docs/TESTING.md", "no table of variants that take the same path"),
        ("CLAUDE.md", "Never force-push, never delete `main`, no other force operation."),
        ("CLAUDE.md", "`main` changes only in a landing: only the ticket session that got `LAND` from the manager"),
        ("CLAUDE.md", "Answer the owner in English in chat (owner, 2026-12-25)"),
        # Review 1 of issue 698, F1 and F2: the size limit invites trimming, so these lines are held too.
        ("CLAUDE.md", "**Before changing code** read `docs/CONTEXT.md` (glossary), `docs/ARCHITECTURE.md` up to \"Known facts and gotchas\" (search `docs/known-facts/`"),
        ("CLAUDE.md", "`docs/ROADMAP.md`, and of `docs/TESTING.md` the acceptance gate section and the sections your change touches."),
        ("CLAUDE.md", "**In a ticket session** also `docs/WORKFLOW.md`, `docs/dispatch/builder.md` and `docs/dispatch/review-rules.md`."),
        ("CLAUDE.md", "Human-only: logins and credentials; a pull request on another project or a comment on another person's thread "
                      "(filing an issue is allowed); spending (no paid GitHub)."),
        ("CLAUDE.md", "Unknown, absent, unparsed or unreachable means incomplete, never pass."),
        ("CLAUDE.md", "A measurement is reported as it is, a failure too; no re-run to improve an outcome"),
        ("docs/TESTING.md", "never fill the slot; no re-run to improve an outcome; Freerouting is reported UNAVAILABLE rather than invented."),
        ("docs/TESTING.md", "| Agent shells: force pushes, deleting `main`, switching the pre-push guard off | `scripts/git_guardrails.py`"),
        (dispatching, "- **critical:** `verify_board.py`, `gate_state.py`, `kicad_cli.py`, `rung_runner.py`, `rung_backends.py`, "
                      "`autonomy_run.py`, `autonomy_protocol.json`, `input_prep.py`, `schematic_import.py`, `board_rules.py`, "
                      "`board_outline.py`, `silk_minimums.py`, `pour_step.py`, `routers/kicad_routing_tools.py`, the tool registrations in "
                      "`server.py`, anything that mutates a `.kicad_*` file, and text an LLM reads at runtime"),
        (workflow, "the test counts and the known reds that failed."),
        ("docs/dispatch/builder.md", "in full in `docs/TESTING.md`, \"How agents run tests\""),
    ):
        assert opening in _text(rel), (rel, opening)


def test_claude_md_answers_every_question_of_the_playbook_and_names_real_places():
    # Issue 698: other files cite "CLAUDE.md P<n>", so each number keeps its line, and each file and quoted
    # section a line names exists.
    text = _text("CLAUDE.md")
    answered = {int(n) for line in text.splitlines() if re.match(r"- P\d", line)
                for n in re.findall(r"P(\d+)", line.split(": ", 1)[0])}
    assert answered == set(range(1, 18))
    paths = set(re.findall(r"`((?:docs|scripts|src)/[\w./-]+)`", text))
    assert len(paths) > 15 and [p for p in paths if not (ROOT / p).exists()] == []
    sections = re.findall(r'`(docs/[\w./-]+\.md)`, "([^"]+)"', text)
    assert len(sections) >= 8
    for rel, title in sections:
        headings = [line for line in _text(rel).splitlines() if re.match(r"#|\*\*", line)]
        assert any(title in line for line in headings), (rel, title)


def test_claude_md_points_to_the_issue_workflow_and_not_to_scratch():
    text = _text("CLAUDE.md")
    assert "`docs/WORKFLOW.md`" in text
    assert "scripts/issues.py" in text
    assert OLD_PLANNING_DIR not in text
    assert "Planning runs through Wayfinder" not in text


def test_workflow_doc_states_the_convention():
    text = _text("docs/WORKFLOW.md")
    for phrase in (
        "one issue labelled `map`",
        "`build`", "`research`", "`decision`", "`task`",
        "`critical`", "`parked`", "`needs-owner`",
        "`Blocked by #n`",
        "open or closed",
        "reviewed (full) sha",
        "BLOCKS",
        "FOLLOW-UP",
        "with no limit on the number of rounds",
        "nothing is merged without CLEAN",
        "BOARDPROOF_FORBIDDEN_FILE",
        "BOARDPROOF_ALLOW_UNCHECKED",
        "--no-identity-check",
        "which is not a pass",
        "`BOARDPROOF_REPO`",
        "run `label-sync` first",
        "formerly build ticket",
    ):
        assert phrase in text, phrase
    assert OLD_PLANNING_DIR not in text


def test_agent_rules_and_claude_md_do_not_send_readers_to_scratch():
    # Issue 155: the agent rules moved to docs/dispatch, the project's answers into CLAUDE.md.
    rules = ("docs/dispatch/builder.md", "docs/dispatch/reviewer.md", "docs/dispatch/researcher.md",
             "docs/dispatch/review-rules.md", "docs/dispatch/dispatching.md", "docs/dispatch/briefs/builder.md",
             "docs/dispatch/briefs/reviewer.md")
    for rel in rules:
        assert OLD_PLANNING_DIR not in _text(rel), rel
    claude = _text("CLAUDE.md")
    assert "scripts/issues.py show <n>" in _text("docs/dispatch/builder.md")
    assert "Planning and research tickets need no worktree" in _text("docs/dispatch/dispatching.md")  # moved by issue 698
    for text in (claude, *(_text(rel) for rel in rules)):
        assert "Files, not GitHub" not in text
        assert "tickets in `.scratch/" not in text
    # The Answer is an issue comment, not a file (the plugin's builder says it too; the project's
    # own rule is pinned here so a submodule bump cannot change it).
    builder = " ".join(_text("docs/dispatch/builder.md").split())
    assert "post it as a comment on the issue" in builder
    assert "Answer is an issue comment, not a file" in builder


def test_contributing_names_the_submodule_fetch():
    text = " ".join(_text("CONTRIBUTING.md").split())
    assert "`git submodule update --init` fetches `docs/playbook`" in text


def test_the_project_skills_are_all_named_where_the_extra_skills_are_listed():
    # Issue 903: P16 in full named five of the six project skills.
    p16 = next(line for line in _text("docs/dispatch/dispatching.md").splitlines() if line.startswith("- P16:"))
    skills = sorted(path.parent.name for path in (ROOT / ".claude" / "skills").glob("*/SKILL.md"))
    assert [name for name in skills if f"`{name}`" not in p16] == []
