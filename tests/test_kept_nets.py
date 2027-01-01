"""Issue 919: a file that went through a save by KiCad keeps the net of all copper, or it is not written."""

from __future__ import annotations

import ast
import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import checkpoint, kept_nets, kicad_cli, write_layer
from boardproof import pad_stitching_vias as psv
from boardproof.toolsets import routing
from tests.test_pad_stitching_vias import BOTH, board, propose, smd, tp, uid
from tests.test_pcbnew_specctra import _session

# A SIG via under the pad of an LED_ANODE part: KiCad's save gives the via the pad's net.
VIA = f'(via (at 149 93) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 4) (uuid "{uid("919/via")}"))'
PART = tp("R9", "LED_ANODE", (149, 93), lib="Test:OnePad")
CHANGE = {"uuid": uid("919/via"), "kind": "via", "old_net": "SIG", "new_net": "LED_ANODE",
          "pads": [{"pad": "R9 pad 1", "uuid": uid("R9/p")}]}


def _tree(*items: str):
    return parse_string(f"(kicad_pcb {' '.join(items)})")


def _seg(uid_: str, net: str, x: int = 0, name: str = "segment") -> str:
    on = f' (net "{net}")' if net else ""
    return f'({name} (start {x} 0) (end {x + 1} 0) (width 0.2) (layer "F.Cu"){on} (uuid "{uid_}"))'


def test_the_stitching_confirm_refuses_a_net_kicad_would_change_on_another_part(tmp_path: Path) -> None:
    pcb = board(tmp_path, *BOTH, smd("U1"), PART, VIA)
    before = pcb.read_bytes()
    proposal = propose(pcb, tmp_path)
    result = psv.confirm_pad_stitching_vias(pcb, proposal["revision_token"])
    assert (result["status"], result["ok"], result["code"]) == ("error", False, "net_changed_by_save"), result
    assert result["net_changes"] == {"count": 1, "items": [CHANGE]}
    assert all(word in result["reason"] for word in (uid("919/via"), "SIG -> LED_ANODE", "R9 pad 1"))
    assert pcb.read_bytes() == before and not (tmp_path / "out").exists()


def test_the_ses_import_refuses_a_net_kicad_changed_in_the_routed_copy(tmp_path: Path) -> None:
    pcb = board(tmp_path, PART, VIA)
    ses = tmp_path / "a.ses"
    ses.write_text(_session(), encoding="utf-8")
    snapshot = routing.snapshot_board(pcb, tmp_path / "snapshot")
    with pytest.raises(routing.KicadSpecctraError, match="SIG -> LED_ANODE \\(R9 pad 1\\)"):
        routing.import_ses_with_kicad(snapshot, ses, tmp_path / "routed")


@pytest.mark.parametrize("before, after, found", [
    ([_seg("a", "A")], [_seg("a", "B")], [("A", "B")]),
    ([_seg("a", "")], [_seg("a", "B")], [("", "B")]),  # no net to a net is a change
    ([_seg("a", "A", name="gr_line")], [_seg("a", "B", name="gr_line")], [("A", "B")]),
    ([_seg("a", "", name="gr_line")], [_seg("a", "B", name="gr_line")], [("", "B")]),
    (['(footprint "f" ' + _seg("a", "A", name="fp_line") + ")"], ['(footprint "f" ' + _seg("a", "B", name="fp_line") + ")"], [("A", "B")]),
    ([_seg("a", "A")], [], [("A", None)]),
    ([_seg("d", "A"), _seg("d", "B", 5)], [_seg("d", "B"), _seg("d", "A", 5)], [("A", "B"), ("B", "A")]),  # a shared uuid swaps
    ([_seg("d", "A"), _seg("d", "A", 5)], [_seg("d", "A"), _seg("d", "B", 5)], [("A", "B")]),
    ([_seg("a", "A")], [_seg("a", "A", 7), _seg("new", "B")], []),  # moved, and one the writer added
])
def test_what_counts_as_a_changed_net(before: list, after: list, found: list) -> None:
    assert [(c["old_net"], c["new_net"]) for c in kept_nets.changes(_tree(*before), _tree(*after))] == found


def test_copper_without_a_uuid_is_not_compared() -> None:
    with pytest.raises(kept_nets.NotCompared):
        kept_nets.changes(_tree('(segment (net "A"))'), _tree())


def test_a_router_import_leaves_removed_copper_to_its_own_flag() -> None:
    assert kept_nets.changes(_tree(_seg("a", "A")), _tree(), gone_is_change=False) == []


def _build(tmp_path: Path, write=None, verify=None) -> dict:
    """``build_revision`` over a copy of the board with ``VIA``, with a stand-in writer."""
    pcb = board(tmp_path, PART, VIA)

    def copy(folder: Path) -> Path:
        folder.mkdir()
        return Path(shutil.copy(pcb, folder))

    return checkpoint.build_revision(tmp_path / "out", source_pcb=pcb, write=lambda tmp: (write or (lambda p: None))(copy(tmp)) or tmp / pcb.name,
                                     verify=lambda tmp, path: (verify or (lambda p: None))(path) or {}, success="ok", before_verified="x")


def _renet(path: Path) -> None:
    root = write_layer.load(path)
    via = next(n for n in root.children if not n.is_atom and n.name == "via")
    write_layer.set_number(via.find("net"), 0, 2)
    write_layer.save(root, path)


@pytest.mark.parametrize("step, save", [("write", kicad_cli.upgrade_board), ("verify", kicad_cli.upgrade_board), ("write", kicad_cli.resave)])
def test_any_save_by_kicad_inside_a_revision_is_compared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str, save) -> None:
    monkeypatch.setattr(kicad_cli, "_run", lambda args, timeout=None: (_renet(Path(args[-1])), type("P", (), {"returncode": 0}))[1])
    result = _build(tmp_path, **{step: save})
    assert result["code"] == "net_changed_by_save" and not (tmp_path / "out").exists(), result


def test_a_revision_kicad_did_not_save_is_not_compared(tmp_path: Path) -> None:
    assert _build(tmp_path, write=_renet)["status"] == "ok"  # the writer's own change is its own to verify


def test_a_comparison_that_cannot_run_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(kept_nets, "between", lambda a, b: (_ for _ in ()).throw(kept_nets.NotCompared("no")))
    result = _build(tmp_path, write=lambda p: kicad_cli._saving(p))
    assert (result["status"], result["code"]) == ("incomplete", "nets_not_compared") and not (tmp_path / "out").exists(), result


def test_a_source_that_changes_while_the_revision_is_built_refuses(tmp_path: Path) -> None:
    source = tmp_path / "board" / "simple_led.kicad_pcb"

    def write(path: Path) -> None:
        kicad_cli._saving(path)
        _renet(source)

    result = _build(tmp_path, write=write)
    assert result["code"] == "nets_not_compared" and "source board changed" in result["reason"], result


@pytest.mark.parametrize("gone_is_change, found", [(False, []), (True, [("A", None)])])
def test_a_removed_twin_of_a_shared_uuid_is_gone_and_not_a_changed_net(gone_is_change: bool, found: list) -> None:
    changed = kept_nets.changes(_tree(_seg("d", "A"), _seg("d", "A")), _tree(_seg("d", "A")), gone_is_change=gone_is_change)
    assert [(c["old_net"], c["new_net"]) for c in changed] == found


def test_the_removed_one_of_a_shared_uuid_is_not_given_the_other_ones_new_net() -> None:
    changed = kept_nets.changes(_tree(_seg("d", "A"), _seg("d", "B", 5)), _tree(_seg("d", "C", 5)), gone_is_change=False)
    assert [(c["old_net"], c["new_net"]) for c in changed] == [("A", None), ("B", "C")]


def test_shared_uuid_items_of_two_nets_that_moved_are_not_compared() -> None:
    with pytest.raises(kept_nets.NotCompared):
        kept_nets.changes(_tree(_seg("d", "A"), _seg("d", "B", 5)), _tree(_seg("d", "A", 9), _seg("d", "B", 5)))


def test_what_is_said_where_no_pad_is_named() -> None:
    zone = ('(zone (net "B") (layer "F.Cu") (uuid "z") (filled_polygon (layer "F.Cu") '
            '(pts (xy -1 -1) (xy 3 -1) (xy 3 1) (xy -1 1))))')
    board_ = parse_string(f'(kicad_pcb (layers (0 "F.Cu" signal) (2 "B.Cu" signal)) {_seg("a", "B")} {zone})')
    found = [{"uuid": "a", "kind": "segment", "old_net": "A", "new_net": "B"},
             {"uuid": "g", "kind": "gr_line", "old_net": "", "new_net": "B"}]
    kept_nets.add_pads(board_, found)
    assert [c["pad_note"] for c in found] == ["no pad: it lies in the stored fill of net 'B'",
                                              "not determined: the outline of a copper graphic is not read"]
    assert "segment a: A -> B (no pad: it lies" in kept_nets.said(found)
    assert "copper graphic gr_line g: no net -> B" in kept_nets.said(found)


# --- the list of places that let KiCad save a board -------------------------------------------------

_SAVERS = {"refill_and_save", "kicad_refill_in_place", "resave", "upgrade_board", "SaveBoard", "run_kicad_specctra", "import_ses_with_kicad"}
# What becomes of the saved board. "written": it is the revision, and build_revision compares it. "carried": parts of it go
# into another file. "thrown away": read and deleted.
SAVES = {
    ("stitching_vias.py", "_write"): "written: confirm_stitching_vias",
    ("pad_stitching_vias.py", "_refilled"): "written: confirm_pad_stitching_vias (also for via grids); thrown away in its proposal",
    ("pad_stitching_vias.py", "_write"): "written: confirm_pad_stitching_vias",
    ("via_grid.py", "_try_outside_fill"): "thrown away",
    ("via_fill_move.py", "_write"): "written: confirm_via_fill_moves",
    ("testpoint_placement.py", "_write"): "written: confirm_testpoint_placement",
    ("testpoint_placement.py", "confirm_testpoint_placement"): "thrown away: the copy its widths are compared with",
    ("passive_placement.py", "_write"): "written: confirm_passive_placement",
    ("rung_backends.py", "_freerouting_round_trip"): "carried: import_ses_with_kicad",
    ("toolsets/routing.py", "_freerouting_attempt"): "carried: import_ses_with_kicad",
    ("toolsets/routing.py", "import_ses_with_kicad"): "carried: the added copper only; compares with kept_nets.changes",
    ("toolsets/routing.py", "export_dsn_with_kicad"): "saves no board: the DSN export",
    ("toolsets/routing.py", "kicad_specctra_availability"): "saves no board: the probe",
    ("routers/pcbnew_specctra.py", "cmd_import"): "carried: import_ses_with_kicad",
    ("pour_step.py", "_refilled_copy"): "thrown away",
    ("pour_step.py", "store_refilled_fill"): "carried: the zone fill only",
    ("part_move.py", "confirm_part_move"): "carried: the zone fill only",
    ("zone_refill.py", "confirm_zone_refill"): "carried: the zone fill only",
    ("zone_refill.py", "_check_reading"): "thrown away",
    ("zone_outline_edit.py", "confirm_zone_outline_edits"): "carried: the zone fill only",
    ("track_width_edit.py", "propose_track_width_edits"): "thrown away",
    ("verify_board.py", "kicad_refill_in_place"): "the forwarder; its callers are listed",
    ("verify_board.py", "_verify_board"): "thrown away",
    ("verify_board.py", "_graded"): "thrown away",
    ("board_texts.py", "_as_read"): "thrown away",
    ("board_title_block.py", "_as_read"): "thrown away",
    ("courtyard_rewrite.py", "_board_as_kicad_reads"): "thrown away",
    ("net_groups.py", "groups_of"): "thrown away",
    ("net_propagation.py", "check_written"): "thrown away: compared",
    ("net_propagation.py", "source_differences"): "thrown away: compared",
    ("net_propagation.py", "drc_with_comparison"): "thrown away: compared; the DRC report of that run is the answer",
    ("copper_width.py", "_refill_board"): "thrown away",
    ("mask_opening_distance.py", "_refilled"): "thrown away",
    ("schematic_import.py", "_refill_board"): "thrown away",
    ("toolsets/manufacturing.py", "_refill_board"): "thrown away",
    ("manufacturing_profiles/eurocircuits_class.py", "_confirmed_fill"): "thrown away",
}


def _mentions(tree: ast.Module) -> set[tuple[str, str]]:
    """``(saver, outermost function)`` of every use of a saver in ``tree``, an import under another name included."""
    found = set()
    for top in ast.walk(tree):
        if isinstance(top, (ast.Module, ast.ClassDef)):
            for node in top.body:
                if isinstance(node, ast.ClassDef):
                    continue
                name = getattr(node, "name", "<module>")
                for inner in ast.walk(node):
                    used = (inner.attr if isinstance(inner, ast.Attribute) else inner.id if isinstance(inner, ast.Name)
                            else inner.name if isinstance(inner, ast.alias) and inner.asname else None)
                    if used in _SAVERS and used != name:
                        found.add((used, name))
    return found


def _sites() -> set[tuple[str, str]]:
    """``(file, outermost function)`` of every use of a function that saves a board, its own definition left out."""
    root = Path(kept_nets.__file__).parent
    return {(path.relative_to(root).as_posix(), name) for path in root.rglob("*.py")
            for _saver, name in _mentions(ast.parse(path.read_text(encoding="utf-8")))}


def test_a_saver_imported_under_another_name_is_seen() -> None:
    source = "from boardproof.kicad_cli import resave as _r\ndef f(p):\n    from x import SaveBoard as s\n    s(p)"
    assert _mentions(ast.parse(source)) == {("resave", "<module>"), ("SaveBoard", "f")}


def test_every_place_that_lets_kicad_save_a_board_is_listed() -> None:
    """A new one is classed here, for the reviewer. No defence against evasion (``getattr`` on a built string, ``exec``)."""
    assert _sites() == set(SAVES)


def test_no_other_module_runs_a_kicad_cli_upgrade() -> None:
    """``pcb upgrade`` saves a board too. These build that command line: kicad_cli's named functions above, and write_layer's
    load check on a scratch copy; the other two upgrade footprint and symbol libraries."""
    root = Path(kept_nets.__file__).parent
    found = {p.relative_to(root).as_posix() for p in root.rglob("*.py")
             for n in ast.walk(ast.parse(p.read_text(encoding="utf-8"))) if isinstance(n, ast.Constant) and n.value == "upgrade"}
    assert found == {"kicad_cli.py", "write_layer.py", "part_adoption.py", "symbol_derive.py"}
