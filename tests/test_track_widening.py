"""Issue 295: propose/confirm widening of the track segments of chosen nets as far as the neighbours allow.

Boards are pic_programmer copies with their tracks and vias replaced through the write layer (the helpers of
tests/test_track_merge.py), new segments far from the footprints (x below 20 mm); the DRC is stubbed except in
one test with the real kicad-cli. Expected figures come from the raw tokens the test reads itself (hard rule 2).
"""

from __future__ import annotations

import hashlib
import math
from pathlib import Path

import pytest

from boardproof import changed_copper, track_widening as tw, write_layer
from tests.test_track_merge import CLEAN, NET, U, _board, _seg

OTHER = "VCC"


def _stub(pcb, **_kw):
    return CLEAN


@pytest.fixture
def demo(kicad_demo) -> Path:
    """pic_programmer without its copper text and graphics, which the copper check cannot measure (incomplete)."""
    pcb = kicad_demo("pic_programmer") / "pic_programmer.kicad_pcb"
    root = write_layer.load(pcb)

    def copper_graphic(c) -> bool:
        layer = None if c.is_atom else c.find("layer")
        return c.name in changed_copper._COPPER_GRAPHICS and layer is not None and str(layer.values[0]).endswith(".Cu")

    for owner in [root, *[c for c in root.children if not c.is_atom and c.name == "footprint"]]:
        owner.children[:] = [c for c in owner.children if c.is_atom or not copper_graphic(c)]
    write_layer.save(root, pcb)
    return pcb


def _raw(pcb: Path, n: int) -> dict:
    node = next(c for c in write_layer.load(pcb).children if not c.is_atom and c.name == "segment"
                and str(c.find("uuid").values[0]) == U.format(n))
    return {k: [float(v) for v in node.find(k).values] for k in ("start", "end", "width")}


def _digest(path: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(path.rglob("*")):
        if p.is_file():
            h.update(str(p.relative_to(path)).encode() + p.read_bytes())
    return h.hexdigest()


def _propose(pcb: Path, tmp_path: Path, target=0.5, nets=(NET,), real_drc=False, **kw) -> dict:
    if not real_drc:
        kw.setdefault("drc", _stub)
    return tw.propose_track_widening(pcb, list(nets), target, output_dir=tmp_path / "out", **kw)


def test_a_custom_width_rule_on_the_net_leaves_the_segment_not_checked(demo: Path, tmp_path: Path) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (5, 1)))
    # the one tolerated hand-written KiCad file: a test-local .kicad_dru under tmp_path (CLAUDE.md P2)
    pcb.with_suffix(".kicad_dru").write_text(
        '(version 1)\n(rule "gnd max"\n  (condition "A.NetName == \'GND\'")\n  (constraint track_width (max 0.3mm)))\n',
        encoding="utf-8")
    found = _propose(pcb, tmp_path)
    assert found["status"] == "nothing_to_do", found
    assert found["kept"][0]["reason"] == "not_checked" and found["kept"][0]["rules"] == ["gnd max"]


def test_self_check_fires_on_a_stray_change(demo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (5, 1)), _seg(2, (1, 9), (5, 9), net=OTHER))
    found = _propose(pcb, tmp_path)
    real = tw._set_widths

    def stray(path, widths):
        real(path, {**widths, U.format(2): 300_000})  # a segment that was not planned

    monkeypatch.setattr(tw, "_set_widths", stray)
    before = _digest(pcb.parent)
    done = tw.confirm_track_widening(pcb, found["revision_token"], drc=_stub)
    assert done["ok"] is False and done["code"] == "write_not_verified", done
    assert _digest(pcb.parent) == before and not (tmp_path / "out").exists()


def test_self_check_fires_on_a_width_the_copper_check_rejects(demo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (5, 1)), _seg(2, (1, 2), (5, 2), net=OTHER))
    found = _propose(pcb, tmp_path, target=2.0)
    plan = tw._PENDING._entries[found["revision_token"]].payload["widen"]
    monkeypatch.setitem(plan, U.format(1), 1.9)  # a plan the copper check must refuse
    done = tw.confirm_track_widening(pcb, found["revision_token"], drc=_stub)
    assert done["code"] == "write_not_verified", done


def _item(uid: str) -> dict:
    return {"uuid": uid, "description": "x", "pos": {"x": 1, "y": 1}}


def test_self_check_fires_on_a_new_drc_error(demo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (5, 1)))
    found = _propose(pcb, tmp_path)
    bad = {"violations": [{"type": "clearance", "severity": "error", "description": "c", "items": [{"uuid": U.format(1), "description": "x", "pos": {"x": 1, "y": 1}}]}], "unconnected_items": []}

    def drc(path, **_kw):
        return bad if "out" in str(path.parent.name) else CLEAN

    monkeypatch.setattr(tw.kicad_cli, "run_drc", drc)  # the default DRC path, with a new error on the copy
    done = tw.confirm_track_widening(pcb, found["revision_token"])
    assert done["code"] == "write_not_verified" and "error-level DRC violations the source has not" in done["reason"], done


def test_real_kicad_drc_accepts_the_widened_revision(demo: Path, tmp_path: Path) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (5, 1)), _seg(2, (1, 2), (5, 2), net=OTHER))
    found = _propose(pcb, tmp_path, target=2.0, real_drc=True)
    done = tw.confirm_track_widening(pcb, found["revision_token"])
    assert done["status"] == "widened", done
    assert math.isclose(_raw(Path(done["output_pcb"]), 1)["width"][0], found["widened"][0]["to_width_mm"])


def test_the_confirm_refuses_a_segment_named_in_a_source_drc_error(demo: Path, tmp_path: Path) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (5, 1)))
    found = _propose(pcb, tmp_path)
    old = {"violations": [{"type": "copper_edge_clearance", "severity": "error", "description": "c", "items": [_item(U.format(1)), _item("edge")]}]}
    done = tw.confirm_track_widening(pcb, found["revision_token"], drc=lambda p: old)  # the same error before and after
    assert done["code"] == "write_not_verified" and "named in an error of the source DRC" in done["reason"], done
