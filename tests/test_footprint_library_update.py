"""Issue 292: apply the differences of placed footprints from their library files (propose/confirm).

Boards and libraries are built as S-expression trees through the write layer (tests/test_footprint_library_diff.py's
helpers). The ``drc`` seam is stubbed here; the real kicad-cli run is in test_footprint_library_update_kicad.py.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import footprint_library_diff as fld
from boardproof import footprint_library_update as flu
from boardproof import write_layer
from tests.test_footprint_library_diff import attr, board_fp, line, net, pad, point, setup, user_text, via_pad
from kicad_tools.sexp import SExp
from tests.test_footprint_library_diff import _s

def NO_DRC(pcb, **kw) -> dict:  # noqa: N802 - a constant-like stub
    return {"violations": [], "unconnected_items": []}


def project(tmp_path: Path, angle: float = 0.0) -> tuple[Path, Path]:
    """Library: pad 1 plus two thermal-via pads numbered 1. Board R1: pad 1 on net GND only."""
    library = [pad("1", at=(0, 0), size=(4, 4)), via_pad("1", (-1.0, 0.0)), via_pad("1", (1.0, 0.0), 90.0)]
    placed = board_fp(net(pad("1", at=(0, 0), size=(4, 4), angle=angle or None)), angle=angle)
    return setup(tmp_path / "p", library, [placed])


def propose(board: Path, libdir: Path, tmp_path: Path, references="R1", apply=None) -> dict:
    return flu.propose_library_footprint_update(board, references, apply, tmp_path / "out", footprint_dirs=[libdir])


def confirm(board: Path, found: dict, drc=NO_DRC) -> dict:
    return flu.confirm_library_footprint_update(board, found["revision_token"], drc=drc)


def tree(path: Path) -> dict:
    return {str(p.relative_to(path)): p.read_bytes() for p in path.rglob("*") if p.is_file()}


def footprint(pcb: Path, ref="R1"):
    return next(n for n in write_layer.load(pcb).children if not n.is_atom and n.name == "footprint" and fld._reference(n) == ref)


def at_of(node) -> list:
    return list(node.find("at").values)


def test_extra_pads_are_removed_unless_they_carry_a_net(tmp_path: Path) -> None:
    board, libdir = setup(tmp_path / "a" / "p", [pad("1")], [board_fp(net(pad("1")), pad("9", at=(3, 0)))])
    result = confirm(board, propose(board, libdir, tmp_path / "a"))
    assert result["status"] == "updated" and [p.get_string(0) for p in footprint(Path(result["output_pcb"])).find_all("pad")] == ["1"]
    board, libdir = setup(tmp_path / "b" / "p", [pad("1")], [board_fp(net(pad("1")), net(pad("9", at=(3, 0)), 2, "VCC"))])
    found = propose(board, libdir, tmp_path / "b")
    assert found["status"] == "nothing_to_do" and "drop that connection" in found["refused"][0]["reason"]


def test_graphics_are_added_and_removed_and_a_point_follows_the_rotation(tmp_path: Path) -> None:
    library = [pad("1"), line((0, 0), (1, 0)), user_text("K", (0, 1), 0), point((0.5, 1.5))]
    placed = board_fp(net(pad("1", angle=90.0)), line((0, 5), (1, 5)), angle=90.0)
    board, libdir = setup(tmp_path / "p", library, [placed])
    result = confirm(board, propose(board, libdir, tmp_path, apply=["graphics"]))
    assert result["status"] == "updated", result
    new = footprint(Path(result["output_pcb"]))
    assert fld.compare_footprint(write_layer.load(libdir / "Test.pretty" / "FP.kicad_mod"), new) == {}
    assert [tuple(n.find("end").values) for n in new.find_all("fp_line")] == [(1, 0)]
    text = next(n for n in new.find_all("fp_text") if str(n.values[0]) == "user")
    assert at_of(text) == [0, 1, 90.0]  # board-absolute angle
    # raw (at): library (0.5 1.5) turned by 90 deg about the footprint at (20, 15) lands at (21.5, 14.5)
    px, py = (float(v) for v in new.find("point").find("at").values)
    assert (round(px, 6), round(py, 6)) == (21.5, 14.5)


def test_attributes_follow_the_library_and_keep_the_boards_instance_flags(tmp_path: Path) -> None:
    board, libdir = setup(tmp_path / "p", [pad("1"), attr("smd")], [board_fp(net(pad("1")), attr("through_hole", "dnp"))])
    result = confirm(board, propose(board, libdir, tmp_path, apply=["attributes"]))
    assert result["status"] == "updated", result
    assert [str(v) for v in footprint(Path(result["output_pcb"])).find("attr").values] == ["smd", "dnp"]


def test_unresolved_and_back_side_footprints_are_refused_never_applied(tmp_path: Path) -> None:
    board, libdir = setup(tmp_path / "p", [pad("1", size=(2, 2))], [board_fp(net(pad("1")), layer="B.Cu")])
    found = propose(board, libdir, tmp_path)
    assert found["status"] == "nothing_to_do" and found["refused"][0]["class"] == "all" and "incomplete" in found["refused"][0]["reason"]
    assert flu.propose_library_footprint_update(board, "R1", footprint_dirs=[tmp_path / "nowhere"])["refused"][0]["reason"].startswith("unresolved")


def test_bad_arguments_and_nothing_to_do(tmp_path: Path) -> None:
    board, libdir = setup(tmp_path / "p", [pad("1")], [board_fp(net(pad("1")))])
    assert propose(board, libdir, tmp_path)["status"] == "nothing_to_do"
    assert flu.propose_library_footprint_update(board, apply=["settings"])["status"] == "error"
    assert flu.propose_library_footprint_update(tmp_path / "missing.kicad_pcb")["status"] == "incomplete"


def test_a_new_pad_whose_number_sits_on_different_board_nets_is_refused(tmp_path: Path) -> None:
    library = [pad("1"), pad("1", at=(1, 0)), pad("1", at=(2, 0))]
    placed = board_fp(net(pad("1")), net(pad("1", at=(1, 0)), 2, "VCC"))
    board, libdir = setup(tmp_path / "p", library, [placed])
    found = propose(board, libdir, tmp_path)
    assert found["status"] == "nothing_to_do" and "different nets" in found["refused"][0]["reason"] and found["refused"][0]["class"] == "pads"


# ---- each self-check alone: a corrupted write is caught (mutation-tested one by one)


def _refused(board: Path, libdir: Path, tmp_path: Path, drc=NO_DRC) -> dict:
    before = tree(board.parent)
    found = propose(board, libdir, tmp_path)
    assert found["status"] == "proposed", found
    result = confirm(board, found, drc)
    assert result["status"] == "error" and result.get("ok") is False and result["code"] == "write_not_verified", result
    assert tree(board.parent) == before and not (tmp_path / "out").exists()
    return result


def _corrupt_on_save(monkeypatch, change) -> None:
    real = write_layer.save

    def saving(root, path, *a, **k):
        if str(path).endswith(".kicad_pcb"):
            change(root)
        return real(root, path, *a, **k)

    monkeypatch.setattr(write_layer, "save", saving)


def _board_footprint(root):
    return next(n for n in root.children if not n.is_atom and n.name == "footprint")


def test_a_lost_net_is_caught(tmp_path: Path, monkeypatch) -> None:
    board, libdir = project(tmp_path)
    _corrupt_on_save(monkeypatch, lambda r: [p.children.remove(p.find("net")) for p in _board_footprint(r).find_all("pad")[1:]])
    assert "net" in _refused(board, libdir, tmp_path)["mismatches"]["items"][0]["item"]


def test_a_moved_footprint_is_caught_as_a_changed_node_outside_the_classes(tmp_path: Path, monkeypatch) -> None:
    board, libdir = project(tmp_path)
    _corrupt_on_save(monkeypatch, lambda r: write_layer.set_number(_board_footprint(r).find("at"), 0, 99.0))
    assert "nodes outside" in _refused(board, libdir, tmp_path)["mismatches"]["items"][0]["item"]


def test_a_pad_missing_after_the_write_is_caught_by_the_library_comparison(tmp_path: Path, monkeypatch) -> None:
    board, libdir = project(tmp_path)
    _corrupt_on_save(monkeypatch, lambda r: _board_footprint(r).children.remove(_board_footprint(r).find_all("pad")[-1]))
    assert any("pads against the library" in m["item"] for m in _refused(board, libdir, tmp_path)["mismatches"]["items"])


def test_a_changed_other_top_level_node_is_caught(tmp_path: Path, monkeypatch) -> None:
    board, libdir = project(tmp_path)
    _corrupt_on_save(monkeypatch, lambda r: write_layer.set_number(r.find("version"), 0, 1))
    assert "top-level node" in _refused(board, libdir, tmp_path)["mismatches"]["items"][0]["item"]


def test_a_repeated_uuid_is_caught(tmp_path: Path, monkeypatch) -> None:
    board, libdir = project(tmp_path)

    def same(root) -> None:
        pads = _board_footprint(root).find_all("pad")
        write_layer.set_string(pads[2].find("uuid"), 0, str(pads[1].find("uuid").values[0]))

    _corrupt_on_save(monkeypatch, same)
    assert any("uuids" in m["item"] for m in _refused(board, libdir, tmp_path)["mismatches"]["items"])


def test_an_added_unconnected_item_in_drc_is_caught_and_a_failing_drc_is_not_a_pass(tmp_path: Path) -> None:
    board, libdir = project(tmp_path)
    calls = []

    def worse(pcb, **kw):
        calls.append(pcb)
        item = {"description": "Pad 1 [GND] of R1"}
        return {"unconnected_items": [{"items": [item, item]}] * (len(calls) - 1)}

    assert "GND" in _refused(board, libdir, tmp_path, worse)["mismatches"]["items"][0]["item"]

    def broken(pcb, **kw):
        raise RuntimeError("kicad-cli failed")

    board, libdir = project(tmp_path / "b")
    result = confirm(board, propose(board, libdir, tmp_path / "b"), broken)
    assert result["status"] in ("error", "incomplete") and result.get("status") != "updated"


def _with_uuid(pad_node, value: str):
    pad_node.append(SExp.list("uuid", _s(value)))
    return pad_node


def _mixed_nets_project(tmp_path: Path) -> tuple[Path, Path]:
    """Two pads numbered 1 on different nets, a graphics difference to apply."""
    library = [pad("1"), pad("1", at=(1, 0)), line((0, 2), (1, 2))]
    placed = board_fp(
        _with_uuid(net(pad("1")), "aaaaaaaa-0000-0000-0000-000000000001"),
        _with_uuid(net(pad("1", at=(1, 0)), 2, "VCC"), "aaaaaaaa-0000-0000-0000-000000000002"),
    )
    return setup(tmp_path / "p", library, [placed])


def test_a_kept_pad_on_a_multi_net_number_that_loses_its_net_is_caught(tmp_path: Path, monkeypatch) -> None:
    board, libdir = _mixed_nets_project(tmp_path)
    _corrupt_on_save(monkeypatch, lambda r: _board_footprint(r).find_all("pad")[0].children.remove(_board_footprint(r).find_all("pad")[0].find("net")))
    assert any("net" in m["item"] for m in _refused(board, libdir, tmp_path)["mismatches"]["items"])


def test_two_pads_that_swap_nets_are_caught(tmp_path: Path, monkeypatch) -> None:
    board, libdir = _mixed_nets_project(tmp_path)

    def swap(root) -> None:
        a, b = _board_footprint(root).find_all("pad")[:2]
        na, nb = a.find("net"), b.find("net")
        a.children[a.children.index(na)], b.children[b.children.index(nb)] = nb, na

    _corrupt_on_save(monkeypatch, swap)
    assert any("net" in m["item"] for m in _refused(board, libdir, tmp_path)["mismatches"]["items"])


def test_a_failure_in_the_write_leaves_the_source_alone(tmp_path: Path, monkeypatch) -> None:
    board, libdir = project(tmp_path)
    before = tree(board.parent)
    found = propose(board, libdir, tmp_path)
    monkeypatch.setattr(flu, "_edit_pads", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setitem(flu._EDITS, "pads", flu._edit_pads)
    result = confirm(board, found)
    assert result["status"] == "incomplete" and tree(board.parent) == before and not (tmp_path / "out").exists()


@pytest.mark.parametrize("name", ["propose_library_footprint_update", "confirm_library_footprint_update"])
def test_the_tools_say_what_stays_and_have_no_seam(name: str) -> None:
    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets import library as library_toolset

    mcp = MCPServer("test")
    library_toolset.build(mcp)
    found = {t.name: t for t in mcp._tool_manager.list_tools()}[name]  # type: ignore[attr-defined]
    assert not {"drc", "footprint_dirs", "_clock"} & set(found.parameters["properties"])
    assert "nets" in found.description and "refused" in found.description and "NUMBER" in found.description


def test_an_open_link_list_that_is_missing_or_cut_proves_nothing(tmp_path: Path) -> None:
    board, libdir = project(tmp_path)
    assert "unreadable" in _refused(board, libdir, tmp_path, lambda pcb, **kw: {"violations": []})["reason"]
    found = propose(board, libdir, tmp_path)
    links = [{"items": [{"description": "Pad 1 [GND] of R1"}]}] * 499
    done = confirm(board, found, lambda pcb, **kw: {"violations": [], "unconnected_items": links})
    assert done["status"] == "incomplete" and "unconnected_items at 499" in done["reason"] and not (tmp_path / "out").exists(), done
    shown = confirm(board, found, lambda pcb, **kw: {"violations": [{"type": "silk_overlap"}] * 199, "unconnected_items": []})
    assert shown["status"] == "updated" and shown["drc_lists_cut_by_kicad"] == ["silk_overlap"], shown
