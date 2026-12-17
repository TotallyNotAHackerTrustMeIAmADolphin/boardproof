"""Decision ticket 8: the status sentence in CLAUDE.md after the necked passes, and the docs that repeat it."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OLD = "has not yet produced a board that passes the acceptance gate"
# issue 459: follows CLAUDE.md's current sentence (protocol 10 batch results); CLAUDE.md is the owner's text
NEW = (
    "**The official rung-1 batches under the current protocol 10 scored KRT 3 of 5 `PASS (necked)` (a PASS with "
    "forced necks, counted and labelled, never a plain PASS; each pass has one forced neck at U1 pin 4, and the two "
    "failed attempts left +3V3 open at U1 pad 4) and Freerouting 0 of 5. No rung has been passed with a plain PASS. "
    "Earlier: protocol 6 Freerouting 5 of 5 `PASS (necked)`, protocol 8 0 of 5 for both (docs/TESTING.md).**"
)


def _text(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8").replace("\r\n", "\n")


def test_claude_md_has_the_new_sentence_and_not_the_old():
    text = _text("CLAUDE.md")
    assert NEW in text
    assert OLD not in text
    assert "One earlier run on a large board claimed \"routed\" and was wrong." in text
    assert "Autonomous tier** is earned one board class at a time" in text
    assert "The **Copilot tier** is the default" in text


def test_other_docs_do_not_contradict_it():
    for rel in ("README.md", "docs/OVERVIEW.md", "docs/ROADMAP.md", "docs/TESTING.md"):
        text = _text(rel)
        assert OLD not in text, rel
        assert "plain PASS" in text and "PASS (necked)" in text, rel
    for rel in ("README.md", "docs/OVERVIEW.md"):
        text = _text(rel)
        assert "protocol 10" in text and "3 of 5" in text, rel


def test_no_stale_batch_or_open_neck_claims():
    # issue 459 review: protocol 10 ran on the current board, and the neck decision (issue 28) is closed
    for rel in ("README.md", "docs/OVERVIEW.md", "docs/ROADMAP.md"):
        text = " ".join(_text(rel).split())
        for stale in ("no official batch has run", "no official batch under the current protocol",
                      "has no official batch under", "still open"):
            assert stale not in text, (rel, stale)
