"""Issue 246: propose/confirm removal of dangling vias and track stubs (what KiCad's DRC calls
``track_dangling`` and ``via_dangling``) after a router import.

Fixtures are built through the write layer on tmp copies of the imported rung-1 board: copper is added far
away from every pad (x 1 to 5 mm; the footprints sit near x 190), so a segment there is dangling by
construction. The detection is KiCad's own (kicad-cli DRC); the connectivity proof is the per-net
unconnected count of a second DRC run on the written copy.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import SExp

from boardproof import checkpoint, dangling_copper as dc
from boardproof import write_layer
from tests.test_orphan_footprints import _cli, _digest, make_board

pytestmark = pytest.mark.skipif(not _cli(), reason="kicad-cli not installed")

NET = "+3V3"
U = "aaaaaaaa-0000-4000-8000-0000000000{:02d}"


def _seg(n: int, a, b, layer="F.Cu", locked=False, net=NET) -> SExp:
    kids = [
        SExp.list("start", write_layer.number(a[0]), write_layer.number(a[1])),
        SExp.list("end", write_layer.number(b[0]), write_layer.number(b[1])),
        SExp.list("width", write_layer.number(0.2)),
        SExp.list("layer", write_layer.string(layer)),
    ]
    if locked:
        kids.append(SExp.list("locked", write_layer.symbol("yes")))
    kids += [SExp.list("net", write_layer.string(net)), SExp.list("uuid", write_layer.string(U.format(n)))]
    return SExp.list("segment", *kids)


def _via(n: int, at, net=NET) -> SExp:
    return SExp.list(
        "via",
        SExp.list("at", write_layer.number(at[0]), write_layer.number(at[1])),
        SExp.list("size", write_layer.number(0.6)),
        SExp.list("drill", write_layer.number(0.3)),
        SExp.list("layers", write_layer.string("F.Cu"), write_layer.string("B.Cu")),
        SExp.list("net", write_layer.string(net)),
        SExp.list("uuid", write_layer.string(U.format(n))),
    )


def _add(pcb: Path, *nodes: SExp) -> None:
    root = write_layer.load(pcb)
    for node in nodes:
        root.append(node)
    write_layer.save(root, pcb)


def _uuids(pcb: Path) -> set[str]:
    return {str(n.find("uuid").values[0]) for n in write_layer.load(pcb).children if n.name in ("segment", "via", "arc")}


@pytest.fixture()
def board(tmp_path: Path) -> Path:
    pcb = make_board(tmp_path)
    # 1: a plain stub, 2: a dangling via, 3: a locked stub, 4 to 6: F.Cu track, via, B.Cu track in a row
    _add(
        pcb,
        # one floating item per net: KiCad names the endpoints of the remaining pairs itself, so a net with several
        # floating clusters would see a pair renamed (and refused) when only some of them go
        _seg(1, (1, 1), (2, 1)),
        _via(2, (1, 3), "GND"),
        _seg(3, (1, 5), (2, 5), locked=True, net="VBUS"),
        _seg(4, (10, 1), (11, 1), net="/CC1"),
        _via(5, (11, 1), "/CC1"),
        _seg(6, (11, 1), (12, 1), layer="B.Cu", net="/CC1"),
    )
    return pcb


def _propose(pcb: Path, tmp_path: Path, **kw) -> dict:
    return dc.propose_dangling_copper_removal(pcb, output_dir=tmp_path / "out", **kw)


def _listed(result: dict) -> dict[str, dict]:
    return {c["uuid"]: c for c in result["dangling_removed"]}


def test_confirm_removes_exactly_the_listed_items_and_leaves_the_source(board: Path, tmp_path: Path) -> None:
    proposal = _propose(board, tmp_path)
    before = _digest(tmp_path / "first")
    done = dc.confirm_dangling_copper_removal(board, proposal["revision_token"])
    assert done["status"] == "removed" and done["output_pcb"] == str(tmp_path / "out" / board.name)
    assert _digest(tmp_path / "first") == before
    gone = {c["uuid"] for c in proposal["dangling_removed"]}
    assert _uuids(board) - _uuids(tmp_path / "out" / board.name) == gone
    assert "routed" not in done["note"].lower() or "not a routing" in done["note"].lower()
    assert done["dangling_after"] == 1  # the locked stub is still dangling; the chain is gone
    assert U.format(3) in _uuids(tmp_path / "out" / board.name) and U.format(5) not in _uuids(tmp_path / "out" / board.name)


def test_corrupted_write_that_drops_an_unlisted_item_is_caught(board: Path, tmp_path: Path, monkeypatch) -> None:
    """Checklist item 14: the write also drops a locked stub the plan kept; the reload check fires."""
    proposal = _propose(board, tmp_path)
    before = _digest(tmp_path / "first")
    real_save = write_layer.save

    def corrupt(root, path, **kw):
        root.children[:] = [c for c in root.children if not (c.name == "segment" and str(c.find("uuid").values[0]) == U.format(3))]
        return real_save(root, path, **kw)

    monkeypatch.setattr(write_layer, "save", corrupt)
    result = dc.confirm_dangling_copper_removal(board, proposal["revision_token"])
    assert result.get("ok") is False and result["code"] == checkpoint.WRITE_NOT_VERIFIED, result
    assert not (tmp_path / "out").exists() and _digest(tmp_path / "first") == before


def test_corrupted_write_that_removes_nothing_is_caught(board: Path, tmp_path: Path, monkeypatch) -> None:
    proposal = _propose(board, tmp_path)
    real = write_layer.save

    def save(root, path, **kw):  # the planning rounds still write their scratch copies; the real write does not
        return real(root, path, **kw) if ".dangling-round-" in str(path) else Path(path)

    monkeypatch.setattr(write_layer, "save", save)
    result = dc.confirm_dangling_copper_removal(board, proposal["revision_token"])
    assert result.get("ok") is False and result["code"] == checkpoint.WRITE_NOT_VERIFIED, result


def test_a_lost_connection_in_the_second_drc_run_is_caught(board: Path, tmp_path: Path, monkeypatch) -> None:
    """The connectivity line: the DRC run on the written copy shows one more unconnected pair on a net."""
    proposal = _propose(board, tmp_path)
    real = dc.kicad_cli.run_drc

    def drc(path, *, refill_zones=False):
        report = real(path, refill_zones=refill_zones)
        if ".dangling-round-" not in str(path) and U.format(1) not in _uuids(Path(path)):  # the verify run only
            first = report["unconnected_items"][0]
            fake = {**first, "items": [{**i, "uuid": f"ffffffff-0000-4000-8000-{k:012d}"} for k, i in enumerate(first["items"])]}
            report["unconnected_items"] = [*report["unconnected_items"], fake]
        return report

    monkeypatch.setattr(dc.kicad_cli, "run_drc", drc)
    result = dc.confirm_dangling_copper_removal(board, proposal["revision_token"])
    assert result.get("ok") is False and result["code"] == checkpoint.WRITE_NOT_VERIFIED, result
    assert "unconnected" in result["reason"] and not (tmp_path / "out").exists()


def _arc(n: int, start, mid, end, net=NET) -> SExp:
    return SExp.list(
        "arc",
        SExp.list("start", write_layer.number(start[0]), write_layer.number(start[1])),
        SExp.list("mid", write_layer.number(mid[0]), write_layer.number(mid[1])),
        SExp.list("end", write_layer.number(end[0]), write_layer.number(end[1])),
        SExp.list("width", write_layer.number(0.2)),
        SExp.list("layer", write_layer.string("F.Cu")),
        SExp.list("net", write_layer.string(net)),
        SExp.list("uuid", write_layer.string(U.format(n))),
    )
