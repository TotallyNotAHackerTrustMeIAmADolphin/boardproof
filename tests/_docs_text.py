"""The architecture record as one text: docs/ARCHITECTURE.md and the known facts split out of it (issue 504)."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def architecture_and_known_facts() -> str:
    files = [ROOT / "docs" / ("ARCHITECTURE" + ".md"), *sorted((ROOT / "docs" / "known-facts").glob("*.md"))]
    return "\n".join(path.read_text(encoding="utf-8") for path in files)
