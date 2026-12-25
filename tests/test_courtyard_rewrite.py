"""Issue 250: rewrite the courtyard of adopted footprints in the library and on the board (propose/confirm)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from kicad_tools.schema import PCB

from boardproof import courtyard_rewrite as cr
from boardproof import footprint_courtyard as fc
from boardproof import kicad_cli, write_layer

from tests.test_courtyard_hull import c1206


def make_project(tmp_path: Path, *, flipped: bool = False, ok_too: bool = False) -> Path:
    """A project with a bad C_1206 and two copies (one turned), optionally a good C_OK."""
    proj = tmp_path / "proj"
    pretty = proj / "lib" / "project_parts.pretty"
    fp = c1206(pretty / "C_1206.kicad_mod")
    ok = c1206(pretty / "C_OK.kicad_mod", "C_OK", courtyard=(-2.6, -1.1, 2.6, 1.1))
    board = PCB.create(width=60.0, height=40.0, title="rw")
    board.add_footprint_from_file(fp, "C1", 10.0, 10.0)
    board.add_footprint_from_file(fp, "C2", 30.0, 12.0, rotation=90.0)
    if ok_too:
        board.add_footprint_from_file(ok, "C3", 20.0, 30.0)
    path = proj / "rw.kicad_pcb"
    write_layer.save_pcb(board, path)
    root = write_layer.load(path)
    for node in root.children:
        if not node.is_atom and node.name == "footprint":
            node.children[0] = write_layer.string("project_parts:" + str(node.get_string(0)))
            own = f"00000000-0000-0000-0000-{_ref(node):0>12}".lower()  # KiCad gives every footprint its own uuid
            node.children.insert(1, write_layer.SExp.list("uuid", write_layer.string(own)))
            if flipped and _ref(node) == "C2":
                node.find("layer").children[0] = write_layer.string("B.Cu")
    write_layer.save(root, path)
    return path


def _ref(node) -> str:
    return next(p.get_string(1) for p in node.find_all("property") if p.get_string(0) == "Reference")


def _bytes(root: Path) -> dict:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _propose(board: Path, tmp_path: Path, names=("C_1206",)) -> dict:
    found = cr.propose_courtyard_rewrite(board, list(names), output_dir=tmp_path / "out")
    assert found["status"] == "proposed", found
    return found


def _confirm_refused(board: Path, tmp_path: Path) -> dict:
    src_bytes = _bytes(board.parent)
    found = _propose(board, tmp_path)
    result = cr.confirm_courtyard_rewrite(board, found["revision_token"])
    assert result["status"] == "error" and result.get("ok") is False and result["code"] == "write_not_verified", result
    assert _bytes(board.parent) == src_bytes and not (tmp_path / "out").exists()
    return result


def test_a_courtyard_written_too_small_is_caught(tmp_path: Path, monkeypatch) -> None:
    board = make_project(tmp_path)
    real = fc.apply_box
    monkeypatch.setattr(fc, "apply_box", lambda root, box: real(root, [box[0] + 1, box[1], box[2] - 1, box[3]]))
    _confirm_refused(board, tmp_path)


def test_a_copy_that_moves_is_caught(tmp_path: Path, monkeypatch) -> None:
    board = make_project(tmp_path)
    real = fc.apply_box

    def moving(root, box):
        real(root, box)
        if root.name == "footprint" and root.find("at") is not None and root.get_string(0).startswith("project_parts:"):
            root.find("at").children[0] = write_layer.number(float(root.find("at").values[0]) + 0.5)

    monkeypatch.setattr(fc, "apply_box", moving)
    _confirm_refused(board, tmp_path)


def test_a_changed_node_outside_the_courtyards_is_caught(tmp_path: Path, monkeypatch) -> None:
    board = make_project(tmp_path)
    real = write_layer.save

    def dropping(root, path, *a, **k):
        if str(path).endswith(".kicad_pcb"):
            root.children[:] = [c for c in root.children if c.is_atom or c.name != "setup"]
        return real(root, path, *a, **k)

    monkeypatch.setattr(write_layer, "save", dropping)
    _confirm_refused(board, tmp_path)


def test_a_failure_in_the_write_leaves_the_source_alone(tmp_path: Path, monkeypatch) -> None:
    board = make_project(tmp_path)
    src_bytes = _bytes(board.parent)
    found = _propose(board, tmp_path)
    monkeypatch.setattr(fc, "fix", lambda root, margin=0.25: (_ for _ in ()).throw(RuntimeError("boom")))
    result = cr.confirm_courtyard_rewrite(board, found["revision_token"])
    assert result["status"] == "incomplete" and _bytes(board.parent) == src_bytes and not (tmp_path / "out").exists()


def _on_board(root) -> bool:
    return root.name == "footprint" and root.get_string(0).startswith("project_parts:")


def test_a_library_courtyard_written_too_small_is_caught_by_the_library_check_alone(tmp_path: Path, monkeypatch) -> None:
    board = make_project(tmp_path)
    real = fc.fix

    def small(root, margin=0.25):
        box = real(root, margin)
        fc.apply_box(root, [box[0] + 1, box[1], box[2] - 1, box[3]])  # the copies still get the right box
        return box

    monkeypatch.setattr(fc, "fix", small)
    _confirm_refused(board, tmp_path)


def test_a_copy_courtyard_written_too_small_is_caught_by_the_copy_check_alone(tmp_path: Path, monkeypatch) -> None:
    board = make_project(tmp_path)
    real = fc.apply_box
    monkeypatch.setattr(fc, "apply_box", lambda root, box: real(root, [box[0] + 1, box[1], box[2] - 1, box[3]] if _on_board(root) else box))
    _confirm_refused(board, tmp_path)


def test_a_top_level_node_changed_is_caught_by_the_node_comparison_alone(tmp_path: Path, monkeypatch) -> None:
    board = make_project(tmp_path)
    real = write_layer.save

    def changing(root, path, *a, **k):
        if str(path).endswith(".kicad_pcb"):
            root.find("version").children[0] = write_layer.number(1)  # same node count, same footprints
        return real(root, path, *a, **k)

    monkeypatch.setattr(write_layer, "save", changing)
    _confirm_refused(board, tmp_path)


def test_a_dropped_last_node_is_caught_by_the_node_count_alone(tmp_path: Path, monkeypatch) -> None:
    board = make_project(tmp_path)
    real = write_layer.save

    def dropping(root, path, *a, **k):
        if str(path).endswith(".kicad_pcb"):
            root.children[:] = root.children[:-1]  # every remaining index still lines up
        return real(root, path, *a, **k)

    monkeypatch.setattr(write_layer, "save", dropping)
    _confirm_refused(board, tmp_path)


def test_a_library_node_changed_outside_the_courtyard_is_caught_by_the_stripped_check_alone(tmp_path: Path, monkeypatch) -> None:
    board = make_project(tmp_path)
    real = fc.fix

    def touching(root, margin=0.25):
        box = real(root, margin)
        root.find("version").children[0] = write_layer.number(1)  # the courtyard stays right, the pads stay as they are
        return box

    monkeypatch.setattr(fc, "fix", touching)
    _confirm_refused(board, tmp_path)


# ---- issue 533: every written copy is measured against its own pads


def _boom(*args, **kwargs):
    raise kicad_cli.KicadCliError("boom")


def test_a_library_footprint_kicad_could_not_read_back_is_refused(tmp_path: Path, monkeypatch) -> None:
    board = make_project(tmp_path)
    monkeypatch.setattr(kicad_cli, "upgrade_footprint_library", _boom)
    found = cr.propose_courtyard_rewrite(board, ["C_1206"], output_dir=tmp_path / "out")
    assert found["status"] == "nothing_to_do" and "cannot be measured" in found["refused"][0]["reason"], found


# ---- issue 533 delta review 3


def test_a_failed_board_resave_raises_and_the_copies_are_unmeasured(tmp_path: Path, monkeypatch) -> None:
    board = make_project(tmp_path)
    token = _propose(board, tmp_path)["revision_token"]
    real = kicad_cli._run

    def failing(args, timeout=None):
        if args[:2] == ["pcb", "upgrade"]:  # non-zero exit, the scratch file left as it was
            return subprocess.CompletedProcess(args, 3, "", "cannot load")
        return real(args, timeout)

    monkeypatch.setattr(kicad_cli, "_run", failing)
    with pytest.raises(kicad_cli.KicadCliError, match="exited 3"):
        kicad_cli.upgrade_board(tmp_path / "x.kicad_pcb")
    result = cr.confirm_courtyard_rewrite(board, token)
    assert result["status"] == "rewritten_copies_still_short", result
    assert [c["reference"] for c in result["unmeasured_copies"]] == ["C1", "C2"]


def _as_modules(board: Path) -> None:
    """The older board format: (module ...) nodes, (fp_text reference ...) and (tstamp ...)."""
    root = write_layer.load(board)
    sexp, s = write_layer.SExp.list, write_layer.string
    for index, node in enumerate(root.children):
        if node.is_atom or node.name != "footprint":
            continue
        children = []
        for child in node.children:
            if not child.is_atom and child.name == "property" and child.get_string(0) == "Reference":
                child = sexp("fp_text", write_layer.symbol("reference"), s(child.get_string(1)), sexp("at", write_layer.number(0), write_layer.number(-2)), sexp("layer", s("F.SilkS")))
            elif not child.is_atom and child.name == "uuid":
                child = sexp("tstamp", *child.children)
            children.append(child)
        root.children[index] = sexp("module", *children)
    write_layer.save(root, board)


def test_a_grouped_copy_on_a_module_format_board_is_refused(tmp_path: Path) -> None:
    board = make_project(tmp_path)
    _as_modules(board)
    root = write_layer.load(board)
    member = next(n for n in root.children if not n.is_atom and n.name == "module")
    uid = str(next(c for c in member.children if not c.is_atom and c.name == "tstamp").values[0])
    root.append(write_layer.SExp.list(
        "group", write_layer.string("g"), write_layer.SExp.list("uuid", write_layer.string("00000000-0000-0000-0000-0000000000aa")),
        write_layer.SExp.list("members", write_layer.string(uid)),
    ))  # fmt: skip
    write_layer.save(root, board)
    found = cr.propose_courtyard_rewrite(board, ["C_1206"], output_dir=tmp_path / "out")
    assert found["status"] == "nothing_to_do" and "group" in found["refused"][0]["reason"], found
