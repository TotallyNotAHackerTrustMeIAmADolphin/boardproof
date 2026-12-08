"""Issue 408: every input hash listed in docs/research-issue34-comparison.md equals the git blob of its path at HEAD
(and at the named commit, where a row names one)."""
from __future__ import annotations

import hashlib
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "research-issue34-comparison.md"
ROW = re.compile(r"^\| [^|]+ \| ([0-9a-f]{7,40}|this file's commit) \| `([^`]+)` \| ([0-9a-f]{64}) \|$")
HEADER = {"| Rows | Commit | Path | Blob sha256 |", "|---|---|---|---|"}


def _rows() -> list[tuple[str, str, str]]:
    section = DOC.read_text(encoding="utf-8").split("## Input hashes", 1)[1].split("\n## ", 1)[0]
    lines = [ln for ln in section.splitlines() if ln.startswith("|") and ln not in HEADER]
    bad = [ln for ln in lines if not ROW.match(ln)]
    assert not bad, f"malformed hash rows: {bad}"
    return [ROW.match(ln).groups() for ln in lines]  # type: ignore[union-attr]


def _blob_sha(rev: str, path: str) -> str:
    blob = subprocess.run(["git", "show", f"{rev}:{path}"], cwd=ROOT, capture_output=True, check=True).stdout
    return hashlib.sha256(blob).hexdigest()


def test_hash_section_lists_every_input() -> None:
    assert {p for _, p, _ in _rows()} == {
        "tests/fixtures/uw/r1fr/out/rung1_usbc_attiny1616.kicad_pcb",
        "tests/fixtures/issue34_cases/build.py",
        "tests/fixtures/verify_pass_base/verify_pass_base.kicad_pcb",
        "tests/fixtures/verify_pass_base/build.py",
        "tests/fixtures/verify_b2_b3/build.py",
        "tests/fixtures/verify_b2_b3/b2_clearance.kicad_pcb",
        "tests/fixtures/verify_b2_b3/b3_short.kicad_pcb",
    }


def test_build_script_row_names_no_branch_sha() -> None:
    # a sha on the ticket branch disappears with the squash merge
    assert {c for c, p, _ in _rows() if p == "tests/fixtures/issue34_cases/build.py"} == {"this file's commit"}


def test_listed_hashes_equal_blob_at_head_and_commit() -> None:
    for commit, path, want in _rows():
        assert _blob_sha("HEAD", path) == want, path
        if commit != "this file's commit":
            assert _blob_sha(commit, path) == want, (commit, path)
