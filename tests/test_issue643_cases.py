"""Issue 643: the boards of round 2 of the verifier comparison are the recorded bytes, and each board of group C shows
and hides what docs/research-issue34-comparison.md says. kicad-cli is the judge; every run is on a tmp_path copy."""
from __future__ import annotations

import hashlib
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from boardproof import kicad_cli
from boardproof.verify_board import pin_baseline_file, verify_board

from tests._fixture_copy import copy_files

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "tests" / "fixtures" / "issue643_cases"
DOC = ROOT / "docs" / "research-issue34-comparison.md"
real_kicad = pytest.mark.skipif(shutil.which("kicad-cli") is None, reason="kicad-cli not installed")

OPEN, SHORT, NEAR = ["unconnected_items"], ["tracks_crossing"], ["clearance"] * 3
# case: (findings as shipped, findings beside the judge files or None), both with a zone refill
GROUP_C = {
    "C00": ([], None),
    "C01": ([], OPEN),
    "C02": ([], SHORT),
    "C03": ([], NEAR),
    "C04": ([], NEAR),
    "C05": ([], NEAR),
    "C06": ([], NEAR),
    "C07": ([], NEAR),
    "C08": ([], NEAR),
    "C09": (OPEN, None),
    "C10": ([], None),
    "C11": ([], None),
    "C12": (OPEN, None),
    "C13": (["tracks_crossing excluded"], SHORT),
    "C14": (["unconnected_items excluded"], OPEN),
    "C15": ([], SHORT),
    "C16": ([], ["courtyards_overlap"]),
}


def _sums() -> dict[str, str]:
    lines = (CASES / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    return {name: digest for digest, name in (line.split("  ", 1) for line in lines)}


def _copy(folder: Path, case: str, *, judge: bool = False) -> Path:
    folder.mkdir()
    copy_files(CASES / "judge" / case if judge else CASES / case, folder, copy_function=shutil.copyfile)
    board = folder / f"{case}.kicad_pcb"
    shutil.copyfile(CASES / case / board.name, board)
    return board


def _findings(board: Path, *, refill: bool = True) -> list[str]:
    report = kicad_cli.run_drc(board, refill_zones=refill)
    found = [*report["violations"], *report["unconnected_items"]]
    return sorted(v["type"] + (" excluded" if v.get("excluded") else "") for v in found)


def test_every_input_has_its_recorded_bytes() -> None:
    files = {p.relative_to(CASES).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in CASES.rglob("*.kicad_*")}
    assert files == _sums()


def test_the_document_names_the_boards_that_are_committed() -> None:
    text = DOC.read_text(encoding="utf-8").split("## Round 2 (issue 643)", 1)[1]
    named = dict(re.findall(r"^\| [^|]*\((S-\w+)\) \| (?:own|recipe) \| ([0-9a-f]{12}) \|", text, re.M))
    assert named == {n.split("/")[0]: d[:12] for n, d in _sums().items() if n.startswith("S-") and n.endswith(".kicad_pcb")}
    assert set(re.findall(r"^\| (C\d\d) \|", text, re.M)) == set(GROUP_C) == {p.name for p in CASES.glob("C*")}


@pytest.fixture
def no_library_tables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Group C names no library; without the installed tables a run takes a fraction of the time."""
    (tmp_path / "config").mkdir()
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path / "config"))


@real_kicad
@pytest.mark.usefixtures("no_library_tables")
def test_each_board_of_group_c_shows_and_hides_what_the_document_says(tmp_path: Path) -> None:
    def shipped(case: str) -> tuple:
        return case, "shipped", _findings(_copy(tmp_path / case, case))

    def judged(case: str) -> tuple:
        return case, "judge", _findings(_copy(tmp_path / f"{case}-judge", case, judge=True))

    def stored(case: str) -> tuple:
        return case, "stored fill", _findings(_copy(tmp_path / f"{case}-stored", case), refill=False)

    with_judge = [case for case, (_, fault) in GROUP_C.items() if fault is not None]
    assert with_judge == sorted(p.name for p in (CASES / "judge").iterdir())
    with ThreadPoolExecutor(max_workers=4) as pool:
        found = [*pool.map(shipped, GROUP_C), *pool.map(judged, with_judge), *pool.map(stored, ["C11"])]
    assert found == [
        *((case, "shipped", hidden) for case, (hidden, _) in GROUP_C.items()),  # no warning either
        *((case, "judge", GROUP_C[case][1]) for case in with_judge),
        ("C11", "stored fill", ["clearance"] * 5),
    ]


@real_kicad
@pytest.mark.usefixtures("no_library_tables")
@pytest.mark.parametrize("case", ["C10", "C14"])
def test_verify_board_fails_the_cases_no_other_test_covers(tmp_path: Path, case: str) -> None:
    """C10: two zones with one uuid, one of them unfilled. C14: an open net with a DRC exclusion."""
    board = _copy(tmp_path / case, case)
    result = verify_board(board, parity="not_applicable", parity_reason="fixture", baseline_path=pin_baseline_file(board)["baseline_path"])
    assert result["verdict"] == "FAIL", result["incomplete_reasons"]
    assert [u["net"] for u in result["unconnected"]] == (["LED_ANODE"] if case == "C14" else [])
    assert len(result["stored_fill"]["findings"]) == (1 if case == "C10" else 0)
