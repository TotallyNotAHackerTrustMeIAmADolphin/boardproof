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


def _copies(pcb: Path) -> dict:
    root = write_layer.load(pcb)
    return {_ref(n): n for n in root.children if not n.is_atom and n.name == "footprint"}


def _bytes(root: Path) -> dict:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _propose(board: Path, tmp_path: Path, names=("C_1206",)) -> dict:
    found = cr.propose_courtyard_rewrite(board, list(names), output_dir=tmp_path / "out")
    assert found["status"] == "proposed", found
    return found


def test_propose_lists_before_after_and_copies_and_writes_nothing(tmp_path: Path) -> None:
    board = make_project(tmp_path, ok_too=True)
    before = _bytes(board.parent)
    found = _propose(board, tmp_path, ("C_1206", "C_OK", "C_NOPE"))
    entry = found["rewrite"][0]
    assert entry["footprint"] == "C_1206" and entry["courtyard_after"] == [-2.59, -1.12, 2.59, 1.12]
    assert entry["placed_copies"] == ["C1", "C2"] and entry["uncovered_pads"] == ["1", "2"]
    reasons = {r["footprint"]: r["reason"] for r in found["refused"]}
    assert "already encloses" in reasons["C_OK"] and "not in" in reasons["C_NOPE"]
    assert _bytes(board.parent) == before and not (tmp_path / "out").exists()


def test_confirm_rewrites_library_and_copies_without_moving_them(tmp_path: Path) -> None:
    board = make_project(tmp_path)
    src_bytes = _bytes(board.parent)
    found = _propose(board, tmp_path)
    old = _copies(board)
    result = cr.confirm_courtyard_rewrite(board, found["revision_token"])
    assert result["status"] == "rewritten", result
    assert _bytes(board.parent) == src_bytes  # the source project is untouched
    new_board = Path(result["output_pcb"])
    listed = fc.list_adopted(new_board)
    assert listed["status"] == "ok" and listed["violations"] == []
    new = _copies(new_board)
    for ref in ("C1", "C2"):
        assert write_layer.serialise(new[ref].find("at"), compact=True) == write_layer.serialise(old[ref].find("at"), compact=True)
        assert fc._courtyard(new[ref]) == (-2.59, -1.12, 2.59, 1.12)
        assert [p.find("at").values for p in new[ref].find_all("pad")] == [p.find("at").values for p in old[ref].find_all("pad")]


def test_a_flipped_copy_refuses_the_footprint_and_an_empty_list_is_refused(tmp_path: Path) -> None:
    board = make_project(tmp_path, flipped=True)
    found = cr.propose_courtyard_rewrite(board, ["C_1206"], output_dir=tmp_path / "out")
    assert found["status"] == "nothing_to_do" and "C2" in found["refused"][0]["reason"]
    assert cr.propose_courtyard_rewrite(board, [])["status"] == "error"
    assert cr.propose_courtyard_rewrite(board, ["../x"])["status"] == "error"


def test_a_copy_in_a_group_refuses_the_footprint(tmp_path: Path) -> None:
    board = make_project(tmp_path)
    root = write_layer.load(board)
    uid = str(next(n for n in root.children if not n.is_atom and n.name == "footprint").find("uuid").values[0])
    root.append(write_layer.SExp.list(
        "group", write_layer.string("g"), write_layer.SExp.list("uuid", write_layer.string("00000000-0000-0000-0000-0000000000aa")),
        write_layer.SExp.list("members", write_layer.string(uid)),
    ))  # fmt: skip
    write_layer.save(root, board)
    found = cr.propose_courtyard_rewrite(board, ["C_1206"], output_dir=tmp_path / "out")
    assert found["status"] == "nothing_to_do" and "group" in found["refused"][0]["reason"]


def test_a_stale_token_after_the_library_changes_is_refused(tmp_path: Path) -> None:
    board = make_project(tmp_path)
    found = _propose(board, tmp_path)
    c1206(board.parent / "lib" / "project_parts.pretty" / "C_1206.kicad_mod", courtyard=(-1.0, -0.5, 1.0, 0.5))
    result = cr.confirm_courtyard_rewrite(board, found["revision_token"])
    assert result["status"] == "error" and not (tmp_path / "out").exists()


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


@pytest.mark.parametrize("flip", [False])
def test_nothing_to_do_for_a_good_library(tmp_path: Path, flip: bool) -> None:
    board = make_project(tmp_path, ok_too=True)
    assert cr.propose_courtyard_rewrite(board, ["C_OK"])["status"] == "nothing_to_do"


# ---- each self-check alone: every corruption below is caught by exactly one check (mutation-tested one by one)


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


def test_a_plan_that_drifts_between_propose_and_confirm_is_refused_by_the_digest_alone(tmp_path: Path, monkeypatch) -> None:
    board = make_project(tmp_path)
    src_bytes = _bytes(board.parent)
    found = _propose(board, tmp_path)
    real = cr._plan

    def drifting(*a, **k):
        plan = real(*a, **k)
        plan["rewrite"][0]["placed_copies"] = [*plan["rewrite"][0]["placed_copies"], "C99"]  # the source files are unchanged
        return plan

    monkeypatch.setattr(cr, "_plan", drifting)
    result = cr.confirm_courtyard_rewrite(board, found["revision_token"])
    assert result["status"] == "error" and result.get("stale") is True, result
    assert _bytes(board.parent) == src_bytes and not (tmp_path / "out").exists()


@pytest.mark.parametrize("linked", ["other_lib:C_1206", "C_1206"])
def test_a_copy_under_another_library_prefix_refuses_the_footprint(tmp_path: Path, linked: str) -> None:
    board = make_project(tmp_path)
    root = write_layer.load(board)
    c2 = next(n for n in root.children if not n.is_atom and n.name == "footprint" and _ref(n) == "C2")
    c2.children[0] = write_layer.string(linked)
    write_layer.save(root, board)
    found = cr.propose_courtyard_rewrite(board, ["C_1206"], output_dir=tmp_path / "out")
    assert found["status"] == "nothing_to_do", found
    assert "C2" in found["refused"][0]["reason"] and "another library prefix" in found["refused"][0]["reason"]


# ---- issue 533: every written copy is measured against its own pads


def _add_to_pad(node, extra) -> None:
    node.find_all("pad")[0].append(extra)


def test_a_zero_offset_and_a_zero_rect_delta_are_measured(tmp_path: Path) -> None:
    board = make_project(tmp_path)
    file = board.parent / "lib" / "project_parts.pretty" / "C_1206.kicad_mod"
    root = write_layer.load(file)
    sexp, n = write_layer.SExp.list, write_layer.number
    _add_to_pad(root, sexp("drill", sexp("offset", n(0), n(0))))
    _add_to_pad(root, sexp("rect_delta", n(0), n(0)))
    write_layer.save(root, file)
    assert _propose(board, tmp_path)["rewrite"][0]["footprint"] == "C_1206"


def _boom(*args, **kwargs):
    raise kicad_cli.KicadCliError("boom")


def test_a_library_footprint_kicad_could_not_read_back_is_refused(tmp_path: Path, monkeypatch) -> None:
    board = make_project(tmp_path)
    monkeypatch.setattr(kicad_cli, "upgrade_footprint_library", _boom)
    found = cr.propose_courtyard_rewrite(board, ["C_1206"], output_dir=tmp_path / "out")
    assert found["status"] == "nothing_to_do" and "cannot be measured" in found["refused"][0]["reason"], found


# ---- issue 533 review: only proven pad forms are measured


def _custom_pad(node, *primitives, anchor: str = "rect", size: tuple[float, float] = (1.5, 1.73)) -> None:
    sexp, sym = write_layer.SExp.list, write_layer.symbol
    pad = node.find_all("pad")[0]
    pad.children[2] = sym("custom")
    dims = pad.find("size")
    dims.children[0], dims.children[1] = write_layer.number(size[0]), write_layer.number(size[1])
    pad.append(sexp("options", sexp("clearance", sym("outline")), sexp("anchor", sym(anchor))))
    pad.append(sexp("primitives", *primitives))


def _poly(*pts, extra=()):
    sexp = write_layer.SExp.list
    return sexp("gr_poly", sexp("pts", *pts), sexp("width", write_layer.number(0.1)), *extra)


def _pt(name: str, x: float, y: float):
    return write_layer.SExp.list(name, write_layer.number(x), write_layer.number(y))


def _unproven_form(kind: str, node) -> None:
    sexp, n, sym = write_layer.SExp.list, write_layer.number, write_layer.symbol

    def xy(x, y):
        return _pt("xy", x, y)

    pad = node.find_all("pad")[0]
    if kind == "arc in a polygon":
        arc = sexp("arc", _pt("start", 0, 0), _pt("mid", -5, 3), _pt("end", 0, 6))
        _custom_pad(node, _poly(xy(0, 0), arc, xy(0.5, 0.5)))
    elif kind == "unequal circle":
        pad.children[2] = sym("circle")
    elif kind == "unequal circle anchor":
        _custom_pad(node, _poly(xy(0, 0), xy(0.1, 0), xy(0, 0.1)), anchor="circle")
    elif kind == "unknown pad token":
        pad.append(sexp("future_growth", n(1)))
    elif kind == "unknown pad shape":
        pad.children[2] = sym("star")
    elif kind == "unknown primitive token":
        _custom_pad(node, _poly(xy(0, 0), xy(0.1, 0), xy(0, 0.1), extra=(sexp("radius", n(1)),)))
    elif kind == "repeated size":
        pad.append(sexp("size", n(9), n(9)))
    elif kind == "repeated drill offset":  # KiCad takes the last one
        pad.append(sexp("drill", n(0.5), _pt("offset", 0, 0), _pt("offset", -6, 0)))
    elif kind == "repeated anchor":
        _custom_pad(node, _poly(xy(0, 0), xy(0.1, 0), xy(0, 0.1)), size=(2.0, 0.5))
        pad.find("options").append(sexp("anchor", sym("circle")))
    elif kind == "repeated stroke width":
        stroke = sexp("stroke", sexp("width", n(0.1)), sexp("width", n(12)), sexp("type", sym("solid")))
        _custom_pad(node, sexp("gr_line", _pt("start", 0, 0), _pt("end", 0, 0.5), stroke))


def test_a_proven_custom_pad_is_measured(tmp_path: Path) -> None:
    board = make_project(tmp_path)
    file = board.parent / "lib" / "project_parts.pretty" / "C_1206.kicad_mod"
    root = write_layer.load(file)
    _custom_pad(root, _poly(_pt("xy", 0, 0), _pt("xy", 0.5, 0), _pt("xy", 0, 0.5)), anchor="circle", size=(1.5, 1.5))
    write_layer.save(root, file)
    assert _propose(board, tmp_path)["rewrite"][0]["footprint"] == "C_1206"


@pytest.mark.parametrize("kind", ["unknown pad token", "unknown pad shape", "unknown primitive token"])
def test_a_form_this_kicad_does_not_write_is_not_proven_either(tmp_path: Path, kind: str) -> None:
    root = write_layer.load(c1206(tmp_path / "C_1206.kicad_mod"))
    fc.check(root)
    _unproven_form(kind, root)  # not saved: KiCad's parse check refuses it
    with pytest.raises(fc.UnmeasuredPads, match="not measured"):
        fc.check(root)


# ---- issue 533 delta review 2: a copy is measured as KiCad reads it, not as its text first says


def test_a_measurement_that_raises_on_a_copy_is_unmeasured_never_enclosed(tmp_path: Path, monkeypatch) -> None:
    board = make_project(tmp_path)
    token = _propose(board, tmp_path)["revision_token"]
    real = fc.check

    def raising(root, *args, **kwargs):
        if _ref(root) in ("C1", "C2"):  # a placed copy, not the library footprint
            raise ValueError("cannot read a number")
        return real(root, *args, **kwargs)

    monkeypatch.setattr(fc, "check", raising)
    result = cr.confirm_courtyard_rewrite(board, token)
    assert result["status"] == "rewritten_copies_still_short", result
    assert [c["reference"] for c in result["unmeasured_copies"]] == ["C1", "C2"]


def test_a_copy_whose_courtyard_arc_is_not_measured_is_refused_at_the_proposal(tmp_path: Path) -> None:
    board = make_project(tmp_path)
    root = write_layer.load(board)
    c2 = next(n for n in root.children if not n.is_atom and n.name == "footprint" and _ref(n) == "C2")
    sexp, n = write_layer.SExp.list, write_layer.number
    c2.append(sexp("fp_arc", _pt("start", -1.859996, 0.058484), _pt("mid", 0.130973, -1.817552), _pt("end", -0.841612, 2.264968),
                   sexp("stroke", sexp("width", n(0.05)), sexp("type", write_layer.symbol("solid"))), sexp("layer", write_layer.string("F.CrtYd"))))  # fmt: skip
    write_layer.save(root, board)
    before = _bytes(board.parent)
    found = cr.propose_courtyard_rewrite(board, ["C_1206"], output_dir=tmp_path / "out")
    assert found["status"] == "nothing_to_do" and "C2" in found["refused"][0]["reason"] and "middle" in found["refused"][0]["reason"], found
    assert _bytes(board.parent) == before


# ---- issue 533 delta review 3


def test_a_kicad_cli_failure_at_confirm_keeps_the_token_and_a_retry_succeeds(tmp_path: Path, monkeypatch) -> None:
    board = make_project(tmp_path)
    src_bytes = _bytes(board.parent)
    token = _propose(board, tmp_path)["revision_token"]
    with monkeypatch.context() as patch:
        patch.setattr(kicad_cli, "upgrade_footprint_library", _boom)
        failed = cr.confirm_courtyard_rewrite(board, token)
    assert failed["status"] == "incomplete" and not failed.get("stale"), failed
    assert "cannot be measured" in failed["reason"] and "boom" in failed["reason"] and "still valid" in failed["note"]
    assert _bytes(board.parent) == src_bytes and not (tmp_path / "out").exists()
    assert cr.confirm_courtyard_rewrite(board, token)["status"] == "rewritten"


def test_a_courtyard_kicad_reads_differently_refuses_the_footprint(tmp_path: Path) -> None:
    board = make_project(tmp_path)
    file = board.parent / "lib" / "project_parts.pretty" / "C_1206.kicad_mod"
    root = write_layer.load(file)
    rect = next(c for c in root.children if not c.is_atom and c.name == "fp_rect")
    # a second (layer): KiCad takes it, so for KiCad there is no courtyard; pads box and uncovered pads stay as they are
    rect.append(write_layer.SExp.list("layer", write_layer.string("F.Fab")))
    write_layer.save(root, file)
    found = cr.propose_courtyard_rewrite(board, ["C_1206"], output_dir=tmp_path / "out")
    assert found["status"] == "nothing_to_do" and "differently from its text" in found["refused"][0]["reason"], found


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


def test_a_footprint_that_already_failed_to_measure_at_propose_does_not_block_the_confirm(tmp_path: Path, monkeypatch) -> None:
    board = make_project(tmp_path, ok_too=True)
    real = kicad_cli.upgrade_footprint_library

    def failing_for_one(pretty, timeout=None):
        if (Path(pretty) / "C_OK.kicad_mod").is_file():
            _boom()
        return real(pretty, timeout)

    monkeypatch.setattr(kicad_cli, "upgrade_footprint_library", failing_for_one)
    found = _propose(board, tmp_path, ("C_1206", "C_OK"))
    assert [r["footprint"] for r in found["refused"]] == ["C_OK"]
    assert cr.confirm_courtyard_rewrite(board, found["revision_token"])["status"] == "rewritten"
