"""Verify docs/ARCHITECTURE.md indexes every topic file under docs/known-facts/ (issue 504)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_every_known_facts_file_is_indexed_and_links_resolve() -> None:
    arch = (ROOT / "docs/ARCHITECTURE.md").read_text(encoding="utf-8")
    linked = set(re.findall(r"\(known-facts/([\w-]+\.md)\)", arch))
    on_disk = {p.name for p in (ROOT / "docs/known-facts").glob("*.md")}
    assert linked, "docs/ARCHITECTURE.md must link to docs/known-facts/*.md"
    assert linked == on_disk, f"index mismatch: unlinked={on_disk - linked}, missing={linked - on_disk}"
    for name in sorted(on_disk):
        content = (ROOT / "docs/known-facts" / name).read_text(encoding="utf-8")
        assert content.startswith("# Known facts: "), f"{name} missing H1 header"
