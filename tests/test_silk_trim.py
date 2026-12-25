"""Issue 417: trim footprint silk at pads in the project's own footprint library (propose/confirm)."""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import SExp

from boardproof import footprint_silk, silk_trim, write_layer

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


def _silk_lines(file: Path) -> list[list[float]]:
    root = write_layer.load(file)
    out = []
    for n in root.children:
        if not n.is_atom and n.name == "fp_line" and n.find("layer").get_string(0) == "F.SilkS":
            out.append([float(v) for v in (*n.find("start").values[:2], *n.find("end").values[:2])])
    return sorted(out)


def _propose(board: Path, tmp_path: Path, names=("C_1206",)) -> dict:
    found = silk_trim.propose_silk_trim(board, list(names), gap_mm=0.2, output_dir=tmp_path / "out")
    assert found["status"] == "proposed", found
    return found


def test_propose_lists_the_cut_pieces_and_writes_nothing(tmp_path: Path) -> None:
    board = project(tmp_path)
    before = _bytes(board.parent)
    found = _propose(board, tmp_path, ("C_1206", "C_NOPE"))
    entry = found["trim"][0]
    assert entry["footprint"] == "C_1206" and len(entry["lines"]) == 1
    # worked example: half stroke 0.06 + gap 0.2 = 0.26 from the pad corner at 0.135 below the line -> dx 0.2222
    pieces = entry["lines"][0]["pieces"]
    assert [p[0] for p in pieces] == pytest.approx([-3, -0.6128, 2.5572], abs=2e-3)
    assert [p[2] for p in pieces] == pytest.approx([-2.5572, 0.6128, 3], abs=2e-3)
    assert {r["footprint"] for r in found["refused"]} == {"C_NOPE"}
    assert _bytes(board.parent) == before and not (tmp_path / "out").exists()


def test_confirm_trims_only_the_library_and_keeps_the_gap(tmp_path: Path) -> None:
    board = project(tmp_path)
    src = _bytes(board.parent)
    found = _propose(board, tmp_path)
    result = silk_trim.confirm_silk_trim(board, found["revision_token"])
    assert result["status"] == "trimmed", result
    assert _bytes(board.parent) == src
    out = Path(result["output_pcb"])
    assert out.read_bytes() == board.read_bytes()  # the board is never touched
    file = out.parent / LIB / "C_1206.kicad_mod"
    lines = _silk_lines(file)
    assert len(lines) == 4 and [-3.0, -2.0, 3.0, -2.0] in lines
    check = footprint_silk.check(write_layer.load(file), 0.2, None, None)
    assert [f for f in check["findings"] if f["check"] == "silk_to_pad"] == []


def test_nothing_to_trim_writes_nothing(tmp_path: Path) -> None:
    board = make_project(tmp_path)
    found = silk_trim.propose_silk_trim(board, ["C_1206"], gap_mm=0.2, output_dir=tmp_path / "out")
    assert found["status"] == "nothing_to_do" and found["revision_token"] is None
    assert "nothing to trim" in found["refused"][0]["reason"]


def test_a_stale_token_is_refused(tmp_path: Path) -> None:
    board = project(tmp_path)
    found = _propose(board, tmp_path)
    file = board.parent / LIB / "C_1206.kicad_mod"
    root = write_layer.load(file)
    root.children.append(_line(-3, -1.05, 3, -1.05))
    write_layer.save(root, file)
    result = silk_trim.confirm_silk_trim(board, found["revision_token"])
    assert result["status"] == "error" and not (tmp_path / "out").exists()


def test_a_wrong_cut_is_caught_by_the_self_check(tmp_path: Path, monkeypatch) -> None:
    board = project(tmp_path)
    src = _bytes(board.parent)
    found = _propose(board, tmp_path)
    real = silk_trim._apply
    monkeypatch.setattr(silk_trim, "_apply", lambda root, lines: real(root, [{**ln, "pieces": [[-3, -1, 3, -1]]} for ln in lines]))
    result = silk_trim.confirm_silk_trim(board, found["revision_token"])
    assert result["status"] == "error" and result.get("ok") is False and result["code"] == "write_not_verified", result
    assert _bytes(board.parent) == src and not (tmp_path / "out").exists()


def test_bad_input_is_refused(tmp_path: Path) -> None:
    board = project(tmp_path)
    assert silk_trim.propose_silk_trim(board, ["../x"], gap_mm=0.2)["status"] == "error"
    assert silk_trim.propose_silk_trim(board, ["C_1206"], gap_mm=-1)["status"] == "error"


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


def test_a_custom_pad_is_cut_around_the_box_of_its_primitives(tmp_path: Path) -> None:
    board = make_project(tmp_path)
    file = board.parent / LIB / "L.kicad_mod"
    pts = SExp.list("pts", *[SExp.list("xy", _n(x), _n(y)) for x, y in ((0, 0), (1, 0), (1, 0.2), (0.2, 0.2), (0.2, 1), (0, 1))])
    custom = SExp.list(
        "pad", _s("1"), write_layer.symbol("smd"), write_layer.symbol("custom"), SExp.list("at", _n(0), _n(0)),
        SExp.list("size", _n(0.5), _n(0.5)), SExp.list("layers", _s("F.Cu"), _s("F.Mask")),
        SExp.list("primitives", SExp.list("gr_poly", pts, SExp.list("width", _n(0)))),
    )  # fmt: skip
    write_layer.save(SExp.list("footprint", _s("L"), SExp.list("version", _n(20241229)), SExp.list("layer", _s("F.Cu")), custom, _line(-3, -1.2, 3, -1.2)), file)
    found = silk_trim.propose_silk_trim(board, ["L"], gap_mm=0.2, output_dir=tmp_path / "out")
    # an L of reach 1 measured as the box +-1 (never smaller than the copper): 0.2 below it, reach 0.261 -> dx 0.1677
    pieces = found["trim"][0]["lines"][0]["pieces"]
    assert [v for p in pieces for v in (p[0], p[2])] == pytest.approx([-3, -1.1677, 1.1677, 3], abs=2e-3)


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
