"""Issue 256: ``placement_anchor.write_poses`` sets a footprint's position AND rotation from raw tokens.

Every expectation is hand-computed from the raw ``(at ...)`` tokens of the file before the write
(pad and text coordinates are footprint-local and stay; pad, text and property angles are stored
board-absolute and move by the same delta as the footprint), never from a ``kicad_tools``
property and never through ``raw_geometry.place``. KiCad 10 boards (version 20260206) are a copy of
the rung-2 fixture; older-format boards are built through ``kicad_tools`` and saved through the
write layer.
"""

from __future__ import annotations

import math
import shutil
from pathlib import Path

import pytest

from boardproof import placement_anchor as pa
from tests.test_placement_anchor import _fp, _root

KICAD10 = Path(__file__).parent / "fixtures" / "uw" / "r2krt" / "in" / "pic_programmer.kicad_pcb"


@pytest.fixture
def pic(tmp_path) -> Path:
    out = tmp_path / "pic.kicad_pcb"
    shutil.copyfile(KICAD10, out)
    return out


def _at(node) -> list[float]:
    values = [float(v) for v in node.find("at").values]
    return values + [0.0] * (3 - len(values))


def _turn(origin, angle, local):
    """KiCad's rotation on a y-down page, counter-clockwise on screen, written out by hand."""
    c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    return (origin[0] + local[0] * c + local[1] * s, origin[1] - local[0] * s + local[1] * c)


def _snapshot(path, ref):
    """Raw facts of one footprint: its (at), and for every pad its local (x, y) and angle, and the angle
    of every text and property."""
    fp = _fp(_root(path), ref)
    pads = [(_at(p)[:2], _at(p)[2]) for p in fp.children if not p.is_atom and p.name == "pad"]
    texts = [_at(t)[2] for t in fp.children if not t.is_atom and t.name in ("fp_text", "property") and t.find("at") is not None]
    return _at(fp), pads, texts


def _others(path, skip):
    """Every top-level node other than the footprints in ``skip``, as text."""
    from boardproof import _self_check

    root = _root(path)
    # top-level (net n "name") declarations are not compared: KiCad 10 files carry nets by name and the write
    # layer drops the table of a file that still had one, whoever writes it
    return [_self_check.node_text(c) for c in root.children
            if c.is_atom or c.name != "net" and (c.name != "footprint" or _ref(c) not in skip)]


def _ref(fp):
    return next(str(c.children[1].value) for c in fp.children if not c.is_atom and c.name == "property" and c.children[0].value == "Reference")


def _wrapped(a, b):
    d = (a - b) % 360.0
    return min(d, 360.0 - d) < 1e-6


def _check_pose(path, before, ref, pose):
    (bx, by, ba), pads0, texts0 = before
    x, y, angle = pose
    delta = angle - ba
    (ax, ay, aa), pads1, texts1 = _snapshot(path, ref)
    assert (ax, ay) == pytest.approx((x, y)) and _wrapped(aa, angle)
    assert len(pads1) == len(pads0)
    for (local0, pa0), (local1, pa1) in zip(pads0, pads1, strict=True):
        assert local1 == pytest.approx(local0)  # footprint-local coordinates stay
        assert _wrapped(pa1, pa0 + delta)  # the absolute angle moved by exactly delta
        # the page position: the old one turned by delta around the origin, from the new origin
        old_page = _turn((bx, by), ba, local0)
        expected = _turn((x, y), angle, local0)
        turned = _turn((x, y), delta, (old_page[0] - bx, old_page[1] - by))
        assert expected == pytest.approx(turned, abs=1e-6)
    for t0, t1 in zip(texts0, texts1, strict=True):
        assert _wrapped(t1, t0 + delta)


# --------------------------------------------------------------------------- KiCad 10


def test_kicad10_front_quarter_turn_moves_every_angle_and_nothing_else(pic):
    before = _snapshot(pic, "P1")
    assert before[0][2] == -90.0 and all(a == 270.0 for _, a in before[1])
    others = _others(pic, {"P1"})
    result = pa.write_poses(pic, {"P1": (90.0, 70.0, 0.0)})
    assert result == {"changed": 1}
    _check_pose(pic, before, "P1", (90.0, 70.0, 0.0))
    assert [a for _, a in _snapshot(pic, "P1")[1]] == [0.0, 0.0]
    assert _others(pic, {"P1"}) == others


def test_kicad10_back_footprint_with_custom_pads_quarter_turn(pic):
    before = _snapshot(pic, "JP1")
    assert before[0][2] == 0.0
    others = _others(pic, {"JP1"})
    pa.write_poses(pic, {"JP1": (150.0, 100.0, 90.0)})
    _check_pose(pic, before, "JP1", (150.0, 100.0, 90.0))
    assert [a for _, a in _snapshot(pic, "JP1")[1]] == [90.0, 90.0]
    assert _others(pic, {"JP1"}) == others


def test_kicad10_back_footprint_non_quarter_angle_two_footprints_at_once(pic):
    b_jp, b_p1 = _snapshot(pic, "JP1"), _snapshot(pic, "P1")
    pa.write_poses(pic, {"JP1": (150.0, 100.0, 33.5), "P1": (82.0, 61.0, 180.0)})
    _check_pose(pic, b_jp, "JP1", (150.0, 100.0, 33.5))
    _check_pose(pic, b_p1, "P1", (82.0, 61.0, 180.0))
    # one pad of JP1, by hand: local (lx, ly) -> (lx cos + ly sin, -lx sin + ly cos) around the new origin
    (lx, ly), _ = b_jp[1][0]
    c, s = math.cos(math.radians(33.5)), math.sin(math.radians(33.5))
    assert _turn((150.0, 100.0), 33.5, (lx, ly)) == pytest.approx((150.0 + lx * c + ly * s, 100.0 - lx * s + ly * c))
    after = pa.read_parts(_root(pic), {"JP1"})[0]
    assert after.pads[0].at_mm == pytest.approx(_turn((150.0, 100.0), 33.5, (lx, ly)), abs=1e-6)


def test_a_pose_equal_to_the_present_one_writes_nothing(pic):
    raw = pic.read_bytes()
    assert pa.write_poses(pic, {"P1": (81.8, 60.0, -90.0), "C1": (110.49, 78.867, 180.0)}) == {"changed": 0}
    assert pic.read_bytes() == raw
    assert pa.write_poses(pic, {"P1": (81.8, 60.0, 270.0)}) == {"changed": 0}  # 270 is -90


# --------------------------------------------------------------------------- refusals


@pytest.mark.parametrize("pose", [("1", 1.0, 0.0)])
def test_a_pose_that_is_not_three_finite_numbers_is_refused(pic, pose):
    raw = pic.read_bytes()
    with pytest.raises(pa.PoseRefused) as e:
        pa.write_poses(pic, {"P1": pose})
    assert "not three finite numbers" in e.value.problems[0]
    assert pic.read_bytes() == raw
