"""Issue 907: what THIRD_PARTY.md says about copies of other people's work holds for the files git tracks."""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path

from tests._hermetic_git import run_git

ROOT = Path(__file__).resolve().parents[1]
INDEX = "src/boardproof/sourcing/data/jlcpcb_basic_index.json"
# The title block of KiCad's demo ``pic_programmer``: finds a copy of its board or sheet under another name. A renamed copy of
# another of its files (project, symbols) is not found.
DEMO_TITLE = '(title "SERIAL PIC PROGRAMMER")'


def _tracked() -> dict[str, str]:
    """Every tracked path with its git mode (160000: a submodule's link)."""
    out = run_git("ls-files", "-s", "-z", cwd=ROOT, encoding="utf-8").stdout
    return {path: meta.split()[0] for meta, path in (row.split("\t", 1) for row in out.split("\0") if row)}


def _none(tracked: dict[str, str], *patterns: str) -> None:
    found = [p for p in tracked for pattern in patterns if fnmatch.fnmatch(p.casefold(), pattern)]
    assert not found, f"THIRD_PARTY.md says these are not in the repository: {found}"


def _paragraphs(text: str) -> list[str]:
    """Each table row, list item and paragraph on one line; fenced licence texts left out."""
    text = re.sub(r"^```.*?^```", "", text, flags=re.M | re.S)
    return [" ".join(p.split()) for p in re.split(r"\n\s*\n|\n(?=[|-])", text) if p.strip()]


def test_the_statements_about_copies_hold_for_the_tracked_files() -> None:
    tracked = _tracked()
    third = (ROOT / "THIRD_PARTY.md").read_text(encoding="utf-8")

    def copyleft() -> None:
        _none(tracked, "*.jar", "*easyeda2kicad/*", "*freerouting/*")

    def krt() -> None:
        _none(tracked, "*kicadroutingtools/*", "*py_router/*", "*rust_router/*")

    def jar() -> None:
        _none(tracked, "*.jar")

    def library() -> None:
        under = {p: m for p, m in tracked.items() if p.startswith("third_party/")}
        assert under == {"third_party/JLCPCB-Kicad-Library": "160000"}

    def demo() -> None:
        holding = {p for p in tracked if Path(p).name.startswith("pic_programmer.")}
        holding |= {p for p in tracked if p.endswith((".kicad_pcb", ".kicad_sch"))
                    and DEMO_TITLE in (ROOT / p).read_text(encoding="utf-8", errors="replace")}
        named = set(re.findall(r"`(tests/[^`]*pic_programmer\.[a-z_]+)`", third))
        assert holding == named, f"tracked copies of the demo {sorted(holding)}, named in THIRD_PARTY.md {sorted(named)}"
        assert "does not contain a copy" not in third

    def simple_led() -> None:
        assert any(fnmatch.fnmatch(p, "tests/fixtures/simple_led.*") for p in tracked)

    def index_licence() -> None:
        assert INDEX in tracked and INDEX.replace(".json", ".LICENSE.txt") in tracked

    def not_from_the_file_list() -> None:
        """A statement about where ideas or text came from: a list of files cannot decide it."""

    # A paragraph with one of the words below needs a check here; a new one fails until it is listed. Not covered: a statement
    # in other words, and a new sentence inside a listed paragraph.
    checks = {
        "a copyleft tool is only ever run as a separate process": copyleft,
        "| [KiCadRoutingTools]": krt,
        "| [Freerouting]": jar,
        "| KiCad 10 and `kicad-cli`": not_from_the_file_list,
        "| [CDFER/JLCPCB-Kicad-Library]": library,
        "| `pic_programmer` demo project": demo,
        "were read for ideas only": not_from_the_file_list,
        "`simple_led.*` is copied": simple_led,
        "The library is not copied into this repository; it is linked": library,
        "also lies beside the index": index_licence,
        "are modified copies of KiCad's demo project": demo,
        "**Changes in these copies**": demo,
        "Copies in this repository": demo,
        "- **Licence of the modified files:**": demo,
    }
    speaks = re.compile(r"\bcop(y|ies|ied)\b|not in this repository|not part of this repository|not included|no code was taken|modified files", re.I)
    found = [p for p in _paragraphs(third) if speaks.search(p)]
    unlisted = [p for p in found if not any(key in p for key in checks)]
    assert not unlisted, f"a statement about copies has no check here: {unlisted}"
    gone = [key for key in checks if not any(key in p for p in found)]
    assert not gone, f"THIRD_PARTY.md no longer holds: {gone}"
    for check in dict.fromkeys(checks.values()):
        check()


def test_the_package_holds_the_permission_text_beside_the_index() -> None:
    beside = ROOT / INDEX.replace(".json", ".LICENSE.txt")
    assert beside.is_file(), "the index is derived from an MIT library, whose notice goes with every copy"
    text = beside.read_text(encoding="utf-8")
    third = (ROOT / "THIRD_PARTY.md").read_text(encoding="utf-8")
    block = re.search(r"^```\n(MIT License\n.*?)^```", third, re.M | re.S)
    assert block and text == block.group(1)
    library = ROOT / "third_party/JLCPCB-Kicad-Library/LICENSE"
    if library.is_file():  # the submodule is fetched on demand
        assert text.split() == library.read_text(encoding="utf-8").split()
    # the wheel takes the whole package folder, the file with it
    assert 'packages = ["src/boardproof"]' in (ROOT / "pyproject.toml").read_text(encoding="utf-8")
