"""A skill is its whole folder (issue 853): what a pin says must NOT be claimed is read in every file of it."""

from __future__ import annotations

from pathlib import Path

SKILLS = Path(__file__).resolve().parents[1] / ".claude" / "skills"


def whole(skill: str) -> str:
    """Every .md file of one skill, main text first, white space collapsed."""
    files = sorted((SKILLS / skill).rglob("*.md"), key=lambda p: (p.name != "SKILL.md", p.as_posix()))
    assert files, skill
    return " ".join(" ".join(p.read_text(encoding="utf-8") for p in files).split())
