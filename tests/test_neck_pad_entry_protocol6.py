"""Build ticket 109 (owner's decision, ticket 108): protocol 6 allows a necked pad entry.

A narrower-than-class track is a *forced neck* only when ALL of these hold; otherwise it stays
an under-width fail:

1. the pad geometry forces it: the class width plus the class clearance cannot fit between the
   neighbouring pads, ``w <= s + 2(g - c)`` is violated by the class width;
2. its width is at or above the board minimum (``min_track_width``);
3. it lies within the length bound from the pad edge, measured along the track;
4. it is counted and labelled "PASS (necked)" (see ``test_rung_runner_necked_label.py``).

Every geometry fact is read from the RAW S-expressions: pad ``(at)``, ``(size)``, ``(layers)``,
``(primitives)``; segment ``(start)``, ``(end)``, ``(width)``. The board is a ``tmp_path`` copy of
the committed rung-1 input (``evals/rung1/layout_run/07_poured``); copper is added through
``write_layer`` (low-level S-expression API) and ``parse_string``. Nothing in the repo is written.

Raw geometry of that board (verified from its ``(pad ...)`` nodes): U1 ``(at 153 107.5)``,
pads 0.8 x 0.2 mm at 0.4 mm pitch, pad 4 (+3V3, Power class 0.4 mm / 0.2 mm clearance) at
(151.55, 107.9) between pad 3 (GND) and pad 5, gap 0.2 mm: the Power limit there is
0.2 + 2 * (0.2 - 0.2) = 0.2 mm. Board minimum track width 0.127 mm.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import rung_backends, rung_runner, write_layer
from tests._fixture_copy import copy_fixture

ROOT = Path(__file__).resolve().parents[1]
RUNG1 = ROOT / "evals" / "rung1" / "layout_run" / "07_poured"
BOARD_NAME = "rung1_usbc_attiny1616.kicad_pcb"
NET_ID = {"+3V3": 1, "/VBUS_F": 7, "GND": 8}

PASS_BOARD_BEYOND_PAD_MM = (0.6972 - 0.4) + 0.4659 + 0.0103 + 0.9845  # 1.7579: from the pad edge x = 151.15


@pytest.fixture
def board(tmp_path):
    project = tmp_path / "proj"
    copy_fixture(RUNG1, project)
    return project / BOARD_NAME


def _add(board: Path, segments, net: str = "+3V3", layer: str = "F.Cu"):
    root = write_layer.load(board)
    for (sx, sy), (ex, ey), width in segments:
        root.children.append(parse_string(
            f'(segment (start {sx} {sy}) (end {ex} {ey}) (width {width}) (layer "{layer}") (net {NET_ID[net]}) '
            f'(uuid "00000000-0000-4000-8000-{len(root.children):012d}"))'))
    write_layer.save(root, board)


def _classify(board: Path, max_length_mm=None):
    project = rung_backends._project_rules(board)
    items, _checked = rung_backends.under_width_items(board, Counter(), project)
    kwargs = {} if max_length_mm is None else {"max_length_mm": max_length_mm}
    return rung_backends.classify_necks(board, items, project, **kwargs)


def _by_width(items):
    return sorted((i["delivered_mm"], i["neck_verdict"], i["neck_reason"]) for i in items)


# --- the forced neck ----------------------------------------------------------------------------


def test_the_length_bound_is_stated_in_the_protocol_and_covers_the_pass_board():
    policy = rung_runner.load_protocol()["policies"]["necked_pad_entry"]
    assert policy["label"] == "PASS (necked)"
    assert PASS_BOARD_BEYOND_PAD_MM < policy["max_length_beyond_pad_mm"] < 7.8
    assert rung_backends.necked_pad_entry_policy()["max_length_beyond_pad_mm"] == policy["max_length_beyond_pad_mm"]


# --- what is never a neck ------------------------------------------------------------------------


def test_a_pad_whose_geometry_cannot_be_read_never_forces_a_neck(board):
    """Fail closed: a flipped footprint's pads are not read (their stored geometry is not verified), so the
    neck at one of them is a fail, not a guess."""
    root = write_layer.load(board)
    u1 = next(c for c in root.children if c.name == "footprint" and "VQFN" in str(c.values[0]))
    write_layer.set_string(u1.find("layer"), 0, "B.Cu")
    write_layer.save(root, board)
    _add(board, [((151.55, 107.9), (150.8528, 107.9), 0.15)])
    assert _by_width(_classify(board)) == [(0.15, "fail", "not_forced_by_pad_geometry")]


# --- review fixes: guard tests that go red when their guard line is removed ----------------------------


def _make_neighbour_unreadable(board: Path):
    """Pad 3 of U1 (GND, 0.4 mm from pad 4) becomes a trapezoid, a shape the check does not read."""
    root = write_layer.load(board)
    u1 = next(c for c in root.children if c.name == "footprint" and "VQFN" in str(c.values[0]))
    pad3 = next(p for p in u1.find_all("pad") if str(p.values[0]) == "3")
    write_layer.set_symbol(pad3, 2, "trapezoid")
    write_layer.save(root, board)


def test_an_unreadable_neighbour_pad_next_to_a_contact_pad_stops_the_judgement(board):
    """Review BLOCKS 3: unknown is never evidence of room. The neck at U1.4 is NOT judged; the check raises."""
    _make_neighbour_unreadable(board)
    _add(board, [((151.55, 107.9), (150.8528, 107.9), 0.15)])
    with pytest.raises(rung_backends.UnderWidthCheckError, match="does not read"):
        _classify(board)


def test_an_unreadable_neighbour_pad_makes_the_attempt_a_router_failure_never_a_neck(tmp_path):

    # the router adds the neck; its output board has the unreadable neighbour pad already (input copy edited)
    source = tmp_path / "pre"
    copy_fixture(RUNG1, source)
    _make_neighbour_unreadable(source / BOARD_NAME)
    report = _run_rung1_from(tmp_path, source, [((151.55, 107.9), (150.8528, 107.9), 0.15)])
    attempt = report["attempts"][0]
    assert attempt["status"] != "PASS"
    assert attempt["cause"] == "router-failure"
    assert attempt["router_facts"]["under_width_check"]["ran"] is False
    assert "necked" not in attempt["router_facts"]["under_width_check"]


def _run_rung1_from(tmp_path, source: Path, segments):
    from test_rung_runner_necked_label import PASS_GATE, _router_adding

    name = "rung1_usbc_attiny1616"
    return rung_runner.run_rung(
        rung="neck-unreadable", backend_name="freerouting", board=source / f"{name}.kicad_pcb",
        rule_files=[source / f"{name}.kicad_pro"],
        plan=rung_runner.load_protocol()["backends"]["freerouting"]["plan"][:1],
        backend=rung_backends.with_under_width_check(_router_adding(segments)),
        gate=lambda board: dict(PASS_GATE), baseline={"rules": "pinned"}, tool_versions={},
        runs_root=tmp_path / "runs", repo_state=lambda: {"commit": "abc123", "dirty": False},
        protocol=rung_runner.load_protocol(), invariants=lambda board: {},
    )
