"""move_group with zone members (issue 380): a part, its net-tie footprints and the small zones over its pads move as one.

The zone outline (polygon (pts (xy ..))) moves by the offset; the stored fill (filled_polygon) is dropped and a refill is
named, never shifted. Tracks are not followed: those ending on a moved pad are left where they are and listed.
"""

from __future__ import annotations

from pathlib import Path

from boardproof import group_edit, raw_geometry, write_layer
from boardproof.write_layer import SExp
from tests.test_board_groups import _fp_uuids, _group
from tests import test_group_edit
from tests.test_group_edit import _confirm_refused

ZONE = "eeeeeeee-0000-4000-8000-000000000001"
SHUNT = "eeeeeeee-0000-4000-8000-000000000002"
board = test_group_edit.board  # the same fixture: simple_led with the test groups
OUTLINE = [(10.0, 10.0), (12.0, 10.0), (12.0, 12.5)]


def _pts(points) -> SExp:
    return SExp.list("pts", *[SExp.list("xy", write_layer.number(x), write_layer.number(y)) for x, y in points])


def _zone(uid: str = ZONE, filled: bool = True) -> SExp:
    kids = [SExp.list("net", write_layer.number(0)), SExp.list("net_name", write_layer.string("")),
            SExp.list("layer", write_layer.string("F.Cu")), SExp.list("uuid", write_layer.string(uid)), SExp.list("polygon", _pts(OUTLINE))]
    if filled:
        kids.append(SExp.list("filled_polygon", SExp.list("layer", write_layer.string("F.Cu")), _pts(OUTLINE)))
    return SExp.list("zone", *kids)


def _add(pcb: Path, *nodes: SExp) -> None:
    root = write_layer.load(pcb)
    for n in nodes:
        root.append(n)
    write_layer.save(root, pcb)


def _shunt(pcb: Path) -> None:
    _add(pcb, _zone(), _group("shunt", SHUNT, [_fp_uuids(pcb)["R1"], ZONE]))


def _move(pcb: Path, tmp_path: Path) -> dict:
    return group_edit.propose_move_group(pcb, ["shunt"], 1.5, -2.0, tmp_path / "out")


def test_the_zone_self_check_fires(board: Path, tmp_path: Path, monkeypatch) -> None:
    _shunt(board)
    found = _move(board, tmp_path)

    def shove(root):
        z = next(n for n in root.children if not n.is_atom and n.name == "zone")
        xy = next(c for c in z.find("polygon").find("pts").children if not c.is_atom)
        write_layer.set_number(xy, 0, 99.0)

    monkeypatch.setattr(group_edit, "_write_zones", _wrap(group_edit._write_zones, shove))
    result = _confirm_refused(group_edit.confirm_move_group, board, found, tmp_path)
    assert "zone" in str(result)


def _wrap(real, change):
    def wrapper(pcb, *a):
        out = real(pcb, *a)
        root = write_layer.load(pcb)
        change(root)
        write_layer.save(root, pcb)
        return out

    return wrapper


def test_an_old_fill_segments_fill_is_dropped_too(board: Path, tmp_path: Path) -> None:
    z = _zone(filled=False)
    z.append(SExp.list("fill_segments", _pts(OUTLINE[:2]), _pts(OUTLINE[1:])))  # KiCad 5 form: (pts A B) per segment
    _add(board, z, _group("shunt", SHUNT, [_fp_uuids(board)["R1"], ZONE]))
    found = _move(board, tmp_path)
    assert found["groups"][0]["zones"][0]["fill_dropped"] is True, found
    result = group_edit.confirm_move_group(board, found["revision_token"])
    assert result["status"] == "moved", result
    z = next(n for n in write_layer.load(Path(result["output_pcb"])).children if not n.is_atom and raw_geometry.direct_uuid(n) == ZONE)
    assert not any(not c.is_atom and c.name == "fill_segments" for c in z.children)
