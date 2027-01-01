"""Issue 722: propose/confirm_board_title_block sets the title block of a board.

The boards are saved by KiCad itself first, so a revision can be compared with its source byte for byte: the write layer
keeps such a file exactly (measured, kicad-cli 10.0.9).
"""

from __future__ import annotations

import difflib
import os
import shutil
from pathlib import Path

import pytest

from boardproof import board_title_block as btb
from boardproof import kicad_cli, title_block, write_layer
from tests.test_board_texts import _board, _out, _silk

SExp = write_layer.SExp
TRICKY = 'say "x" \\ $5\nsecond\tline'


def _with_block(pcb: Path, fields: dict[str, str]) -> Path:
    root = write_layer.load(pcb)
    title_block.apply_fields(root, fields, pcb.name)
    write_layer.save(root, pcb)
    return pcb


def _kicad_board(tmp_path: Path, fields: dict[str, str] | None = None) -> Path:
    pcb = _board(tmp_path, [_silk("a", 145, 80)])
    if fields:
        _with_block(pcb, fields)
    kicad_cli.resave(pcb)
    return pcb


def _root_sheet(pcb: Path, fields: dict[str, str], name: str | None = None) -> Path:
    path = pcb.parent / (name or f"{pcb.stem}.kicad_sch")
    root = SExp.list("kicad_sch", SExp.list("version", write_layer.number(20250114)), SExp.list("generator", write_layer.string("eeschema")),
                     SExp.list("uuid", write_layer.string("11111111-2222-3333-4444-555555555555")), SExp.list("paper", write_layer.string("A4")),
                     SExp.list("lib_symbols"))  # fmt: skip
    title_block.apply_fields(root, fields, path.name)
    write_layer.save(root, path)
    return path


def _fields(pcb: Path) -> dict[str, str]:
    return title_block.read_fields(write_layer.load(pcb), pcb.name)


def _changed_lines(a: Path, b: Path) -> list[str]:
    diff = difflib.unified_diff(a.read_bytes().decode().splitlines(), b.read_bytes().decode().splitlines(), n=0, lineterm="")
    return [line for line in diff if line[:1] in "+-" and line[:3] not in ("+++", "---")]


def _apply(pcb: Path, **kw) -> tuple[dict, Path]:
    found = btb.propose_board_title_block(pcb, output_dir=_out(pcb), **kw)
    assert found["status"] == "proposed", found
    done = btb.confirm_board_title_block(pcb, found["revision_token"])
    assert done["status"] == "applied", done
    return found, Path(done["output_pcb"])


def test_a_board_without_a_title_block_gets_one_where_kicad_writes_it(tmp_path):
    pcb = _kicad_board(tmp_path)
    source = pcb.read_bytes()
    found, new = _apply(pcb, fields={"title": TRICKY, "date": "2026-01-02", "rev": "1.2", "company": "  ACME ", "comments": {"9": "nine", "1": "one"}})
    assert pcb.read_bytes() == source
    assert _fields(new) == {"title": TRICKY, "date": "2026-01-02", "rev": "1.2", "company": "  ACME ", "comment1": "one", "comment9": "nine"}
    names = [c.name for c in write_layer.load(new).children if not c.is_atom]
    assert names[names.index("paper") : names.index("layers") + 1] == ["paper", "title_block", "layers"]
    assert _changed_lines(pcb, new) == ["+\t(title_block", '+\t\t(title "say \\"x\\" \\\\ $5\\nsecond\tline")', '+\t\t(date "2026-01-02")',
                                        '+\t\t(rev "1.2")', '+\t\t(company "  ACME ")', '+\t\t(comment 1 "one")', '+\t\t(comment 9 "nine")', "+\t)"]  # fmt: skip
    saved = new.read_bytes()
    kicad_cli.resave(new)  # KiCad's own save keeps every byte: it reads what was written, in the place it writes it
    assert new.read_bytes() == saved
    assert found["drc"]["new"] == found["drc"]["gone"] == {} and found["drc"]["before"] == found["drc"]["after"]
    rows = {r["field"]: r for r in found["fields"]}
    assert (rows["rev"]["old"], rows["rev"]["new"], rows["rev"]["action"]) == (None, "1.2", "added")


def test_only_the_named_fields_change(tmp_path):
    pcb = _kicad_board(tmp_path, {"title": "T", "rev": "1", "company": "C", "comment2": "keep\nme"})
    found, new = _apply(pcb, fields={"rev": "2", "company": None, "date": "", "title": "T"})
    assert _fields(new) == {"title": "T", "rev": "2", "comment2": "keep\nme"}
    assert _changed_lines(pcb, new) == ['-\t\t(rev "1")', '-\t\t(company "C")', '+\t\t(rev "2")']
    assert {r["field"]: r["action"] for r in found["fields"]} == {"title": "unchanged", "date": "unchanged", "rev": "changed", "company": "removed"}


def test_removing_the_last_field_removes_the_block(tmp_path):
    pcb = _kicad_board(tmp_path, {"rev": "1"})
    _, new = _apply(pcb, fields={"rev": None})
    assert not write_layer.load(new).find_children("title_block")


def test_the_root_sheet_fields_are_copied_with_old_and_new(tmp_path):
    pcb = _kicad_board(tmp_path, {"title": "old", "company": "board only", "comment3": "same"})
    _root_sheet(pcb, {"title": "new", "rev": "B", "date": "2026-03-04", "comment3": "same", "comment4": "two\nlines ${NOPE}"})
    found, new = _apply(pcb, copy_from_root_sheet=True, fields={"date": "2026-05-06"})
    assert _fields(new) == {"title": "new", "rev": "B", "date": "2026-05-06", "company": "board only", "comment3": "same",
                            "comment4": "two\nlines ${NOPE}"}  # fmt: skip
    rows = {r["field"]: (r["old"], r["new"], r["action"], r.get("from")) for r in found["fields"]}
    assert rows["title"] == ("old", "new", "changed", "root_sheet") and rows["rev"] == (None, "B", "added", "root_sheet")
    assert rows["date"] == (None, "2026-05-06", "added", "fields")
    assert rows["company"] == ("board only", "board only", "kept_the_root_sheet_states_none", None)
    assert rows["comment3"] == ("same", "same", "unchanged", "root_sheet")
    assert {r["field"] for r in found["fields"] if "text_variable" in r} == {"comment4"}
    assert found["drc"]["new"] == {"unresolved_variable (error)": 1}  # KiCad judges a variable of the block that a board cannot resolve
    assert found["root_sheet"].endswith("b.kicad_sch")


@pytest.mark.parametrize(("kw", "says"), [
    ({}, "name a field"),
    ({"fields": {"titel": "x"}}, "titel"),
    ({"fields": {"rev": "a\rb"}}, "lone CR"),
    ({"fields": {"comments": {"10": "x"}}}, "comment number"),
    ({"fields": {"rev": "1"}, "schematic_path": "x.kicad_sch"}, "copy_from_root_sheet"),
    ({"copy_from_root_sheet": True}, "not found"),
])  # fmt: skip
def test_a_request_that_cannot_be_done_is_refused(tmp_path, kw, says):
    pcb = _board(tmp_path, [])
    refused = btb.propose_board_title_block(pcb, output_dir=_out(pcb), **kw)
    assert refused["status"] in ("refused", "error") and says in refused["reason"], refused


def test_a_title_block_that_cannot_be_read_exactly_is_refused(tmp_path):
    pcb = _board(tmp_path, [])
    root = write_layer.load(pcb)
    root.children.insert(4, SExp.list("title_block", SExp.list("rev", write_layer.string("1")), SExp.list("rev", write_layer.string("2"))))
    write_layer.save(root, pcb)
    refused = btb.propose_board_title_block(pcb, {"title": "x"}, output_dir=_out(pcb))
    assert refused["code"] == "title_block_unusual" and "twice" in refused["reason"], refused


def test_fields_that_are_already_so_propose_nothing(tmp_path):
    pcb = _board(tmp_path, [])
    _with_block(pcb, {"rev": "1"})
    found = btb.propose_board_title_block(pcb, {"rev": "1", "company": None}, output_dir=_out(pcb))
    assert (found["status"], found["revision_token"]) == ("nothing_to_do", None), found


@pytest.fixture
def no_kicad(monkeypatch):
    """KiCad's DRC and reading answer at once: for tests of the confirm's other checks."""
    monkeypatch.setattr(btb.kicad_cli, "run_drc", lambda p: {"violations": [], "unconnected_items": []})
    monkeypatch.setattr(btb, "_as_read", _fields)


def test_the_confirm_refuses_a_board_or_a_root_sheet_that_changed(tmp_path, no_kicad):
    pcb = _board(tmp_path, [])
    sheet = _root_sheet(pcb, {"rev": "A"})
    outside = tmp_path / "elsewhere" / "root.kicad_sch"
    outside.parent.mkdir()
    shutil.copy(sheet, outside)
    named = os.path.normcase(str(outside.resolve()))  # issue 901: the board did not change, so the file is named
    sentence = f"{btb._DRIFT} (changed: {named}; the board itself is unchanged)"
    for changed, kw, said in ((pcb, {}, btb._DRIFT), (outside, {"schematic_path": str(outside)}, sentence)):
        found = btb.propose_board_title_block(pcb, output_dir=_out(pcb), copy_from_root_sheet=True, **kw)
        _with_block(changed, {"company": "since"})
        refused = btb.confirm_board_title_block(pcb, found["revision_token"])
        assert (refused["status"], refused["reason"]) == ("error", said) and not _out(pcb).exists(), refused


def _wrong_value(root, changes, who):
    title_block.apply_fields(root, {k: v and v + "!" for k, v in changes.items()}, who)


def _other_field(root, changes, who):
    title_block.apply_fields(root, {**changes, "company": "sneaked"}, who)


def _other_node(root, changes, who):
    title_block.apply_fields(root, changes, who)
    root.children[:] = [c for c in root.children if c.is_atom or c.name != "gr_text"]


@pytest.mark.parametrize(("damage", "item"), [
    (_wrong_value, "the title block"), (_other_field, "a field that was not named"), (_other_node, "everything but the title block")])
def test_a_corrupted_write_is_not_verified(tmp_path, monkeypatch, no_kicad, damage, item):
    pcb = _board(tmp_path, [_silk("a", 145, 80)])
    found = btb.propose_board_title_block(pcb, {"rev": "1"}, output_dir=_out(pcb))
    source = pcb.read_bytes()
    monkeypatch.setattr(btb, "_edit", damage)
    refused = btb.confirm_board_title_block(pcb, found["revision_token"])
    assert (refused["ok"], refused["code"]) == (False, "write_not_verified"), refused
    assert refused["mismatches"]["items"][0]["item"] == item
    assert pcb.read_bytes() == source and not _out(pcb).exists()


@pytest.mark.parametrize("what", ["reading", "drc"])
def test_a_reading_of_kicad_or_a_finding_beyond_the_proposal_refuses(tmp_path, monkeypatch, no_kicad, what):
    pcb = _board(tmp_path, [])
    found = btb.propose_board_title_block(pcb, {"rev": "1"}, output_dir=_out(pcb))
    if what == "reading":
        monkeypatch.setattr(btb, "_as_read", lambda p: {"rev": "other"})
    else:
        def new(p):
            return {"violations": [{"type": "silk_overlap", "severity": "warning"}] if _fields(p) else [], "unconnected_items": []}
        monkeypatch.setattr(btb.kicad_cli, "run_drc", new)
    refused = btb.confirm_board_title_block(pcb, found["revision_token"])
    assert refused["code"] == "write_not_verified" and not _out(pcb).exists(), refused


def test_the_drc_difference_of_a_variable_drawn_on_the_board_is_shown(tmp_path):
    pcb = _board(tmp_path, [_silk("a", 145, 80, "${TITLE}"), _silk("b", 152, 80)])
    _with_block(pcb, {"title": "i"})
    found = btb.propose_board_title_block(pcb, {"title": "a title long enough to reach the other text"}, output_dir=_out(pcb))
    assert found["drc"]["new"]["silk_overlap (warning)"] == 1, found["drc"]
    assert btb.confirm_board_title_block(pcb, found["revision_token"])["status"] == "applied"


def _drop_the_text(root):
    root.children[:] = [c for c in root.children if c.is_atom or c.name != "gr_text"]


def _another_old_value(root):
    title_block.apply_fields(root, {"rev": "since"}, "b")


@pytest.mark.parametrize("edit", [_drop_the_text, _another_old_value])
def test_a_board_changed_between_the_token_check_and_the_copy_is_refused(tmp_path, monkeypatch, no_kicad, edit):
    pcb = _with_block(_board(tmp_path, [_silk("a", 145, 80)]), {"rev": "0"})
    found = btb.propose_board_title_block(pcb, {"rev": "1"}, output_dir=_out(pcb))
    real = btb._project_copy

    def late(src, *args):
        monkeypatch.setattr(btb, "_project_copy", real)
        root = write_layer.load(src)
        edit(root)
        write_layer.save(root, src)
        return real(src, *args)

    monkeypatch.setattr(btb, "_project_copy", late)
    refused = btb.confirm_board_title_block(pcb, found["revision_token"])
    assert (refused["status"], refused["reason"]) == ("error", btb._DRIFT) and not _out(pcb).exists(), refused
    assert "output_pcb" not in refused and "nothing was written" in refused["note"], refused
    assert btb.confirm_board_title_block(pcb, found["revision_token"])["reason"].startswith(btb.checkpoint.NO_PROPOSAL)


def test_no_token_when_kicad_would_read_the_block_otherwise(tmp_path, monkeypatch, no_kicad):
    pcb = _board(tmp_path, [])
    monkeypatch.setattr(btb, "_as_read", lambda p: {"rev": "other"})
    refused = btb.propose_board_title_block(pcb, {"rev": "1"}, output_dir=_out(pcb))
    assert (refused["status"], refused["revision_token"]) == ("refused", None) and "KiCad would read" in refused["reason"], refused


@pytest.mark.parametrize("which", ["board", "root sheet"])
def test_no_token_when_a_file_changes_while_the_proposal_is_made(tmp_path, monkeypatch, no_kicad, which):
    pcb = _board(tmp_path, [])
    outside = tmp_path / "root.kicad_sch"
    shutil.copy(_root_sheet(pcb, {"rev": "A"}), outside)
    real = btb._drc

    def meanwhile(*args):
        _with_block(pcb if which == "board" else outside, {"company": "since"})
        return real(*args)

    monkeypatch.setattr(btb, "_drc", meanwhile)
    found = btb.propose_board_title_block(pcb, copy_from_root_sheet=True, schematic_path=outside, output_dir=_out(pcb))
    assert found["status"] == "incomplete" and "revision_token" not in found and "propose again" in found["reason"], found


def test_a_drc_report_without_its_lists_is_incomplete(tmp_path, monkeypatch, no_kicad):
    pcb = _board(tmp_path, [])
    monkeypatch.setattr(btb.kicad_cli, "run_drc", lambda p: {})
    found = btb.propose_board_title_block(pcb, {"rev": "1"}, output_dir=_out(pcb))
    assert found["status"] == "incomplete" and "no readable list" in found["reason"], found


def test_a_comment_key_that_only_looks_like_a_digit_is_refused_by_name(tmp_path):
    pcb = _board(tmp_path, [])
    refused = btb.propose_board_title_block(pcb, {"comments": {"\u00b2": "x"}}, output_dir=_out(pcb))
    assert refused["status"] == "refused" and "comment number" in refused["reason"], refused


def test_a_sheet_named_by_the_caller_is_not_vouched_for_as_the_root(tmp_path, no_kicad):
    pcb = _board(tmp_path, [])
    _root_sheet(pcb, {"rev": "A"})
    other = _root_sheet(pcb, {"rev": "B"}, "sub.kicad_sch")
    beside = btb.propose_board_title_block(pcb, copy_from_root_sheet=True, output_dir=_out(pcb))
    named = btb.propose_board_title_block(pcb, copy_from_root_sheet=True, schematic_path=other, output_dir=_out(pcb))
    assert "warnings" not in beside and [w["code"] for w in named["warnings"]] == ["root_sheet_not_checked"], named
