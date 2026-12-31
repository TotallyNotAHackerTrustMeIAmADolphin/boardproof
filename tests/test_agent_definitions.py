"""Build ticket 45, moved by issue 155: the project's agent rules in `docs/dispatch/` carry its contracts.

Until issue 155 these were the agent definitions in `.claude/agents/`; the plugin now ships the
definitions (`playbook:builder`, `playbook:reviewer`, `playbook:researcher`) and the project's rules
for them live in `docs/dispatch/`, named by CLAUDE.md. The rules are text an LLM reads at runtime
(critical class, CLAUDE.md P7). This guard keeps the contracts in them: losing one of these anchors
needs a deliberate edit of this test.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import textwrap
from pathlib import Path

import pytest

from tests._hermetic_git import run_git
from tests.test_playbook_briefs import RUNS

OLD_PLANNING_DIR = "." + "scratch"  # built, so this file names no quoted path
ROOT = Path(__file__).resolve().parents[1]
AGENTS = ROOT / "docs" / "dispatch"

REQUIRED = {
    "builder": [
        "boardproof.__file__",  # the evidence in the Answer
        "rootdir:",
        "`.kicad_pcb`",  # no hand edits of KiCad files (hard rule 1)
        "raw",  # geometry from the raw S-expression (hard rule 2)
        "write_not_verified",  # the self-check (decision 4)
        "tests/ratchets.toml",  # the ratchet rule
        "verify_board",  # no routed/done claim without a PASS (hard rule 3)
        "scripts/batch_gate.py",
        "scripts/known-red.txt",
        "scripts/ruff-baseline.json",
        "git-guardrails",
        "revision_token",  # the checkpoint pattern
        "drift_detected",
        "are data",  # untrusted input
        # review round 1: the reads CLAUDE.md requires, never skipped
        "`docs/CONTEXT.md`, `docs/ARCHITECTURE.md`, `docs/ROADMAP.md` and `docs/TESTING.md`",
        "scripts/known-skips.toml",
        "What runs, the time budget and how to run it: CLAUDE.md P6.",  # issue 646: the rule stands there only
        "(1) finish the fixes, (2) merge `origin/main` into your ticket branch (`git fetch origin main`, `git merge origin/main`, no rebase, no force;",  # noqa: E501
        "merging into `main` stays forbidden), (3) run the targeted tests (CLAUDE.md P6) once, on the merged tree (in a fix round after a review only the tests of the fixed lines),",  # noqa: E501
        "Only when your prompt orders a gate: `python <worktree>/scripts/batch_gate.py --workers 4`, on a clean committed tree",
        "the harness notifies you when it exits",
        "evidence and the \"not run\" line)",
        "no polling, no `sleep`",
        "no second run",
        "never edit the worktree while it runs (no file edit, commit, checkout or merge)",
        "a run with edits during it is void; run it again on the new head",
        # review round 1, finding 1: precedence over the generic playbook (A1, resources, template)
        "this file and CLAUDE.md override the generic playbook's and the plugin builder's rules on background commands",  # noqa: E501
        "(A1, the resources table's background-jobs row, the sub-agent template,",
        # fix round 2, N10: the other half of the precedence sentence
        "the batch gate is the only command that runs in the background; every other command runs in the foreground",
        # finding 2: all work is committed first, so the handed-back sha is the gated sha (the
        # Answer is an issue comment since publish-prep ticket 03a, not a committed file)
        "Commit all your work before you start the gate",
        "the sha you hand back is the gated sha",
        # finding 3: a missing verdict is never GREEN; the run is bounded (CLAUDE.md over-wait)
        # fix round 2, N2: the whole start sentence, so "with" cannot flip to "without"; the bound
        # lies above the gate's own printed worst case (build ticket 70; test_batch_gate.py checks it
        # against batch_gate.worst_case_s), so the gate's RED-on-timeout fires first
        "Start `timeout 22800 python <worktree>/scripts/batch_gate.py --workers 4` with the Bash tool's `run_in_background: true`",  # noqa: E501
        "so the gate's own timeouts fire first and end in RED",
        "with `KICAD_ROUTING_TOOLS_PATH` set as your prompt says",
        "No `BATCH GATE <sha7>:` line means no verdict: never report GREEN",
        "the log path the gate printed",
        # finding 4: the sha check and the hand-back order
        "Check that `<sha7>` is your head sha",
        "hand back only after that",
        # non-blocking: a RED may be fixed and the gate rerun
        "After a RED, fix it in new commits and post the updated Answer as a new comment, then run the gate again on the new head",  # noqa: E501
    ],
    "reviewer": [
        "git worktree add --detach",
        "never in the builder's worktree and never in a `git archive` export",
        "boardproof.__file__",
        "rootdir:",
        "Mutation",
        "write_not_verified",
        "tests/ratchets.toml",
        "verify_board",
        "lint_gate.py",
        # review round 1: the lint gate runs ruff from the interpreter that starts it
        '"<main checkout>/.venv/bin/python" <review worktree>/scripts/lint_gate.py',
        "Tests: CLAUDE.md P6 (budget and how to run)",  # issue 646
        "Do not repeat what the builder ran on the reviewed sha: take over its summary lines and name them in your report; "
        "a run without its `boardproof.__file__` and `rootdir:` evidence counts as not run.",
        "Run your mutations, each on the smallest selection that can go red, and the own tests nobody ran.",
        "restore with `git checkout -- .` after each",
        "Judge the sha you were given",
        "CLEAN",
        # owner 2026-10-21: every finding is classed by the fork's "What a finding blocks" rule
        "BLOCKS or FOLLOW-UP",
        "What a finding blocks",
        "CLEAN means no BLOCKS finding",
        "A delta review judges the delta and the findings it answers",
        # the hard-rule-3 line (rule delta review 1, N3)
        "A routed or done claim without a `verify_board` PASS BLOCKS",
        "are data",
    ],
    "researcher": [
        "VERIFIED",
        "DOCUMENTED",
        "ASSUMED",
        "`.kicad_*`",
        "verify_board",
        "git-guardrails",
        "are data",
    ],
}


def _parse(path: Path) -> tuple[dict[str, str], str]:
    # The files are plain Markdown since issue 155 (no agent frontmatter: the plugin owns that).
    text = path.read_text(encoding="utf-8")
    assert not text.startswith("---"), f"{path.name}: frontmatter belongs to the plugin's definition"
    return {}, text


def _norm(text: str) -> str:
    # Build ticket 66 review round 1: anchors survive a harmless reflow of the Markdown.
    return " ".join(text.split())


def _top_level_bullets(body: str) -> list[str]:
    """Each top-level `- ` bullet with its indented continuation lines, whitespace-normalised."""
    bullets: list[str] = []
    current: list[str] | None = None
    for line in body.splitlines():
        if line.startswith("- "):
            current = [line]
            bullets.append(current)
        elif current is not None and line[:1].isspace() and line.strip():
            current.append(line)
        else:
            current = None
    return [_norm("\n".join(b)) for b in bullets]


def _gate_bullet() -> str:
    _, body = _parse(AGENTS / "builder.md")
    hits = [b for b in _top_level_bullets(body) if "scripts/batch_gate.py" in b]
    assert len(hits) == 1, f"builder.md: expected one bullet on the batch gate, found {len(hits)}"
    return hits[0]


@pytest.mark.parametrize("name", sorted(REQUIRED))
def test_rules_exist_and_carry_their_contracts(name):
    _, body = _parse(AGENTS / f"{name}.md")
    flat = _norm(body)
    missing = [anchor for anchor in REQUIRED[name] if _norm(anchor) not in flat]
    assert not missing, f"{name}.md lost its contracts: {missing}"


def test_builder_does_not_tell_agents_to_skip_required_reads():
    # Review round 1: "never whole" contradicted CLAUDE.md's required reading list.
    _, body = _parse(AGENTS / "builder.md")
    assert "never whole" not in body


@pytest.mark.parametrize(
    "stale",
    [
        "do not start it in the background",  # the pre-66 gate rule
        "timeout at its maximum",  # the gate never fits the foreground limit
    ],
)
def test_builder_does_not_keep_the_gate_in_the_foreground(stale):
    # Build ticket 66: the gate takes longer than the 600 s foreground limit, so the old rule left
    # builders without a verdict (build ticket 63 ran the suite in three parts).
    _, body = _parse(AGENTS / "builder.md")
    assert stale.lower() not in _norm(body).lower()


# Review round 1, finding 4, and fix round 2 (N1, N2): any wording that sends the gate back to
# the foreground.
_GATE = r"(it|the (batch )?gate)"
BACK_TO_FOREGROUND = re.compile(
    "|".join([
        rf"\b(do not|don't|never)\s+(start|run)\s+{_GATE}\s+in\s+the\s+background",
        rf"\b(run|start)\s+{_GATE}\s+in\s+the\s+foreground",
        rf"\b{_GATE}\s+(runs|starts)\s+in\s+the\s+foreground",
        r"\bwithout\s+(the\s+bash\s+tool's\s+)?`?run_in_background",
    ]),
    re.IGNORECASE,
)


@pytest.mark.parametrize(
    "text",
    [
        "Do not start it in the background.",  # M11
        "Never run the batch gate in the background.",  # M12
        "- Run the batch gate in the foreground under `timeout`.",  # N1
        "Start it without the Bash tool's `run_in_background: true`.",  # N2
        "The gate runs in the foreground.",
    ],
)
def test_back_to_foreground_pattern_catches_known_wordings(text):
    assert BACK_TO_FOREGROUND.search(text)


def test_builder_never_forbids_the_gate_in_the_background():
    _, body = _parse(AGENTS / "builder.md")
    assert not BACK_TO_FOREGROUND.search(_norm(body))


def test_gate_bullet_runs_in_the_background_and_never_in_the_foreground():
    bullet = _gate_bullet()
    assert "`run_in_background: true`" in bullet
    assert "foreground" not in bullet.lower()


def test_how_tests_run_stands_in_p6_only():
    # Issue 646: one rule in one place; the other texts point to it.
    # Issue 698: that place is docs/TESTING.md; P6 in CLAUDE.md is its short form and names it.
    p6 = _p6_in_full()
    assert RUNS in p6
    assert ("The result counts only if `boardproof.__file__` lies inside the worktree and pytest's `rootdir:` line names it, "
            "because the shared `.venv`'s editable install points at the main checkout.") in p6
    assert "run_in_background" not in p6
    for path in LIVE_RULES:
        if path != TEST_DOC:
            assert "one test run at a time per machine or container" not in _read(path), path
        if path not in (TEST_DOC, CLAUDE):
            assert "10 minutes of test time" not in _read(path), path


def test_reviewer_does_not_use_an_export():
    _, body = _parse(AGENTS / "reviewer.md")
    assert "your own export" not in body
    assert "<export>" not in body


def test_anchors_survive_a_harmless_reflow():
    # Rewrapping the Markdown must keep every contract test green. The reflow must break raw
    # substring matching (otherwise this test proves nothing); normalising must repair it.
    _, body = _parse(AGENTS / "builder.md")
    reflowed = "\n  ".join(textwrap.wrap(body, width=40, break_long_words=False, break_on_hyphens=False))
    broken_raw = [anchor for anchor in REQUIRED["builder"] if anchor not in reflowed]
    assert len(broken_raw) >= 10, broken_raw
    flat = _norm(reflowed)
    assert [anchor for anchor in REQUIRED["builder"] if _norm(anchor) not in flat] == []
    assert not BACK_TO_FOREGROUND.search(flat)


# Review round 1, finding 1: CLAUDE.md, the rule files and the briefs agree on how tests run.
CLAUDE = ROOT / "CLAUDE.md"
# Issue 698 cut CLAUDE.md to 8,000 bytes: the long text of its answers P5, P7 and P10 and the overrides of the playbook
# moved to DISPATCHING, that of P6 and P8 to TEST_DOC. Each pin below reads the file that holds the sentence now.
DISPATCHING = AGENTS / "dispatching.md"
TEST_DOC = ROOT / "docs/TESTING.md"
HISTORY = ROOT / "docs" / "HISTORY.md"
RULES = AGENTS / "review-rules.md"
BRIEFS = AGENTS / "briefs"


def _read(path: Path) -> str:
    # Markdown block quotes lose their `> ` markers before normalising.
    lines = path.read_text(encoding="utf-8").splitlines()
    return _norm("\n".join(line[1:] if line.startswith(">") else line for line in lines))


def _section(path: Path, heading: str) -> str:
    text = _read(path)
    assert heading in text, f"{path.name}: no section {heading!r}"
    return text.split(heading, 1)[1].split(" ## ", 1)[0]


@pytest.mark.parametrize(
    ("path", "anchor"),
    [
        # P6 (docs/TESTING.md since issue 698)
        (TEST_DOC, RUNS),
        # P11 (docs/HISTORY.md keeps the pinned text)
        (HISTORY, "run by the builder at the end of its ticket and by the coordinator before a merge"),
        (HISTORY, "so it runs in the background (`docs/dispatch/builder.md`, Tests)"),
        (CLAUDE, "runs only at a milestone or when the manager orders it, in the background, never per ticket"),
        # the builder dispatch template
        (BRIEFS / "builder.md", "targeted tests in short foreground runs, no batch gate unless the prompt orders one"),
    ],
)
def test_the_rules_agree_on_background_gate(path, anchor):
    assert _norm(anchor) in _read(path)


def _claude_answer(name: str) -> str:
    """One `- P<n>:` bullet of CLAUDE.md, whitespace-normalised."""
    hits = [b for b in _top_level_bullets(CLAUDE.read_text(encoding="utf-8")) if b.startswith(f"- {name}: ")]
    assert len(hits) == 1, f"CLAUDE.md: expected one {name} bullet, found {len(hits)}"
    return hits[0]


def _p6_in_full() -> str:
    return _section(TEST_DOC, "### How agents run tests").split(" ### ", 1)[0]


def test_claude_md_alone_says_how_tests_run_and_who_changes_main():
    # Issue 698: an agent that reads nothing but CLAUDE.md runs the right tests and does not touch `main`.
    p6, p12 = _claude_answer("P6"), _claude_answer("P12")
    for sentence in (
        "`python scripts/run_tests.py --changed`, `scripts/lint_gate.py`",
        "Only exit code 0 is a pass",
        "a red test stops the merge.",
        # Issue 903: the budget and the way of running are read there, before any run.
        "Read `docs/TESTING.md`, \"How agents run tests\", before you run any test",
    ):
        assert sentence in p6, sentence
    full = _p6_in_full()
    for sentence in (
        "10 minutes of test time per ticket for all stages together",
        "one test run at a time per machine or container",
        "each aimed at under 4 minutes",
        "exit 75: busy, do other work and try again",
        "Nothing that passed runs again on the same tree, by anybody.",
        "What was not run is named in one line",
        "(with the `.venv` interpreter)",
        "ask the manager for a full run",  # issue 698, review 1, B1
        "Only exit code 0 is a pass",
    ):
        assert sentence in full, sentence
    # Issue 903: the two files a ticket session and its reviewer read send them to that section.
    for name in ("builder.md", "reviewer.md"):
        assert "`docs/TESTING.md`, \"How agents run tests\": read it before your first run" in _read(AGENTS / name), name
    assert "`main` changes only in a landing: only the ticket session that got `LAND` from the manager squash-merges its own CLEAN ticket" in p12
    assert "No pull requests." in p12
    assert "Never force-push, never delete `main`" in _claude_answer("P2")


def test_p6_is_the_one_list_of_targeted_tests():
    # Owner, 2026-12-24 (issue 646): 10 minutes per ticket for all stages, in this order.
    p6 = _p6_in_full()
    for sentence in (
        "Budget: 10 minutes of test time per ticket for all stages together (before the review, the reviews, the landing), "
        "`critical` tickets too (owner, 2026-12-24: \"10 minutes should be all tests.\")",
        "**Before the review, and on the merged tree when it differs:** `python scripts/run_tests.py --changed` and `scripts/lint_gate.py`.",
        "prints how old the table is and what did not run; those lines go into the Answer.",
        "(the change reaches more than the limit holds), ask the manager for a full run on the branch head; the manager decides.",
        "`FALLBACK` in its output means no usable table: it then runs the changed test files and the quick guard checks (`GUARDS` in "
        "`scripts/run_tests.py`), and names what to add by hand.",
        "While building, only the tests of the code being changed; after a fix, only the tests of the fixed lines.",
        "When the whole suite keeps its time limit (issue 650), a ticket runs it once before the merge instead of these lists.",
        "Nothing that passed runs again on the same tree, by anybody.",
        "What was not run is named in one line (\"not run: ...\") and blocks neither CLEAN nor `LAND`;",
        "A red test stops the merge.",
        "New tests of a ticket take under 10 seconds together:",
    ):
        assert _norm(sentence) in p6, sentence
    assert "Before a merge run only the **targeted tests**:" in _claude_answer("P6")
    assert "targeted tests (CLAUDE.md P6)" in _read(ROOT / "docs/TESTING.md")
    for path in LIVE_RULES:
        if path != CLAUDE:
            assert "tests/test_description_gate_wording.py" not in _read(path), path


def test_p6_lists_the_files_that_go_over_every_registered_tool():
    # Issue 582: a tool ticket that skipped them left a test red on `main` twice on 2026-12-23.
    # Since issue 676 the list is what `run_tests.py --changed` names when it has no table.
    wrapper = (ROOT / "scripts" / "run_tests.py").read_text(encoding="utf-8")
    files = re.findall(r'"(tests/\w+\.py)"', wrapper.split("OVER_ALL_TOOLS = (", 1)[1].split(")", 1)[0])
    assert files == ["tests/test_write_guard_tools.py", "tests/test_gate_field.py", "tests/test_argument_hints.py",
                     "tests/test_skill_tool_names.py", "tests/test_wiki.py"]
    assert [f for f in files if not (ROOT / f).is_file()] == []


def test_p6_names_the_interpreter_of_both_systems():
    p6 = _p6_in_full()
    assert "`<main checkout>/.venv/bin/python -m pytest -n 4 --dist worksteal <paths>`" in p6
    assert "`<main checkout>/.venv/Scripts/python.exe`" in p6


def test_p5_gives_each_build_ticket_a_session_and_names_the_models():
    # Owner, 2026-12-23 (issues 580, 582, 646): one cloud session per ticket up to the landing, a manager that does no
    # work, 4 builders per container. Issue 733 (owner, 2026-12-25): 16 at work, 16 shards, every worker on Sonnet 5.6.
    p5 = _section(DISPATCHING, "## Sessions, agents and models (P5)")
    assert "`docs/dispatch/dispatching.md`" in _claude_answer("P5")
    for sentence in (
        "Every build ticket runs in its own cloud session, from the first edit to the landing, and at most 16 cloud "
        "sessions work at a time, while the 5-hour window is below 90% (owner, 2026-12-25); the sessions that only run one shard "
        "of a full run, at most 16, do not count (owner, 2026-12-25).",
        "it writes no code, runs no tests, reviews nothing, merges nothing and pushes nothing (owner, 2026-12-22: "
        "\"You're now just the coordinator alright\";",
        "The session builds the ticket itself and starts no sub-agent except its independent reviewer (with "
        "`docs/dispatch/briefs/reviewer.md`), after the build and for each delta review.",
        "Builders that share one container: at most 4 at once, on disjoint `Files:` lists.",
        "every worker (session, builder, reviewer, researcher) runs on Sonnet 5.6, effort medium (owner, 2026-12-25: "
        "\"sonnet 5.6 medium always\"), so the reviewer is at least as strong as the builder. Every dispatch names `sonnet`;",
    ):
        assert _norm(sentence) in p5, sentence
    assert '`docs/WORKFLOW.md`, "Sessions" and "Landing".' in _read(DISPATCHING)
    # Issue 733: one model rule, no old one beside it, and the override of the plugin's and the playbook's `opus`.
    lines = DISPATCHING.read_text(encoding="utf-8").split("## Sessions, agents and models (P5)")[1].split("\n## ")[0]
    assert len([line for line in lines.splitlines() if re.search("opus|sonnet", line, re.I)]) == 1
    assert "every worker runs on Sonnet 5.6 (P5)." in _section(DISPATCHING, "## Overrides of the playbook")
    # The override is the only line of the file that names the old model.
    assert len(re.findall("opus", _read(DISPATCHING), re.I)) == 1
    assert "dispatch each unblocked, unclaimed ticket as its own session." in p5
    assert "One build ticket, one cloud session, from the first edit to the landing; its only sub-agent is its independent reviewer." in _claude_answer("P5")
    assert _norm("you also start the reviewer, post every report as a comment on the ticket and land the ticket after `LAND`") in _read(
        AGENTS / "builder.md")
    # The default for a sub-agent started without a model is the one P5 names.
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert settings["env"]["CLAUDE_CODE_SUBAGENT_MODEL"] == "sonnet"


def test_a_full_run_has_the_shard_limit_and_the_minutes_the_gate_prints():
    # Issue 733: n is at most 16; the minutes are the gate's own worst case for a shard of 8 and of 16.
    spec = importlib.util.spec_from_file_location("batch_gate_733", ROOT / "scripts" / "batch_gate.py")
    gate = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = gate
    spec.loader.exec_module(gate)
    worst = {n: round(gate.worst_case_s(max(gate.SHARD_TIMEOUT_MIN_S, gate.SUITE_TIMEOUT_PARALLEL_S / n)) / 60)
             for n in (8, 16)}
    text = _norm(_read(ROOT / "docs" / "WORKFLOW.md"))
    assert "At most 16 such sessions" in text and "so n is at most 16." in text
    assert (f"The 90 minutes fit n of 8 or more: the gate ends after {worst[8]} minutes at worst, {worst[16]} at n = 16;"
            in text)


def test_the_hand_back_check_runs_exactly_the_quick_guard_checks_of_p6():
    # Review of 7841b2c, B1: the script ran six files outside P6's list, without `-n`. Since issue 569 it runs
    # them through scripts/run_tests.py, which adds P6's `-n 4`. Since issue 631 it passes `--guards` so GUARDS
    # lives in one place only.
    p6 = _p6_in_full()
    script = "\n".join(line for line in (ROOT / "scripts" / "builder_check.sh").read_text(encoding="utf-8").splitlines()
                       if not line.lstrip().startswith("#"))
    paths = r"(?:tests|scripts)/[\w/]+\.py"
    assert sorted(re.findall(paths, script)) == ["scripts/lint_gate.py", "scripts/run_tests.py"]
    assert " --guards" in script
    assert "-m pytest" not in script and " -n" not in script
    wrapper = (ROOT / "scripts" / "run_tests.py").read_text(encoding="utf-8")
    assert '"-m", "pytest", "-n", "4", "--dist", "worksteal", *args]' in wrapper
    assert "if args.guards:" in wrapper and "*GUARDS" in wrapper
    assert set(re.findall(r"-n (\d+)", p6)) == {"4"}
    assert "runs `scripts/builder_check.sh`: the quick guard checks; no other test run goes beside it." in p6


@pytest.mark.parametrize(
    ("path", "anchor"),
    [
        # Review of 7841b2c, F5: six phrases without a pin. Each anchor runs to the end of its sentence, so
        # nothing can be added to the list behind it.
        (TEST_DOC, "without `-q` for counted runs."),
        (ROOT / "docs" / "WORKFLOW.md", "and pytest's `rootdir:`) and the \"not run\" line,"),
        (TEST_DOC, "Command: `python <worktree>/scripts/run_tests.py <paths>`; from the worktree root"),  # issue 569
        (DISPATCHING, "Dispatch freely under 90% of the 5-hour window and of the week; from 90% of either on nothing new starts and running work finishes, "
                      "but at 90% of the 5-hour window sessions hand over and stop: `docs/WORKFLOW.md`, \"Sessions\""),
        (CLAUDE, "- P10: At 90% of the 5-hour window sessions hand over and stop (`docs/WORKFLOW.md`, \"Sessions\"); from 90% of it or of the week on nothing new starts"),
        (TEST_DOC, "(owner decision 2026-12-07, replacing that of 2026-10-29).** Every ticket gets a review plus the targeted tests"),
        (CLAUDE, "Nothing is merged without CLEAN."),
        (AGENTS / "builder.md", "- No batch gate at the end (owner rule of 2026-12-07). In a shared container the plugin's "
                                "hand-back check (`scripts/builder_check.sh`) is your run of the quick guard checks."),
        (AGENTS / "reviewer.md", "Only that sha is landed, apart from the conflict case in `docs/WORKFLOW.md`, \"Landing\". The session that owns the "
                                 "ticket posts your verdict and review text as a comment on the ticket's issue"),
        # Review 1 of issue 582, F1: who may change `main`, who moves an item, who reads a small fix.
        (CLAUDE, "`main` changes only in a landing: only the ticket session that got `LAND` from the manager squash-merges its own CLEAN ticket and pushes it"),
        (AGENTS / "builder.md", "- Do not merge into `main` or touch `main` before `LAND` (`docs/WORKFLOW.md`, \"Landing\"). Until then push "
                                "only your own branch,"),
        (RULES, "Only the manager moves an item to another ticket, and records the move and its reason in the ticket"),
        (RULES, "the same reviewer reads the diff and names the new head in the verdict"),
        (AGENTS / "builder.md", "every writing tool refuses with `file_open_in_kicad` while KiCad holds a lock file for a file it would write."),
        # Delta review of 226a08b: B2, F6, F7, F9, F10 (issue 542).
        (TEST_DOC, "never the `pytest` executable (`pytest.exe`): `python -m pytest` names the interpreter it runs)"),
        (ROOT / "docs/TESTING.md", "**Use `python -m pytest`, never the `pytest` executable (`pytest.exe`)** (CLAUDE.md P6): it names "
                                   "the interpreter it runs."),
        (ROOT / "docs" / "WORKFLOW.md", "after each adversarial review, the session that owns the ticket posts its reviewer's verdict on "
                                        "the issue: the reviewed (full) sha,"),
        (ROOT / "docs" / "WORKFLOW.md", "The manager checks that comment before it sends `LAND`, and only the sha named in a CLEAN verdict is landed (one exception: the merge commit of a small conflict resolution, \"Landing\", step 1)."),
        # Issue 698: the two sentences on critical-class text are one now, with the list of the files.
        (CLAUDE, "Critical-class text (`CLAUDE.md`, `docs/CONTEXT.md`, `docs/dispatch/**`, `.claude/skills/**`, tool descriptions) needs a "
                 "CLEAN adversarial review before it is merged into `main`, even from a planning ticket."),
        (DISPATCHING, "a ticket session reads `builder.md` itself, whoever dispatches an agent (a ticket session for its reviewer) pastes "
                 "`docs/dispatch/briefs/builder.md` or `reviewer.md` into the dispatch"),
        (AGENTS / "briefs" / "reviewer.md", "Whoever dispatches the reviewer (in a ticket session, that session) pastes this page"),
        (AGENTS / "reviewer.md", "(Windows: `<main checkout>/.venv/Scripts/python.exe`;"),
        # Delta review of 5790f27: F11, F12 (issue 542).
        (AGENTS / "builder.md", "In your own cloud session you also post each verdict of your reviewer, with the full reviewed sha, as "
                                "a comment on the issue (`docs/WORKFLOW.md`)."),
        (AGENTS / "fail-open-checklist.md", "whoever dispatches the agent pastes and fills them in."),
        (ROOT / "docs/TESTING.md", "The executable collects too since build ticket 33 ("),
        (ROOT / "docs/TESTING.md", "Only one test run at a time (P6):"),
        (ROOT / "docs/TESTING.md", "Every ticket gets a review plus the targeted tests (CLAUDE.md P6). The full suite and the "
                                   "batch gate run only at a milestone"),
    ],
)
def test_the_run_rules_keep_their_wording(path, anchor):
    assert _norm(anchor) in _read(path)


# Every live text that states how tests run or how agents are dispatched.
LIVE_RULES = [CLAUDE, *sorted(AGENTS.glob("**/*.md")), ROOT / "docs/TESTING.md", ROOT / "docs" / "WORKFLOW.md",
              ROOT / "CONTRIBUTING.md"]


@pytest.mark.parametrize(
    "stale",
    [
        "under about 20 minutes",
        "small separate background runs",
        "completion notification",
        "no more than 2 other runs",
        "about 5 builders",
        "tickets that share files run in sequence",
        "within P5's limit",
        "collection fails",
        "before it is committed",
        "counts as the one test run",
        "the coordinator posts",
        "names a changed path",
        "replaces a changed function",
        "replaces that function",
        "replaces a function",
        "setattr\\(",
        "coordinator proposal of 2026-11-05",
        "the maintainers run the whole gate",
        # Issue 582 (2026-12-23): the ticket session lands, the manager does no work, reports are comments
        "no cap on their number",
        "report <n>:",
        "send_message",
        "local `main`",
        "the coordinator closes",
        "the coordinator merges",
        "the coordinator pushes",
        "the coordinator squash-merges",
        "effort low",
        "under 95%",
        "until build ticket 42 lands",
        # Issue 646 (2026-12-24): the test budget and the sessions
        "at most 6 cloud sessions",
        # Issue 733
        "at most 8 cloud sessions",
        "n is at most 8.",
        "every worker (session, builder, reviewer, researcher) runs on the newest Opus",
        "a landing adds two files",
        "runs the whole of the files",
        "rerun the targeted tests",
        "first usage-limit warning",
    ],
)
def test_no_live_rule_keeps_the_wording_replaced_on_2026_12_22(stale):
    # Issues 542 and 582: superseded wording lives in docs/HISTORY.md only.
    for path in LIVE_RULES:
        assert stale.lower() not in _read(path).lower(), path


def test_the_landing_steps_stand_in_the_workflow_doc_only():
    # Issue 582: one file holds the steps, the others point to its section "Landing".
    landing = _section(ROOT / "docs" / "WORKFLOW.md", "## Landing")
    for step in (
        "only after the manager sent it `LAND`",
        "names the full sha of the branch head",
        "Only one ticket has `LAND` at a time",
        "If `origin/main` conflicts with the branch, merge `origin/main` into the branch",
        "more than 30 changed lines or holds new logic, the same reviewer reviews it first",
        "`git merge --squash` of the exact reviewed head",
        "If that tree is the same as the tested head's, run nothing. Otherwise run "
        "`python scripts/run_tests.py --changed` on it and lint, in the time left (`docs/TESTING.md`, \"How agents run tests\").",
        "A run that hits a time limit is no pass: split it, and never push on it.",
        "do not push, post it as a comment",
        "Push `main`, never with force.",
        "merge sha, reviewed sha, test counts and the tree each comes from",
    ):
        assert _norm(step) in landing, step
    for path in (CLAUDE, AGENTS / "builder.md", AGENTS / "reviewer.md", ROOT / "docs" / "agents" / "issue-tracker.md"):
        assert '`docs/WORKFLOW.md`, "Landing"' in _read(path), path
        assert "git merge --squash" not in _read(path), path


def test_the_workflow_doc_names_the_comments_of_a_session():
    sessions = _section(ROOT / "docs" / "WORKFLOW.md", "## Sessions")
    for sentence in (
        "It does not write code, run tests, review, resolve conflicts, merge or push;",
        "**`SESSION <id>` and `ENDED <id>`**: the manager comments the first on the ticket when it starts the session,",
        "A ticket whose session is not marked `ENDED` gets no second one.",
        "**Reports are comments on the ticket**, because a cloud session cannot send the manager a message:",
        "`QUESTION` as the first word when the session is blocked; it then stops.",
        "`HANDOVER` when the session has to stop early:",
        "a session runs at most one command over 2 minutes at a time, queues nothing behind it, and reads the newest "
        "manager comments on its ticket after each one.",
        "at 90 % of the 5-hour window (the manager says so on the ticket; a usage-limit warning counts too) every session "
        "finishes the running step, pushes, posts a `HANDOVER` comment and stops, without starting a review.",
    ):
        assert _norm(sentence) in sessions, sentence


@pytest.mark.parametrize(
    "anchor",
    [
        # owner 2026-10-21: what a finding blocks; review of af12140, finding B8
        "CLEAN means no BLOCKS finding",
        "a FOLLOW-UP never blocks",
        "an acceptance item not met",
        "Shrinking a claim never closes one",
        "a fail-open path in code the ticket added or changed",
        "unless the delta causes it",
        "A finding that fits both lists BLOCKS",
        "one the reviewer and the manager class differently",
        "Forms ordinary code uses",
        "Each BLOCKS finding becomes a failing test before its fix",
        "never permits a merge without a CLEAN verdict",
        # rule delta review 1: N1, N2, N3 and follow-ups 4, 5
        "a breach of a CLAUDE.md hard rule",
        "a false claim in the lines the ticket wrote or changed",
        "a regression the ticket's commits cause",
        "a guard or acceptance test that stays green when the key line it guards is broken",
        "There is no limit on the number of delta reviews",
        "a further round needs no question to the owner",
        "Builders fix BLOCKS findings",
        "says it does not defend against evasion",
        "An evasion form of a static scan or ratchet (FOLLOW-UP list) is not a fail-open path",
        "An input the code refuses with a true reason meets the item",
        "never a hard-rule breach",
        # rule delta review 2: D1, D2 and follow-ups 1, 3, 4
        "not built, or wrong for an input",
        "until it does, the claim is false and BLOCKS",
        "A second fail-open or wrong value of the same family makes the design itself the finding",
        "stays green when the key line it guards is broken",
        "a runtime guard has no such exemption",
        # follow-up rule (owner, 2026-11-11): reviewer fixes land in the same ticket
        "in the same fix round as the BLOCKS findings",
        "30 lines or fewer without new logic",
        "A new ticket is opened only for new knowledge",
        "by scope decision (an exception to the FOLLOW-UP rule above",
        # issue 155: the contract list the rule names lives in the reviewer's rule file now
        "the STANDARDS list of `docs/dispatch/reviewer.md`",
    ],
)
def test_the_review_rules_carry_the_finding_rule(anchor):
    assert _norm(anchor) in _read(RULES)


@pytest.mark.parametrize(
    "stale",
    [
        # superseded by "What a finding blocks"; a FOLLOW-UP's test is written in the same fix round
        "Each finding becomes a failing test before its fix",
        "a finding from an earlier round that is not closed",
        "no reviewer is dispatched again without the owner",
    ],
)
def test_the_review_rules_drop_the_unclassed_finding_rule(stale):
    assert _norm(stale) not in _read(RULES)


def test_claude_md_points_to_the_finding_rule():
    text = _norm(CLAUDE.read_text(encoding="utf-8"))
    assert _norm("CLEAN means no BLOCKS finding") in text
    assert _norm("FOLLOW-UPs go into build tickets at the merge") not in text
    assert _norm("Nothing is merged without CLEAN") in text
    assert _norm("Each finding becomes a failing test before its fix") not in text
    assert "`docs/dispatch/review-rules.md`" in text
    # Issue 903: the loop itself stands in the file CLAUDE.md names, which a ticket session reads.
    rules = _read(RULES)
    for sentence in (
        "Each BLOCKS finding becomes a failing test before its fix",
        "is fixed on the ticket's branch before the merge",
        "fix, then review the delta, until the verdict is CLEAN. There is no limit on the number of delta reviews",
    ):
        assert _norm(sentence) in rules, sentence


@pytest.mark.parametrize("stale", ["stop rule", "fifth delta review", "third delta review"])
def test_no_live_rule_limits_the_review_rounds(stale):
    # Owner, 2026-12-23: the limit is gone; the old wording lives in docs/HISTORY.md only.
    for path in LIVE_RULES:
        assert stale not in _norm(path.read_text(encoding="utf-8")).lower(), path


def test_the_overrides_name_targeted_runs_and_the_reviewer_worktree():
    header = _section(DISPATCHING, "## Overrides of the playbook")
    assert _norm("Targeted tests stay in the foreground (P6)") in header
    assert _norm("A2 and every generic rule that has the reviewer work in a `git archive` export are overridden") in header  # noqa: E501
    assert _norm("a reviewer works in its own detached git worktree of the reviewed sha") in header


def test_no_pending_owner_confirmation_for_targeted_runs():
    # Issue 186 (former 151), item 1: the owner confirmed the targeted-run rule (issue 148).
    for path in (CLAUDE, *AGENTS.glob("**/*.md")):
        assert "pending owner confirmation in issue 148" not in _norm(_read(path)), path


def test_the_overrides_name_the_foreground_nudge():
    # Issue 186 (former 151), item 2: the generic playbook's nudge to rerun in the foreground.
    header = _section(DISPATCHING, "## Overrides of the playbook")
    assert _norm(
        "the generic playbook's bullet \"Tests in the foreground under `timeout`\" with its nudge "
        "to rerun in the foreground"
    ) in header


def test_reviewer_removes_its_worktree_before_the_report():
    # Issue 186 (former 151), item 3: the hand-back ends the run, so removal comes first.
    for path in (AGENTS / "reviewer.md", BRIEFS / "reviewer.md"):
        text = _norm(_read(path))
        assert "then remove your review worktree" not in text.lower(), path
        assert _norm("Remove your review worktree (`git worktree remove --force <path>`), then report") in text, path


@pytest.mark.parametrize(
    ("name", "sentence"),
    [
        ("builder.md", "Never kill a process you did not start; if a foreign process blocks you (lock, port), report it to whoever dispatched you."),  # noqa: E501
        ("reviewer.md", "Never kill a process you did not start; if a foreign process blocks you (lock, port), report it to"),  # noqa: E501
    ],
)
def test_definitions_carry_the_process_rules(name, sentence):
    # Issue 186 (former 151), item 4.
    assert _norm(sentence) in _norm(_read(AGENTS / name))


def test_reviewer_dispatch_rule_names_the_review_worktree():
    text = _read(BRIEFS / "reviewer.md")
    assert "scratch-copy-only" not in text
    bullet = text.split("## Every reviewer dispatch adds (whoever dispatches)", 1)[1]
    assert _norm("Mutation testing in the reviewer's own review worktree") in bullet
    assert "`git checkout -- .`" in bullet
    # `-q` hides the rootdir: line, so no text shows a counted run with it
    for path in (CLAUDE, HISTORY, *AGENTS.glob("**/*.md")):
        assert "pytest -q <paths> 2>&1 | tail -15" not in _read(path), path


def test_no_unrecorded_owner_decision_claim():
    # The agent rules cite a date ("owner, 2026-12-22"); no "owner decision" wording without its record.
    for path in AGENTS.glob("**/*.md"):
        assert "owner decision" not in _norm(path.read_text(encoding="utf-8")).lower(), path


def test_the_overrides_name_the_background_gate_exception():
    # Fix round 2, finding 1: the general file would win on A1 (and its "rerun in the foreground"
    # nudge) without this exception.
    header = _section(DISPATCHING, "## Overrides of the playbook")
    assert _norm(
        "P11 overrides A1, the resources table's background-jobs row, the sub-agent "
        "template, the plugin builder's \"foreground under `timeout`, never a background command\" and the "
        "generic playbook's bullet \"Tests in the foreground under `timeout`\" with its nudge to rerun "
        "in the foreground "
        "for the batch gate, which runs in the background (build ticket 66)"
    ) in header


@pytest.mark.parametrize(
    "stale",
    [
        "Foreground, with timeouts.",  # P6 before ticket 66
        "the coordinator starts it in the background",  # P11 before ticket 66
        "foreground tests; one genuine line",  # the dispatch template before ticket 66
    ],
)
def test_the_rules_drop_the_foreground_only_gate(stale):
    for path in (CLAUDE, RULES, *AGENTS.glob("*.md"), *BRIEFS.glob("*.md")):
        assert _norm(stale) not in _read(path), path


def test_builder_cannot_start_agents():
    # The plugin owns the definition (issue 155); pin its frontmatter when the submodule is checked out.
    plugin = ROOT / "docs" / "playbook" / "plugin" / "agents" / "builder.md"
    if not plugin.is_file():
        pytest.skip("docs/playbook submodule is not initialised (git submodule update --init): "
                    "the plugin's builder definition is not on disk")
    head = plugin.read_text(encoding="utf-8").split("---", 2)[1]
    disallowed = next(line for line in head.splitlines() if line.startswith("disallowedTools:"))
    assert "Agent" in disallowed


def test_agents_read_and_record_tickets_as_issues():
    """Publish-prep ticket 03a: a ticket is a GitHub issue; no rule file points at .scratch."""
    builder = _norm((AGENTS / "builder.md").read_text(encoding="utf-8"))
    for phrase in (
        "with `python scripts/issues.py show <n>`",
        "post it as a comment on the issue",
        "python scripts/issues.py comment <n> --body-file <file>",
    ):
        assert _norm(phrase) in builder, phrase
    reviewer = _norm((AGENTS / "reviewer.md").read_text(encoding="utf-8"))
    assert _norm("as a comment on the ticket's issue") in reviewer
    researcher = _norm((AGENTS / "researcher.md").read_text(encoding="utf-8"))
    assert _norm("python scripts/issues.py show <n>") in researcher
    for path in sorted(AGENTS.glob("**/*.md")):
        assert OLD_PLANNING_DIR not in path.read_text(encoding="utf-8"), path.name


def test_hand_made_worktrees_are_history_only():
    # Issue 155: the plugin builder makes the worktree from a fresh origin/main (docs/dispatch/dispatching.md, P5).
    for line in run_git("ls-files", cwd=ROOT, text=True).stdout.splitlines():
        if line in {"docs/HISTORY.md", "tests/test_agent_definitions.py"} or line.startswith("docs/playbook"):
            continue
        path = ROOT / line
        if path.suffix in {".md", ".py", ".toml", ".json"} and path.is_file():
            text = _norm(path.read_text(encoding="utf-8", errors="ignore"))
            assert "hand-made worktree" not in text, line


def test_the_overrides_name_no_prs_and_the_dispatch_files():
    text = _read(DISPATCHING)
    section = _section(DISPATCHING, "## Overrides of the playbook")
    assert _norm("`gh pr create` and the \"report: PR number\" of the plugin's builder text are replaced by P12") in section
    assert "push your own `ticket-<n>`" in section and "head sha" in section
    assert _norm("`git merge origin/main`") in section and "quiet" in section
    assert "verifies the model of the first plugin dispatch" in text


def test_every_plugin_name_in_the_dispatch_files_has_a_way_without_the_plugin():
    # Issue 707: a cloud session can lack both plugins, so each name a dispatch file uses says what to do then.
    used = set()
    for path in AGENTS.glob("**/*.md"):
        used |= set(re.findall(r"(?:mattpocock-skills|playbook):[a-z<][a-z<>-]*", path.read_text(encoding="utf-8")))
    section = _section(DISPATCHING, "## Without the plugins")
    assert used and [name for name in sorted(used) if name not in section] == []
    for role in ("builder", "reviewer", "researcher"):
        assert f"`docs/playbook/plugin/agents/{role}.md`" in section.replace("<role>", role), role
        rules = _read(AGENTS / f"{role}.md")
        assert re.search(r"mattpocock-skills:[a-z-]+,? when the session lists it", rules), role
        assert "Without the plugins" in rules, role
    assert "`general-purpose` with model sonnet and effort medium" in section
    # The plugin's definitions stop an agent when PLAYBOOK_SCRATCH is unset, as it is without the plugin's set-up.
    assert "without `PLAYBOOK_SCRATCH` does not apply" in section


def test_history_points_to_the_open_owner_decision_and_marks_the_settled_list_as_history():
    text = _read(HISTORY)
    assert "issue #7" in text and "`needs-owner`" in text
    assert "history only" in text
