"""pin_rule_baseline writes the baseline to a file; verify_board takes baseline_path (GitHub issue 363).

The .kicad_dru texts are written under tmp_path, the one tolerated hand-written KiCad file in tests (P2).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from boardproof.verify_board import pin_baseline_file, snapshot_rules, verify_board
from tests.test_dru_diff import NEW, OLD
from tests.test_verify_board import _FakeDrc, _report, _write_board_dir

DRU = "golden_attiny1616_board.kicad_dru"


def _pinned(tmp_path: Path) -> tuple[Path, dict]:
    board = _write_board_dir(tmp_path)
    (tmp_path / DRU).write_text(OLD, encoding="utf-8")
    return board, pin_baseline_file(board, drc=_FakeDrc(_report()))


def _grade(board: Path, **kwargs) -> dict:
    return verify_board(board, parity="required", drc=_FakeDrc(_report(), _report(), _report()), **kwargs)


def test_the_pin_result_names_a_file_and_digests_and_carries_no_rule_text(tmp_path: Path) -> None:
    board, pinned = _pinned(tmp_path)

    assert "dru_text" not in pinned
    assert pinned["dru_sha256"] and pinned["rules_digest"]
    path = Path(pinned["baseline_path"])
    assert path.parent == board.parent / ".boardproof"
    assert json.loads(path.read_text(encoding="utf-8"))["dru_text"] == OLD


def test_a_path_baseline_passes_like_the_inline_one(tmp_path: Path) -> None:
    board, pinned = _pinned(tmp_path)
    inline = snapshot_rules(board, drc=_FakeDrc(_report()))

    by_path, by_dict = _grade(board, baseline_path=pinned["baseline_path"]), _grade(board, baseline=inline)

    assert by_path["verdict"] == by_dict["verdict"] == "PASS"
    assert by_path["baseline_snapshot"] == by_dict["baseline_snapshot"]
    assert "dru_text" not in by_path["baseline_snapshot"] and "dru_text" not in by_dict["baseline_snapshot"]
    assert by_path["baseline_snapshot"]["rules_digest"] == pinned["rules_digest"]


def test_a_path_baseline_still_lists_the_rule_changes(tmp_path: Path) -> None:
    board, pinned = _pinned(tmp_path)
    (tmp_path / DRU).write_text(NEW, encoding="utf-8")

    result = _grade(board, baseline_path=pinned["baseline_path"])

    assert result["verdict"] == "INCOMPLETE"
    assert result["rule_changes"]["loosened_rules"] == ["mains_selv"]


def test_a_missing_baseline_file_is_incomplete(tmp_path: Path) -> None:
    board = _write_board_dir(tmp_path)

    result = _grade(board, baseline_path=str(tmp_path / "nope.json"))

    assert result["verdict"] == "INCOMPLETE"
    assert any("baseline file" in r for r in result["incomplete_reasons"])


@pytest.mark.parametrize("text", ["{not json", "[]", '{"dru_text": "x"}'])
def test_a_malformed_baseline_file_is_incomplete(tmp_path: Path, text: str) -> None:
    board = _write_board_dir(tmp_path)
    bad = tmp_path / "bad.json"
    bad.write_text(text, encoding="utf-8")

    result = _grade(board, baseline_path=str(bad))

    assert result["verdict"] == "INCOMPLETE"
    assert any("baseline file" in r for r in result["incomplete_reasons"])


@pytest.mark.parametrize("edit", ["pinned_key", "dru_text"])
def test_an_edited_baseline_file_is_incomplete(tmp_path: Path, edit: str) -> None:
    board, pinned = _pinned(tmp_path)
    path = Path(pinned["baseline_path"])
    data = json.loads(path.read_text(encoding="utf-8"))
    if edit == "pinned_key":
        data["ignored_checks"] = ["clearance"]
    else:
        data["dru_text"] = NEW
    path.write_text(json.dumps(data), encoding="utf-8")

    result = _grade(board, baseline_path=str(path))

    assert result["verdict"] == "INCOMPLETE"
    assert any("baseline file" in r and "edited" in r for r in result["incomplete_reasons"])


def test_both_baseline_and_baseline_path_are_refused_without_a_run(tmp_path: Path) -> None:
    board, pinned = _pinned(tmp_path)
    drc = _FakeDrc(_report())

    result = verify_board(
        board, parity="required", drc=drc, baseline=snapshot_rules(board, drc=_FakeDrc(_report())),
        baseline_path=pinned["baseline_path"],
    )

    assert result["verdict"] == "INCOMPLETE"
    assert any("exactly one" in r for r in result["incomplete_reasons"])
    assert drc.calls == []


@pytest.mark.asyncio
async def test_the_registered_tool_passes_baseline_path_through(tmp_path: Path, monkeypatch) -> None:
    from mcp.client.client import Client

    from boardproof import verify_board as gate
    from boardproof.server import build_server

    board, pinned = _pinned(tmp_path)
    direct = _grade(board, baseline_path=pinned["baseline_path"])
    real = gate.verify_board
    monkeypatch.setattr(
        gate, "verify_board", lambda p, **kw: real(p, drc=_FakeDrc(_report(), _report(), _report()), **kw)
    )
    async with Client(build_server(), mode="auto") as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        result = await client.call_tool(
            "verify_board", {"pcb_path": str(board), "parity": "required", "baseline_path": pinned["baseline_path"]}
        )
    out = result.structured_content or json.loads(result.content[0].text)

    assert tools["pin_rule_baseline"].annotations.read_only_hint is False
    assert direct["verdict"] == out["verdict"] == "PASS"
