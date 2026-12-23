"""Build ticket 45, moved by issue 155: the project's agent rules in `docs/dispatch/` carry its contracts.

Until issue 155 these were the agent definitions in `.claude/agents/`; the plugin now ships the
definitions (`playbook:builder`, `playbook:reviewer`, `playbook:researcher`) and the project's rules
for them live in `docs/dispatch/`, named by CLAUDE.md. The rules are text an LLM reads at runtime
(critical class, CLAUDE.md P7). This guard keeps the contracts in them: losing one of these anchors
needs a deliberate edit of this test.
"""

from __future__ import annotations

import json
import re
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
        "boardproof.__file__",  # the worktree test check (fork P6)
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
        # issue 542 (owner, 2026-12-22; replaces the background runs of issue 148): short foreground
        # runs, one at a time; a run killed by a timeout prints no summary line
        RUNS,
        "A run killed by a timeout prints no summary line and is no result: split it.",
        "the targeted tests (CLAUDE.md P6)",
        "(1) finish the fixes, (2) merge local `main` into your ticket branch (`git merge main`, no rebase, no force;",  # noqa: E501
        "merging into `main` stays forbidden), (3) rerun the targeted tests on the merged tree",
        "Only when your prompt orders a gate: `python <worktree>/scripts/batch_gate.py --workers 4`, on a clean committed tree",
        "the harness notifies you when it exits",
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
        RUNS,  # issue 542
        "Run the targeted tests (CLAUDE.md P6)",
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


def test_targeted_runs_are_small_separate_foreground_runs():
    _, body = _parse(AGENTS / "builder.md")
    targeted = [b for b in _top_level_bullets(body) if RUNS in b]
    assert len(targeted) == 1
    assert "run_in_background" not in targeted[0]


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
        # P6 (CLAUDE.md since issue 155)
        (CLAUDE, RUNS),
        # P11 (docs/HISTORY.md keeps the pinned text)
        (HISTORY, "run by the builder at the end of its ticket and by the coordinator before a merge"),
        (HISTORY, "so it runs in the background (`docs/dispatch/builder.md`, Tests)"),
        (CLAUDE, "run only at a milestone or when the coordinator schedules one on `main`, in the background"),  # noqa: E501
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


def test_p6_is_the_one_list_of_targeted_tests():
    # Owner, 2026-12-22 (issue 542): the ticket's own tests plus the quick guard checks, nothing else.
    assert _norm(
        "**Targeted tests**, the tests before a merge, are the ticket's own tests (the test files it "
        "adds or changes, plus those that cover its acceptance items) plus the quick guard checks: `tests/test_ratchets.py`, `tests/test_tool_registry.py`, "
        "`tests/test_description_gate_wording.py` and `scripts/lint_gate.py` (owner, 2026-12-22)."
    ) in _claude_answer("P6")
    assert "targeted tests (P6)" in _section(CLAUDE, "## Working convention")
    assert "targeted tests (CLAUDE.md P6)" in _read(ROOT / "docs/TESTING.md")
    for path in LIVE_RULES:
        if path != CLAUDE:
            assert "tests/test_description_gate_wording.py" not in _read(path), path


def test_p6_names_the_interpreter_of_both_systems():
    p6 = _claude_answer("P6")
    assert "`<main checkout>/.venv/bin/python -m pytest -n 4 <paths>`" in p6
    assert "`<main checkout>/.venv/Scripts/python.exe`" in p6


def test_p5_gives_each_build_ticket_a_session_and_names_the_models():
    # Owner, 2026-12-22 (issue 542): one cloud session per build ticket, 4 builders per container; builders and reviewers on opus, the rest on sonnet.
    p5 = _claude_answer("P5")
    for sentence in (
        "Every build ticket runs in its own cloud session, with no cap on their number",
        '"ok do it, one session per ticket. We have tokens to burn."',
        '"Spawn them so you can interact with them"',
        '"We can start as many builders as we want now cause the hardware is not the limit"',
        "Its starting prompt says that the coordinator session created it for the owner and that it reports "
        "and answers through `send_message` to its parent or, when that call is refused, as text that starts with "
        "`REPORT <n>:` in its own transcript, which the coordinator reads.",
        "The session builds the ticket itself and starts no sub-agent except its independent reviewer (with "
        "`docs/dispatch/briefs/reviewer.md`), after the build and for each delta review, and hands back the CLEAN sha; only the coordinator merges into `main`, tickets that share files one after the other.",
        "Builders that share one container: at most 4 at once, on disjoint `Files:` lists.",
        "The coordinator session only coordinates (plans, answers, merges, closes); fixes, reviews and research "
        "go to other sessions (owner, 2026-12-22: \"You're now just the coordinator alright\").",
    ):
        assert _norm(sentence) in p5, sentence
    assert "Dispatch each unblocked, unclaimed ticket as its own session (P5)." in _section(CLAUDE, "## Working convention")
    assert _norm("in your own cloud session you also start the reviewer and hand back the CLEAN sha (CLAUDE.md P5)") in _read(
        AGENTS / "builder.md")
    assert _norm('(owner, 2026-12-22: "I want opus 5.6 builders", "Also opus reviewers")') in p5
    assert _norm("`opus` is passed for every builder and reviewer, so the reviewer is at least as strong as "
                 "the builder; every other sub-agent runs on the project default `sonnet`") in p5
    # The default in the settings file is the one P5 names.
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert settings["env"]["CLAUDE_CODE_SUBAGENT_MODEL"] == "sonnet"


def test_the_hand_back_check_runs_exactly_the_quick_guard_checks_of_p6():
    # Review of 7841b2c, B1: the script ran six files outside P6's list, without `-n`.
    p6 = _claude_answer("P6")
    listed = p6.split("quick guard checks:", 1)[1].split("(owner", 1)[0]
    script = "\n".join(line for line in (ROOT / "scripts" / "builder_check.sh").read_text(encoding="utf-8").splitlines()
                       if not line.lstrip().startswith("#"))
    paths = r"(?:tests|scripts)/[\w/]+\.py"
    assert sorted(re.findall(paths, script)) == sorted(re.findall(paths, listed))
    assert len(re.findall(paths, script)) == 4
    assert script.count("-m pytest") == 1
    assert set(re.findall(r"-n (\d+)", script)) == set(re.findall(r"-n (\d+)", p6)) == {"4"}
    assert "runs `scripts/builder_check.sh`: the quick guard checks, up to about 3 minutes; no other test run goes beside it." in p6


@pytest.mark.parametrize(
    ("path", "anchor"),
    [
        # Review of 7841b2c, F5: six phrases without a pin. Each anchor runs to the end of its sentence, so
        # nothing can be added to the list behind it.
        (CLAUDE, "without `-q` for counted runs."),
        (CLAUDE, "- P10: Dispatch freely under 95% of the 5-hour window;"),
        (CLAUDE, "Then run the targeted tests (P6), no full suite and no batch gate per ticket (owner rule of 2026-12-07). "
                 "The coordinator squash-merges"),
        (AGENTS / "builder.md", "- While working: the ticket's own tests plus `tests/test_ratchets.py`. - At the end: the "
                                "targeted tests (CLAUDE.md P6), no batch gate (owner rule of 2026-12-07)."),
        (AGENTS / "builder.md", "runs the quick guard checks at your hand-back, up to about 3 minutes; no other test run goes beside it."),
        (AGENTS / "reviewer.md", "The coordinator merges only that sha after the targeted tests. The session that owns the "
                                 "ticket posts your verdict and review text as a comment on the ticket's issue"),
        # Delta review of 226a08b: B2, F6, F7, F9, F10 (issue 542).
        (CLAUDE, "never the `pytest` executable (`pytest.exe`): `python -m pytest` names the interpreter it runs)"),
        (ROOT / "docs/TESTING.md", "**Use `python -m pytest`, never the `pytest` executable (`pytest.exe`)** (CLAUDE.md P6): it names "
                                   "the interpreter it runs."),
        (ROOT / "docs" / "WORKFLOW.md", "after each adversarial review, the session that owns the ticket posts its reviewer's verdict on "
                                        "the issue: the reviewed (full) sha,"),
        (ROOT / "docs" / "WORKFLOW.md", "The coordinator checks that comment before the merge and merges only the sha named in a CLEAN verdict."),
        (CLAUDE, "`.claude/skills/**`, tool descriptions) needs a CLEAN adversarial review before it is merged into `main`, even from a "
                 "planning ticket."),
        (CLAUDE, "Critical-class text needs a CLEAN adversarial review before it is merged into `main`, even from a planning ticket."),
        (CLAUDE, "whoever dispatches an agent (the coordinator, or a ticket session for its reviewer) pastes "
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
    ],
)
def test_no_live_rule_keeps_the_wording_replaced_on_2026_12_22(stale):
    # Issue 542: superseded wording lives in docs/HISTORY.md only.
    for path in LIVE_RULES:
        assert stale.lower() not in _read(path).lower(), path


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
        "one the reviewer and the coordinator class differently",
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
    assert _norm("A BLOCKS finding becomes a failing test before its fix") in text
    assert _norm("FOLLOW-UPs go into build tickets at the merge") not in text
    assert _norm("A FOLLOW-UP that is a pure fix is fixed in the same ticket before the merge") in text
    assert _norm("Re-review the delta until the verdict is CLEAN, with no limit on the number of rounds") in text
    assert _norm("Nothing is merged without CLEAN") in text
    assert _norm("Each finding becomes a failing test before its fix") not in text
    assert "`docs/dispatch/review-rules.md`" in text


@pytest.mark.parametrize("stale", ["stop rule", "fifth delta review", "third delta review"])
def test_no_live_rule_limits_the_review_rounds(stale):
    # Owner, 2026-12-23: the limit is gone; the old wording lives in docs/HISTORY.md only.
    for path in LIVE_RULES:
        assert stale not in _norm(path.read_text(encoding="utf-8")).lower(), path


def test_claude_md_overrides_name_targeted_runs_and_the_reviewer_worktree():
    header = _section(CLAUDE, "## Overrides of the playbook")
    assert _norm("Targeted tests stay in the foreground (P6)") in header
    assert _norm("This file also overrides A2 and every generic rule that has the reviewer work in a `git archive` export") in header  # noqa: E501
    assert _norm("a reviewer works in its own detached git worktree of the reviewed sha") in header


def test_no_pending_owner_confirmation_for_targeted_runs():
    # Issue 186 (former 151), item 1: the owner confirmed the targeted-run rule (issue 148).
    for path in (CLAUDE, *AGENTS.glob("**/*.md")):
        assert "pending owner confirmation in issue 148" not in _norm(_read(path)), path


def test_claude_md_overrides_name_the_foreground_nudge():
    # Issue 186 (former 151), item 2: the generic playbook's nudge to rerun in the foreground.
    header = _section(CLAUDE, "## Overrides of the playbook")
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
        ("builder.md", "Never kill a process you did not start; if a foreign process blocks you (lock, port), report it to the coordinator."),  # noqa: E501
        ("reviewer.md", "Never kill a process you did not start; if a foreign process blocks you (lock, port), report it to"),  # noqa: E501
        ("reviewer.md", "one test run at a time per machine or container, a running batch gate included"),
        ("builder.md", "one test run at a time per machine or container, a running batch gate included"),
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
    # CLAUDE.md legitimately quotes recorded owner decisions (2026-10-19 and others), as before issue 155.
    for path in AGENTS.glob("**/*.md"):
        assert "owner decision" not in _norm(path.read_text(encoding="utf-8")).lower(), path


def test_claude_md_names_the_background_gate_exception():
    # Fix round 2, finding 1: the general file would win on A1 (and its "rerun in the foreground"
    # nudge) without this exception.
    header = _section(CLAUDE, "## Overrides of the playbook")
    assert _norm(
        "Except: P11 overrides A1, the resources table's background-jobs row, the sub-agent "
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
    # Issue 155: the plugin builder makes the worktree from a fresh origin/main (CLAUDE.md P5).
    for line in run_git("ls-files", cwd=ROOT, text=True).stdout.splitlines():
        if line in {"docs/HISTORY.md", "tests/test_agent_definitions.py"} or line.startswith("docs/playbook"):
            continue
        path = ROOT / line
        if path.suffix in {".md", ".py", ".toml", ".json"} and path.is_file():
            text = _norm(path.read_text(encoding="utf-8", errors="ignore"))
            assert "hand-made worktree" not in text, line


def test_claude_md_overrides_name_no_prs_and_the_dispatch_files():
    text = _read(CLAUDE)
    section = _section(CLAUDE, "## Overrides of the playbook")
    assert _norm("`gh pr create` and the \"report: PR number\" of the plugin's builder text are replaced by P12") in section
    assert "push your own `ticket-<n>`" in section and "head sha" in section
    assert _norm("`git merge origin/main`") in section and "quiet" in section
    assert "verifies the model of the first plugin dispatch" in text


def test_history_points_to_the_open_owner_decision_and_marks_the_settled_list_as_history():
    text = _read(HISTORY)
    assert "issue #7" in text and "`needs-owner`" in text
    assert "history only" in text
