"""Decision ticket 8: the status of rung 1 after the necked passes, in CLAUDE.md and the docs that repeat it."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OLD = "has not yet produced a board that passes the acceptance gate"
# Issue 698: the figures left CLAUDE.md, which keeps the claim. docs/TESTING.md, which already had them, is the one place.
CLAIM = "No rung has been passed with a plain PASS; `PASS (necked)` is weaker and always labelled (`docs/TESTING.md`, \"Acceptance ladder\")."
FIGURES = (
    "protocol 6 KRT 0 of 5, Freerouting 5 of 5 `PASS (necked)`; protocol 8 KRT 0 of 5, Freerouting 0 of 5;",
    "protocol 10 (issue 459: KRT's run via is the largest class via) KRT 3 of 5, every pass `PASS (necked)`, Freerouting 0 of 5. "
    "No rung is claimed from a necked pass.",
    "Protocol 11 (current, issue 768: a neck must be proven forced) has no batch",
    "each pass `PASS (necked)` (attempts 0, 2, 3: one forced neck on `+3V3` at U1 pad 4,",
    "so no plain PASS; attempts 1 and 4 left `+3V3` unconnected at U1 pad 4.",
    "a weaker statement than a plain PASS, always labelled",
)


def _text(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8").replace("\r\n", "\n")


def test_claude_md_has_the_new_sentence_and_not_the_old():
    text = _text("CLAUDE.md")
    assert CLAIM in text
    assert OLD not in text
    ladder = _text("docs/TESTING.md").split("## Acceptance ladder", 1)[1].split("\n## ", 1)[0]
    for figure in FIGURES:
        assert figure in ladder, figure
    # Issue 903: the reason for the tiers stands where the ladder is read.
    assert "One earlier run on a large board claimed \"routed\" and was wrong" in ladder
    assert "Autonomous tier** is earned one board class at a time" in text
    assert "The **Copilot tier** is the default" in text


def test_other_docs_do_not_contradict_it():
    for rel in ("README.md", "docs/OVERVIEW.md", "docs/ROADMAP.md", "docs/TESTING.md"):
        text = _text(rel)
        assert OLD not in text, rel
        assert "plain PASS" in text and "PASS (necked)" in text, rel
    # Issue 737: the README is for people who do not know the protocols; it gives the figure and links the ladder.
    overview, readme = _text("docs/OVERVIEW.md"), _text("README.md")
    assert "protocol 10" in overview and "3 of 5" in overview
    assert "3 of 5" in readme and "No plain PASS yet" in readme and "docs/TESTING.md#acceptance-ladder" in readme


def test_no_stale_batch_or_open_neck_claims():
    # issue 459 review: protocol 10 ran on the current board, and the neck decision (issue 28) is closed
    for rel in ("README.md", "docs/OVERVIEW.md", "docs/ROADMAP.md"):
        text = " ".join(_text(rel).split())
        for stale in ("no official batch has run", "no official batch under the current protocol",
                      "has no official batch under", "still open"):
            assert stale not in text, (rel, stale)
