"""Issue 528: correct the courtyard of placed footprints on the board only (propose/confirm)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from boardproof import courtyard_rewrite as cr
from boardproof import footprint_courtyard as fc
from boardproof import write_layer

from tests.test_board_courtyard_check import _scenario
from tests.test_courtyard_hull import _tools, c1206
from tests.test_courtyard_pad_forms import _kicad_python
from tests.test_courtyard_rewrite import _bytes, _copies, make_project

_SX = write_layer.SExp


def _propose(board: Path, tmp_path: Path, references: list[str]) -> dict:
    found = cr.propose_board_courtyard_rewrite(board, references, output_dir=tmp_path / "out")
    assert found["status"] == "proposed", found
    return found


def _confirm(board: Path, token: str) -> dict:
    return cr.confirm_board_courtyard_rewrite(board, token)


def _edit(board: Path, ref: str, change) -> None:
    root = write_layer.load(board)
    change(root, next(n for n in root.children if not n.is_atom and n.name == "footprint" and cr._reference(n) == ref))
    write_layer.save(root, board)


def _to_back(root, node) -> None:
    node.find("layer").children[0] = write_layer.string("B.Cu")


def _court_layers(node) -> list[str]:
    return [i.find("layer").get_string(0) for i in fc._crtyd_items(node)]


def test_a_turned_copy_and_a_group_member_are_corrected_and_nothing_else_changes(tmp_path: Path) -> None:
    board = _scenario(tmp_path, "group")  # C2 is turned by 90 degrees and listed by a group
    _edit(board, "C1", lambda root, node: node.children.insert(1, _SX.list("locked", write_layer.symbol("yes"))))
    before = _bytes(board.parent)
    found = _propose(board, tmp_path, ["C1", "C2"])
    assert [(e["reference"], e["courtyard_after"]) for e in found["rewrite"]] == [("C1", [-2.59, -1.12, 2.59, 1.12]), ("C2", [-2.59, -1.12, 2.59, 1.12])]
    assert "differ from its library" in found["note"] and _bytes(board.parent) == before

    result = _tools()["confirm_board_courtyard_rewrite"](str(board), found["revision_token"])
    assert result["status"] == "rewritten" and result["new_drc_errors"] == [], result
    assert result["pcb_path"] == result["output_pcb"] and result["source_pcb"] == str(board)
    assert _bytes(board.parent) == before
    out = Path(result["output_pcb"])
    assert (out.parent / "lib/project_parts.pretty/C_1206.kicad_mod").read_bytes() == before["lib/project_parts.pretty/C_1206.kicad_mod"]
    old, new = _copies(board), _copies(out)
    for ref in ("C1", "C2"):
        assert cr._stripped(new[ref]) == cr._stripped(old[ref])
        assert fc.check(new[ref], placed=True)["encloses"] and _court_layers(new[ref]) == ["F.CrtYd"]


def test_another_library_and_a_back_side_copy_without_courtyard_land_on_their_side(tmp_path: Path) -> None:
    board = _scenario(tmp_path, "other_prefix")  # C1 is Capacitor_SMD:C_1206
    def back_without_courtyard(root, node) -> None:
        _to_back(root, node)
        for item in fc._crtyd_items(node):
            node.children.remove(item)

    _edit(board, "C2", back_without_courtyard)
    found = _propose(board, tmp_path, ["C1", "C2"])
    assert [(e["side"], e["courtyard_layer"]) for e in found["rewrite"]] == [("front", "F.CrtYd"), ("back", "B.CrtYd")]
    result = _confirm(board, found["revision_token"])
    assert result["status"] == "rewritten", result
    assert _court_layers(_copies(Path(result["output_pcb"]))["C2"]) == ["B.CrtYd"]


def test_refusals_are_listed_with_the_reason(tmp_path: Path) -> None:
    board = make_project(tmp_path, flipped=True, ok_too=True)  # C2 on B.Cu with its courtyard left on F.CrtYd
    found = cr.propose_board_courtyard_rewrite(board, ["C2", "C3", "R9"], output_dir=tmp_path / "out")
    assert found["status"] == "nothing_to_do" and found["revision_token"] is None
    why = {r["reference"]: r["reason"] for r in found["refused"]}
    assert "on F.CrtYd although" in why["C2"] and "already encloses" in why["C3"] and "no footprint" in why["R9"]
    assert cr.propose_board_courtyard_rewrite(board, [], output_dir=tmp_path / "out")["status"] == "error"

    def text_on_courtyard(root, node) -> None:
        node.append(_SX.list("fp_text", write_layer.symbol("user"), write_layer.string("x"), _SX.list("at", write_layer.number(0), write_layer.number(0)),
                             _SX.list("layer", write_layer.string("F.CrtYd"))))

    def grouped_item(root, node) -> None:
        uid = "22222222-2222-2222-2222-222222222222"
        fc._crtyd_items(node)[0].append(_SX.list("uuid", write_layer.string(uid)))
        node.append(_SX.list("group", write_layer.string(""), _SX.list("uuid", write_layer.string("33333333-3333-3333-3333-333333333333")),
                             _SX.list("members", write_layer.string(uid))))

    for change, words in ((text_on_courtyard, "fp_text"), (grouped_item, "group lists")):
        other = make_project(tmp_path / words.split()[0])
        _edit(other, "C1", change)
        refused = cr.propose_board_courtyard_rewrite(other, ["C1"], output_dir=tmp_path / "out")["refused"]
        assert words in refused[0]["reason"], refused


def test_a_shared_reference_is_refused(tmp_path: Path) -> None:
    board = make_project(tmp_path)

    def rename(root, node) -> None:
        next(p for p in node.find_all("property") if p.get_string(0) == "Reference").children[1] = write_layer.string("C1")

    _edit(board, "C2", rename)
    found = cr.propose_board_courtyard_rewrite(board, ["C1"], output_dir=tmp_path / "out")
    assert found["refused"][0]["code"] == "ambiguous_reference" and len(found["refused"][0]["which"]) == 2


def test_each_confirm_names_the_right_tool_for_the_others_token_and_keeps_it(tmp_path: Path) -> None:
    board = make_project(tmp_path)
    library = cr.propose_courtyard_rewrite(board, ["C_1206"], output_dir=tmp_path / "lib_out")["revision_token"]
    placed = _propose(board, tmp_path, ["C1"])["revision_token"]
    wrong = _confirm(board, library)
    assert wrong["status"] == "error" and "with confirm_courtyard_rewrite" in wrong["reason"], wrong
    wrong = cr.confirm_courtyard_rewrite(board, placed)
    assert wrong["status"] == "error" and "with confirm_board_courtyard_rewrite" in wrong["reason"], wrong
    assert not (tmp_path / "out").exists() and not (tmp_path / "lib_out").exists()
    assert _confirm(board, placed)["status"] == "rewritten"


def test_a_new_courtyard_overlap_is_named(tmp_path: Path) -> None:
    board = make_project(tmp_path)

    def beside_c1(root, node) -> None:  # 4.9 mm right of C1: the old courtyards do not overlap, the corrected ones do
        c1 = next(n for n in root.children if not n.is_atom and n.name == "footprint" and cr._reference(n) == "C1")
        x, y = (float(v) for v in c1.find("at").values[:2])  # the raw page position, not the one the helper was given
        node.find("at").children[:] = [write_layer.number(x + 4.9), write_layer.number(y)]
        for pad in node.find_all("pad"):
            del pad.find("at").children[2:]

    _edit(board, "C2", beside_c1)
    result = _confirm(board, _propose(board, tmp_path, ["C1", "C2"])["revision_token"])
    assert result["status"] == "rewritten", result
    assert [e["type"] for e in result["new_drc_errors"]] == ["courtyards_overlap"], result
    assert "new_drc_errors" in result["note"]


def _refused(board: Path, tmp_path: Path) -> list[str]:
    result = _confirm(board, _propose(board, tmp_path, ["C1"])["revision_token"])
    assert result["ok"] is False and result["code"] == "write_not_verified", result
    assert not (tmp_path / "out").exists()
    return [m["item"] for m in result["mismatches"]["items"]]


def test_a_courtyard_written_too_small_is_caught(tmp_path: Path, monkeypatch) -> None:
    real = fc.apply_box
    monkeypatch.setattr(fc, "apply_box", lambda node, box, layer=None: real(node, [-1.0, -1.0, 1.0, 1.0], layer))
    assert "C1 courtyard box" in _refused(make_project(tmp_path), tmp_path)


def test_a_courtyard_on_the_wrong_side_is_caught(tmp_path: Path, monkeypatch) -> None:
    real = fc.apply_box
    monkeypatch.setattr(fc, "apply_box", lambda node, box, layer=None: real(node, box, "B.CrtYd"))
    assert "C1 courtyard layer" in _refused(make_project(tmp_path), tmp_path)


def test_a_footprint_that_moves_is_caught(tmp_path: Path, monkeypatch) -> None:
    real = fc.apply_box

    def move(node, box, layer=None) -> None:
        real(node, box, layer)
        node.find("at").children[0] = write_layer.number(11.0)

    monkeypatch.setattr(fc, "apply_box", move)
    assert "C1 outside its courtyard" in _refused(make_project(tmp_path), tmp_path)


def test_a_written_library_file_is_caught(tmp_path: Path, monkeypatch) -> None:
    board = make_project(tmp_path)
    real = write_layer.save

    def also_library(node, path, *a, **k):
        real(node, path, *a, **k)
        if Path(path).name == board.name and (lib := Path(path).parent / "lib/project_parts.pretty/C_1206.kicad_mod").is_file():
            c1206(lib, courtyard=(-3.0, -2.0, 3.0, 2.0))

    token = _propose(board, tmp_path, ["C1"])["revision_token"]
    monkeypatch.setattr(write_layer, "save", also_library)
    result = _confirm(board, token)
    assert result["code"] == "write_not_verified" and result["mismatches"]["items"][0]["item"] == "library file", result


def test_an_l_shaped_courtyard_is_not_said_to_enclose_its_pads(tmp_path: Path) -> None:
    """Only the box round the courtyard is compared, so the reason claims no more than that."""
    board = make_project(tmp_path)

    def l_shape(root, node) -> None:
        for item in fc._crtyd_items(node):
            node.children.remove(item)
        points = [(-3, -2), (3, -2), (3, -1.5), (0, -1.5), (0, 2), (-3, 2)]  # pad 2 lies in the notch
        node.append(_SX.list("fp_poly", _SX.list("pts", *[_SX.list("xy", write_layer.number(x), write_layer.number(y)) for x, y in points]),
                             _SX.list("layer", write_layer.string("F.CrtYd"))))

    _edit(board, "C1", l_shape)
    why = cr.propose_board_courtyard_rewrite(board, ["C1"], output_dir=tmp_path / "out")["refused"][0]["reason"]
    assert "the box round its courtyard" in why and "outline itself is not checked" in why, why


def test_a_change_to_another_footprint_is_caught(tmp_path: Path, monkeypatch) -> None:
    board = make_project(tmp_path)
    token = _propose(board, tmp_path, ["C1"])["revision_token"]
    real = write_layer.save

    def also_c2(node, path, *a, **k):
        if Path(path).name == board.name:
            other = next(n for n in node.children if not n.is_atom and n.name == "footprint" and cr._reference(n) == "C2")
            other.find("at").children[0] = write_layer.number(11.0)
        real(node, path, *a, **k)

    monkeypatch.setattr(write_layer, "save", also_c2)
    result = _confirm(board, token)
    assert result["code"] == "write_not_verified" and result["mismatches"]["items"][0]["item"].startswith("top-level node"), result
    assert not (tmp_path / "out").exists()


def test_a_second_courtyard_shape_is_caught(tmp_path: Path, monkeypatch) -> None:
    real = fc.apply_box

    def two(node, box, layer=None) -> None:
        real(node, box, layer)
        node.append(_SX.list("fp_circle", _SX.list("center", write_layer.number(0), write_layer.number(0)),
                             _SX.list("end", write_layer.number(0.5), write_layer.number(0)), _SX.list("layer", write_layer.string("F.CrtYd"))))

    monkeypatch.setattr(fc, "apply_box", two)
    assert "C1 courtyard shape" in _refused(make_project(tmp_path), tmp_path)


def _kicad_reads_otherwise(monkeypatch, from_call: int, *, lost: bool = False) -> None:
    """From the ``from_call``-th re-save on, KiCad's reading has a smaller courtyard (or no footprint at all)."""
    real, calls = cr._board_as_kicad_reads, []

    def read(board, indexes):
        out = real(board, indexes)
        calls.append(1)
        if len(calls) < from_call:
            return out
        for node in out.values():
            fc.apply_box(node, [-1.0, -1.0, 1.0, 1.0])
        return {} if lost else out

    monkeypatch.setattr(cr, "_board_as_kicad_reads", read)


def test_a_footprint_kicad_reads_differently_from_its_text_is_refused(tmp_path: Path, monkeypatch) -> None:
    _kicad_reads_otherwise(monkeypatch, 1)
    found = cr.propose_board_courtyard_rewrite(make_project(tmp_path), ["C1"], output_dir=tmp_path / "out")
    assert found["status"] == "nothing_to_do" and "reads it differently" in found["refused"][0]["reason"], found


@pytest.mark.parametrize("lost", [False, True])
def test_a_written_courtyard_kicad_does_not_read_back_is_caught(tmp_path: Path, monkeypatch, lost: bool) -> None:
    board = make_project(tmp_path)
    _kicad_reads_otherwise(monkeypatch, 3, lost=lost)  # propose, the confirm's own plan, then the check of the written board
    assert "C1 as KiCad reads it" in _refused(board, tmp_path)[0]


def test_a_library_file_missing_from_the_revision_is_caught(tmp_path: Path, monkeypatch) -> None:
    board = make_project(tmp_path)
    token = _propose(board, tmp_path, ["C1"])["revision_token"]
    real = write_layer.save

    def drop_library(node, path, *a, **k):
        real(node, path, *a, **k)
        if Path(path).name == board.name:
            (Path(path).parent / "lib/project_parts.pretty/C_1206.kicad_mod").unlink()

    monkeypatch.setattr(write_layer, "save", drop_library)
    result = _confirm(board, token)
    assert result["code"] == "write_not_verified" and result["mismatches"]["items"][0]["item"] == "library file", result


# KiCad flips and turns the footprint itself, then says whether its pads lie inside its own courtyard on each side.
_ORACLE = """
import json, sys, pcbnew
mode, path = sys.argv[1], sys.argv[2]
board = pcbnew.LoadBoard(path)
fp = list(board.GetFootprints())[0]
if mode == "flip":
    fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
    fp.SetOrientationDegrees(30)
    pcbnew.SaveBoard(path, board)
fp.BuildCourtyardCaches()
out = {}
for name, court, copper in (("front", pcbnew.F_CrtYd, pcbnew.F_Cu), ("back", pcbnew.B_CrtYd, pcbnew.B_Cu)):
    poly = fp.GetCourtyard(court)
    outside = 0
    for pad in fp.Pads():
        shape = pcbnew.SHAPE_POLY_SET()
        pad.TransformShapeToPolygon(shape, pcbnew.B_Cu, 0, 1000, pcbnew.ERROR_INSIDE)
        line = shape.Outline(0)
        outside += sum(not poly.Collide(line.CPoint(i)) for i in range(line.PointCount()))
    out[name] = [poly.OutlineCount(), outside]
print(json.dumps(out))
"""


def _oracle(python: Path, tmp_path: Path, mode: str, board: Path) -> dict:
    script = tmp_path / "oracle.py"
    script.write_text(_ORACLE, encoding="utf-8")
    run = subprocess.run([str(python), "-I", str(script), mode, str(board)], capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout.strip().splitlines()[-1])


def test_a_footprint_kicad_flipped_and_turned_gets_a_courtyard_that_kicad_finds_round_its_pads(tmp_path: Path) -> None:
    """Pads off centre in x and y: a mirrored or wrongly turned box would leave a pad outside."""
    python = _kicad_python()

    def lopsided(root, node) -> None:
        first, second = node.find_all("pad")
        first.find("at").children[:2] = [write_layer.number(-1.0), write_layer.number(-0.5)]
        second.find("at").children[:2] = [write_layer.number(4.0), write_layer.number(2.0)]

    board = make_project(tmp_path)
    root = write_layer.load(board)
    root.children = [n for n in root.children if n.is_atom or n.name != "footprint" or cr._reference(n) == "C1"]
    write_layer.save(root, board)
    _edit(board, "C1", lopsided)
    assert _oracle(python, tmp_path, "flip", board)["back"][1] > 0  # pads stick out before
    assert _copies(board)["C1"].find("layer").get_string(0) == "B.Cu"

    result = _confirm(board, _propose(board, tmp_path, ["C1"])["revision_token"])
    assert result["status"] == "rewritten", result
    after = _oracle(python, tmp_path, "read", Path(result["output_pcb"]))
    assert after["back"] == [1, 0] and after["front"][0] == 0  # one courtyard, on the back, every pad inside it
