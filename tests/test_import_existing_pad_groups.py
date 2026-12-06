"""GitHub issue 359: kicad-cli lists a net's unconnected items as edges of a spanning tree, so when an
unrouted added pad joins a net, a new break between two existing pads of that net can be reported as an
edge to the added pad, which the confirm leaves out of its comparison (drc_excluded). The confirm
therefore counts the unconnected items on copies of both boards whose added and renetted pads have no
net: a net whose existing pads form more groups after the import refuses it.

Fixtures are built through the write layer on tmp copies, never by text edits.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import kicad_cli, raw_geometry, write_layer
from boardproof import schematic_import as si
from tests import test_import_pin_data as pin_data
from tests.test_import_pin_data import NAME, _cli, _drop_part_on, _import, _uuid_net

pytestmark = pytest.mark.skipif(not _cli(), reason="kicad-cli not installed")



@pytest.fixture()
def imported(tmp_path: Path) -> Path:
    return pin_data.imported.__wrapped__(pin_data.proj.__wrapped__(tmp_path), tmp_path)


SEG_UUID = "00000000-0000-4000-8000-000000000359"


def _link_two_gnd_pads(pcb: Path, skip: str) -> None:
    """Add (through the write layer) one F.Cu track between two existing GND pads not of ``skip``."""
    root = write_layer.load(pcb)
    nets = _uuid_net(pcb)
    ends = []
    for fp in raw_geometry.read_footprints(root):
        for pad in fp.pads:
            if fp.reference != skip and nets.get(pad.uuid, ("", ""))[1] == "GND" and (
                "F.Cu" in pad.layers or "*.Cu" in pad.layers
            ):
                ends.append(raw_geometry.place(pad.at_mm, pad.angle_deg, pad.offset_mm))
    assert len(ends) >= 2, ends
    number = {name: num for num, name in raw_geometry.net_table(root).items()}["GND"]
    (a, b) = ends[:2]
    root.children.append(parse_string(
        f'(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width 0.25) (layer "F.Cu") (net {number}) (uuid "{SEG_UUID}"))'
    ))
    write_layer.save(root, pcb)


def _break_the_track_on_write(monkeypatch) -> None:
    real = write_layer.save_pcb

    def save_pcb(board, path, *a, **k):
        # the track keeps its count and start but its end goes back to its start: the link breaks
        seg = next(c for c in board._sexp.children if c.name == "segment" and SEG_UUID in str(c.find("uuid").values))
        start, end = seg.find("start"), seg.find("end")
        x, y = float(str(start.values[0])), float(str(start.values[1]))
        write_layer.set_number(end, 0, x + 0.3)
        write_layer.set_number(end, 1, y)
        return real(board, path, *a, **k)

    monkeypatch.setattr(si.write_layer, "save_pcb", save_pcb)


def _hide_every_edge_behind(monkeypatch, source: Path, ref: str) -> None:
    """The worst case of a spanning tree: on the revision every unconnected item also names a pad of ``ref``."""
    real = kicad_cli.run_drc

    def drc(path, *a, **k):
        report = real(path, *a, **k)
        p = Path(path)
        if p.resolve() != source.resolve() and p.parent.name not in ("before", "after"):
            pad = next(u for u, (r, _n) in _uuid_net(p).items() if r == ref)
            for v in report["unconnected_items"]:
                v["items"].append({"uuid": pad})
        return report

    monkeypatch.setattr(kicad_cli, "run_drc", drc)


def test_a_break_between_existing_pads_behind_an_edge_to_an_added_pad_refuses(
    monkeypatch, imported: Path, tmp_path: Path
) -> None:
    ref = _drop_part_on(imported, "GND")
    _link_two_gnd_pads(imported, ref)
    _break_the_track_on_write(monkeypatch)
    _hide_every_edge_behind(monkeypatch, imported, ref)
    result = _import(imported, tmp_path / "out")
    assert result.get("code") == "write_not_verified", result
    assert "GND" in str(result)
    assert not (tmp_path / "out" / f"{NAME}.kicad_pcb").exists()


def test_the_same_import_without_the_break_passes(monkeypatch, imported: Path, tmp_path: Path) -> None:
    ref = _drop_part_on(imported, "GND")
    _link_two_gnd_pads(imported, ref)
    _hide_every_edge_behind(monkeypatch, imported, ref)
    result = _import(imported, tmp_path / "out")
    assert result["status"] == "imported", result
    assert result["drc_excluded"]["count"] >= 1
