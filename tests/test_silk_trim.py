"""Issue 417: trim footprint silk at pads in the project's own footprint library (propose/confirm)."""

from __future__ import annotations

from pathlib import Path

from kicad_tools.sexp import SExp

from boardproof import silk_trim, write_layer

from tests.test_courtyard_hull import _n, _s
from tests.test_courtyard_rewrite import make_project

LIB = Path("lib") / "project_parts.pretty"


def _line(x0: float, y0: float, x1: float, y1: float, layer: str = "F.SilkS") -> SExp:
    return SExp.list(
        "fp_line", SExp.list("start", _n(x0), _n(y0)), SExp.list("end", _n(x1), _n(y1)),
        SExp.list("stroke", SExp.list("width", _n(0.12)), SExp.list("type", write_layer.symbol("solid"))),
        SExp.list("layer", _s(layer)), SExp.list("uuid", _s("00000000-0000-0000-0000-00000000000" + str(int(abs(y0))))),
    )  # fmt: skip


def project(tmp_path: Path) -> Path:
    """C_1206 (pads 1.5 x 1.73 at x = +-1.585) with a silk line 0.135 mm above the pads and one far away."""
    board = make_project(tmp_path)
    file = board.parent / LIB / "C_1206.kicad_mod"
    root = write_layer.load(file)
    root.children.extend([_line(-3, -1, 3, -1), _line(-3, -2, 3, -2)])
    write_layer.save(root, file)
    return board


def _bytes(root: Path) -> dict:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _propose(board: Path, tmp_path: Path, names=("C_1206",)) -> dict:
    found = silk_trim.propose_silk_trim(board, list(names), gap_mm=0.2, output_dir=tmp_path / "out")
    assert found["status"] == "proposed", found
    return found


def test_a_wrong_cut_is_caught_by_the_self_check(tmp_path: Path, monkeypatch) -> None:
    board = project(tmp_path)
    src = _bytes(board.parent)
    found = _propose(board, tmp_path)
    real = silk_trim._apply
    monkeypatch.setattr(silk_trim, "_apply", lambda root, lines: real(root, [{**ln, "pieces": [[-3, -1, 3, -1]]} for ln in lines]))
    result = silk_trim.confirm_silk_trim(board, found["revision_token"])
    assert result["status"] == "error" and result.get("ok") is False and result["code"] == "write_not_verified", result
    assert _bytes(board.parent) == src and not (tmp_path / "out").exists()


def _refused_by(board: Path, tmp_path: Path, item: str) -> None:
    src = _bytes(board.parent)
    found = _propose(board, tmp_path)
    result = silk_trim.confirm_silk_trim(board, found["revision_token"])
    assert result["status"] == "error" and result.get("ok") is False and result["code"] == "write_not_verified", result
    assert item in str(result), result
    assert _bytes(board.parent) == src and not (tmp_path / "out").exists()


def test_a_line_kept_too_close_is_caught_by_the_gap_guard(tmp_path: Path, monkeypatch) -> None:
    board = project(tmp_path)
    monkeypatch.setattr(silk_trim, "_digest", lambda plan, gap: "same")  # the drift guard is not under test here
    found = _propose(board, tmp_path)
    monkeypatch.setattr(silk_trim, "_pieces", lambda p, q, cuts: [[*p, *q]])  # plan and write keep the whole line
    src = _bytes(board.parent)
    result = silk_trim.confirm_silk_trim(board, found["revision_token"])
    assert result.get("code") == "write_not_verified" and "silk line gap to pads" in str(result), result
    assert "'silk lines'" not in str(result)  # the planned set matched: only the gap guard fired
    assert _bytes(board.parent) == src and not (tmp_path / "out").exists()


def test_another_node_changed_is_caught(tmp_path: Path, monkeypatch) -> None:
    board = project(tmp_path)
    real = silk_trim._apply

    def apply(root, lines):
        real(root, lines)
        root.children[:] = [n for n in root.children if n.is_atom or n.name != "attr"]

    monkeypatch.setattr(silk_trim, "_apply", apply)
    _refused_by(board, tmp_path, "nodes other than the silk lines")


def test_a_changed_board_is_caught(tmp_path: Path, monkeypatch) -> None:
    from boardproof import checkpoint

    board = project(tmp_path)
    real = checkpoint.copy_project

    def copy(*args, **kwargs):
        pcb = real(*args, **kwargs)
        root = write_layer.load(pcb)
        root.children.pop()  # the copied board loses its last node
        write_layer.save(root, pcb)
        return pcb

    monkeypatch.setattr(checkpoint, "copy_project", copy)
    _refused_by(board, tmp_path, "'board'")


def test_silk_over_an_npth_copper_ring_is_trimmed_and_over_a_bare_hole_is_not() -> None:
    # issue 422: KiCad gives an np_thru_hole pad larger than its drill copper (kicad-cli 10.0 fp export svg)
    def fp(size: float) -> SExp:
        hole = SExp.list(
            "pad", _s(""), write_layer.symbol("np_thru_hole"), write_layer.symbol("circle"), SExp.list("at", _n(0), _n(0)),
            SExp.list("size", _n(size), _n(size)), SExp.list("drill", _n(2)), SExp.list("layers", _s("*.Cu"), _s("*.Mask")),
        )  # fmt: skip
        return SExp.list("footprint", _s("H"), SExp.list("version", _n(20241229)), SExp.list("layer", _s("F.Cu")), hole, _line(-3, -1.2, 3, -1.2))

    assert len(silk_trim._plan_footprint(fp(3), 0.2)["lines"]) == 1
    assert silk_trim._plan_footprint(fp(2), 0.2)["lines"] == []
