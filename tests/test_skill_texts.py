"""The main text of a skill is short, and the files beside it are named in it (issue 853).

Calling a skill puts its whole SKILL.md into the conversation, so it has a limit. The details live in
files beside it that an agent reads only when the main text tells it to: a file the main text does
not name is never read, and a name without a file sends the agent to nothing.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

SKILLS = Path(__file__).resolve().parents[1] / ".claude" / "skills"
LIMIT = 12_000  # characters
_NAMED = re.compile(r"`([A-Za-z0-9._-]+\.md)`")  # a file beside: a bare name in backticks, no folder and no URL


def _folders(root: Path = SKILLS) -> list[Path]:
    return sorted(d for d in root.iterdir() if d.is_dir())


def _problems(folder: Path) -> list[str]:
    main = (folder / "SKILL.md").read_text(encoding="utf-8")
    beside = {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()} - {"SKILL.md"}
    named = set(_NAMED.findall(main))
    found = []
    if len(main) > LIMIT:
        found.append(f"SKILL.md has {len(main)} characters, over {LIMIT}")
    found += [f"SKILL.md names {name}, which is not beside it" for name in sorted(named - beside - {"SKILL.md"})]
    found += [f"{name} is not named in SKILL.md" for name in sorted(beside - named)]
    for name in sorted(n for n in beside if n.endswith(".md")):
        cross = set(_NAMED.findall((folder / name).read_text(encoding="utf-8"))) - beside - {"SKILL.md"}
        found += [f"{name} names {other}, which is not beside it" for other in sorted(cross)]
    return found


def test_there_are_skills_to_check() -> None:
    assert len(_folders()) >= 6


@pytest.mark.parametrize("folder", _folders(), ids=lambda d: d.name)
def test_the_skill_is_short_and_its_files_are_named(folder: Path) -> None:
    assert not _problems(folder), _problems(folder)


def test_each_fault_is_found(tmp_path: Path) -> None:
    (tmp_path / "SKILL.md").write_text("Read `gone.md`. " + "x" * LIMIT, encoding="utf-8")
    (tmp_path / "unnamed.md").write_text("See `missing.md`.", encoding="utf-8")
    text = "\n".join(_problems(tmp_path))
    for needle in ("over 12000", "names gone.md", "unnamed.md is not named", "unnamed.md names missing.md"):
        assert needle in text, needle


@pytest.mark.parametrize(("skill", "phrase"), [
    ("kicad-verification", "never from memory"),  # a voltage limit of check_net_voltage_limits
    ("kicad-schematic", "never from memory"),
    ("kicad-verification", "only together with `coverage_complete`"),
    ("kicad-verification", "must be stated in the ORDER"),  # a via marked filled or capped
    ("kicad-verification", "only when the user decided it"),
    ("kicad-pcb", "never fill the map from the board you are labelling"),
    ("kicad-pcb", "`flag_differences`"),  # read before a part swap is confirmed
    ("kicad-pcb", "rung-1 input or a pinned ladder board"),
    ("kicad-sourcing", "do not present stock or price as current"),
    ("kicad-schematic", "before declaring a schematic done"),
])
def test_a_rule_whose_breach_costs_a_board_is_in_the_main_text(skill: str, phrase: str) -> None:
    assert phrase in " ".join((SKILLS / skill / "SKILL.md").read_text(encoding="utf-8").split())


def test_no_text_says_only_the_full_drc_shows_a_courtyard_overlap() -> None:
    """pcb_check_placement and pcb_check_collisions report them too."""
    for path in SKILLS.rglob("*.md"):
        text = " ".join(path.read_text(encoding="utf-8").split())
        assert not re.search(r"[Oo]nly the full DRC shows[^.]*courtyard", text), path
