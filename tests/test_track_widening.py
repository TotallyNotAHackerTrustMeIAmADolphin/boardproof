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
from kicad_tools.sexp import SExp

from boardproof import board_rules, changed_copper, checkpoint, drc_compare, track_widening as tw, write_layer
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


def _clearance(pcb: Path) -> float:
    data = board_rules._read_project(pcb.with_suffix(".kicad_pro"))
    return max(board_rules._net_value(data, n, "clearance")[0] for n in (NET, OTHER))


def _raw(pcb: Path, n: int) -> dict:
    node = next(c for c in write_layer.load(pcb).children if not c.is_atom and c.name == "segment"
                and str(c.find("uuid").values[0]) == U.format(n))
    return {k: [float(v) for v in node.find(k).values] for k in ("start", "end", "width")}


def _via(n: int, at, net=OTHER, size=0.6, drill=0.3) -> SExp:
    return SExp.list("via", SExp.list("at", write_layer.number(at[0]), write_layer.number(at[1])),
                     SExp.list("size", write_layer.number(size)), SExp.list("drill", write_layer.number(drill)),
                     SExp.list("layers", write_layer.string("F.Cu"), write_layer.string("B.Cu")),
                     SExp.list("net", write_layer.string(net)), SExp.list("uuid", write_layer.string(U.format(n))))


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


def _edge(pcb: Path) -> tuple[float, float, float, float]:
    """The longest vertical Edge.Cuts line from the raw tokens: (x, y_low, y_high, inward sign)."""
    root = write_layer.load(pcb)
    lines, xs = [], []
    for c in root.children:
        if c.is_atom or c.name != "gr_line" or str(c.find("layer").values[0]) != "Edge.Cuts":
            continue
        (x0, y0), (x1, y1) = ([float(v) for v in c.find(t).values[:2]] for t in ("start", "end"))
        xs += [x0, x1]
        if x0 == x1:
            lines.append((abs(y1 - y0), x0, min(y0, y1), max(y0, y1)))
    _len, x, lo, hi = max(lines)
    return x, lo, hi, 1.0 if x <= (min(xs) + max(xs)) / 2 else -1.0


def _edge_clearance(pcb: Path) -> float:
    data = board_rules._read_project(pcb.with_suffix(".kicad_pro"))
    return board_rules._constraint_before(data, "min_copper_edge_clearance")[0]


def _edge_seg(pcb: Path, gap: float) -> tuple[Path, float]:
    """A 0.25 mm GND segment parallel to the edge with its copper ``gap`` mm inside it."""
    x, lo, hi, sign = _edge(pcb)
    cx, mid = x + sign * (gap + 0.125), (lo + hi) / 2
    return _board(pcb, _seg(1, (cx, mid - 1), (cx, mid + 1))), x


def test_errors_are_known_by_item_uuids_never_descriptions(demo: Path) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (5, 1)), _seg(2, (1, 2), (5, 2)))

    def errors(*items: dict) -> dict:
        return tw._errors(lambda _p: {"violations": [{"type": "t", "severity": "error", "description": str(items), "items": list(items)}]}, pcb)

    one, two = _item(U.format(1)), _item(U.format(2))
    a, b = errors(two | {"description": "w 0.25"}, one), errors(one | {"description": "w 1.0"}, two)
    assert drc_compare.new_findings(a, b, "b") == [] and drc_compare.new_findings(errors(one), a, "b")
    with pytest.raises(checkpoint.NotVerified):
        drc_compare.new_findings(a, errors({"uuid": U.format(1) + "x"}), "b")


def test_a_segment_in_an_existing_edge_violation_is_never_widened(demo: Path, tmp_path: Path) -> None:
    need = _edge_clearance(demo)
    assert need > 0
    pcb, _x = _edge_seg(demo, need / 2)  # copper under the edge clearance: an error of the source DRC
    found = _propose(pcb, tmp_path, target=1.0, real_drc=True)
    assert found["status"] == "nothing_to_do", found
    assert [(r["uuid"], r["reason"]) for r in found["kept"]] == [(U.format(1), "existing_drc_violation")]


@pytest.mark.parametrize("room, target, step", [(0.1, 1.0, 0.05), (0.3, 2.0, 0.1)], ids=["reviewer_repro", "far"])
def test_the_propose_steps_down_under_kicad_drc_near_the_edge(demo: Path, tmp_path: Path, room, target, step) -> None:
    need = _edge_clearance(demo)
    pcb, x = _edge_seg(demo, need + room)  # the reviewer's repro: copper 0.1 mm from the edge, widened towards 1.0 mm
    found = _propose(pcb, tmp_path, target=target, step_mm=step, real_drc=True)
    assert found["status"] == "proposed", found
    width = found["widened"][0]["to_width_mm"]
    assert 0.25 < width < target, found
    done = tw.confirm_track_widening(pcb, found["revision_token"])
    assert done["status"] == "widened", done
    raw = _raw(Path(done["output_pcb"]), 1)
    assert abs(raw["start"][0] - x) - raw["width"][0] / 2 >= need - 1e-9  # edge gap from the raw tokens


def test_free_space_widens_to_the_target_and_the_revision_holds_it(demo: Path, tmp_path: Path) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (5, 1)))
    before = _digest(pcb.parent)
    found = _propose(pcb, tmp_path)
    assert found["status"] == "proposed", found
    assert [(r["uuid"], r["to_width_mm"]) for r in found["widened"]] == [(U.format(1), 0.5)]
    assert found["gate"] == "not_a_gate" and "verify_board PASS" in found["note"]
    done = tw.confirm_track_widening(pcb, found["revision_token"], drc=_stub)
    assert done["status"] == "widened" and done["gate"] == "not_a_gate", done
    assert _raw(Path(done["output_pcb"]), 1)["width"] == [0.5]
    assert _digest(pcb.parent) == before  # the original is untouched


def test_a_wider_segment_is_never_narrowed(demo: Path, tmp_path: Path) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (5, 1), width=0.8))
    found = _propose(pcb, tmp_path)
    assert found["status"] == "nothing_to_do" and found["kept"][0]["reason"].startswith("already"), found


def test_steps_down_next_to_a_foreign_track(demo: Path, tmp_path: Path) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (5, 1)), _seg(2, (1, 2), (5, 2), net=OTHER))
    need = _clearance(pcb)
    found = _propose(pcb, tmp_path, target=2.0)
    assert found["status"] == "proposed", found
    done = tw.confirm_track_widening(pcb, found["revision_token"], drc=_stub)
    assert done["status"] == "widened", done
    mine, theirs = _raw(Path(done["output_pcb"]), 1), _raw(Path(done["output_pcb"]), 2)
    width = mine["width"][0]
    gap = (theirs["start"][1] - mine["start"][1]) - width / 2 - theirs["width"][0] / 2  # edge to edge, raw tokens
    assert 0.25 < width < 2.0
    assert gap >= need - 1e-9 and gap < need + 0.05 / 2 + 1e-9  # one step wider would not clear
    assert round((2.0 - width) / 0.05, 6) == int(round((2.0 - width) / 0.05))  # on the 0.05 mm ladder


def test_steps_down_next_to_a_foreign_via_and_its_hole(demo: Path, tmp_path: Path) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (5, 1)), _via(2, (3, 2)))
    need = _clearance(pcb)
    found = _propose(pcb, tmp_path, target=2.0)
    width = found["widened"][0]["to_width_mm"]
    gap = 1.0 - width / 2 - 0.3  # via ring radius 0.3 at (3, 2), track centre line y = 1
    assert need - 1e-9 <= gap < need + 0.05 / 2 + 1e-9, (width, gap, need)


def test_a_custom_width_rule_on_the_net_leaves_the_segment_not_checked(demo: Path, tmp_path: Path) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (5, 1)))
    # the one tolerated hand-written KiCad file: a test-local .kicad_dru under tmp_path (CLAUDE.md P2)
    pcb.with_suffix(".kicad_dru").write_text(
        '(version 1)\n(rule "gnd max"\n  (condition "A.NetName == \'GND\'")\n  (constraint track_width (max 0.3mm)))\n',
        encoding="utf-8")
    found = _propose(pcb, tmp_path)
    assert found["status"] == "nothing_to_do", found
    assert found["kept"][0]["reason"] == "not_checked" and found["kept"][0]["rules"] == ["gnd max"]


def test_drift_is_refused_and_the_token_is_single_use(demo: Path, tmp_path: Path) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (5, 1)))
    found = _propose(pcb, tmp_path)
    done = tw.confirm_track_widening(pcb, found["revision_token"], drc=_stub)
    assert done["status"] == "widened"
    again = tw.confirm_track_widening(pcb, found["revision_token"], drc=_stub)
    assert again["status"] != "widened", again
    other = _propose(pcb, tmp_path / "b")
    _board(pcb, _seg(1, (1, 1), (5, 1)), _seg(3, (1, 9), (5, 9)))  # the board changes after the proposal
    drift = tw.confirm_track_widening(pcb, other["revision_token"], drc=_stub)
    assert drift["status"] != "widened" and "changed" in str(drift), drift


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


def test_a_new_drc_error_that_names_no_widened_segment_refuses_the_propose(demo: Path, tmp_path: Path) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (5, 1)))
    other = {"violations": [{"type": "clearance", "severity": "error", "description": "c", "items": [_item("a"), _item("b")]}]}
    found = _propose(pcb, tmp_path, drc=lambda p: other if p.parent.name == "p" else CLEAN)
    assert found["status"] == "refused" and "name no widened segment" in found["reason"], found
