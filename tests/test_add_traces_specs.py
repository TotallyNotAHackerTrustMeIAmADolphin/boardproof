"""add_traces refuses a spec it does not fully understand and says what it wrote (issue 638).

A downstream project gave 248 tracks ``width`` instead of ``width_mm``: the answer was ``complete`` with no
errors, and every track was 0.25 mm wide. What the answer reports is compared with the raw file here.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import write_layer
from boardproof.toolsets import routing
from tests._project import give_project

FIXTURE = Path(__file__).parent / "fixtures" / "simple_led.kicad_pcb"
GOOD = {"start": [5.0, 8.73], "end": [10.0, 8.73], "width_mm": 0.4, "layer": "B.Cu", "net": "VCC"}


@pytest.fixture
def pcb(tmp_path):
    path = tmp_path / "simple_led.kicad_pcb"
    shutil.copy(FIXTURE, path)
    give_project(path)
    return path


def _add(pcb, specs):
    mcp = MCPServer("test")
    routing.build(mcp)
    return mcp._tool_manager.get_tool("add_traces").fn(str(pcb), specs)


def _tracks(pcb):
    return [(float(n.find("width").values[0]), n.find("layer").values[0]) for n in write_layer.load(pcb).children if n.name == "segment"]


def _without(key, **extra):
    return {**{k: v for k, v in GOOD.items() if k != key}, **extra}


@pytest.mark.parametrize("spec, words", [
    (_without("width_mm", width=0.4), "unknown key 'width' (did you mean 'width_mm'?); the keys are ['end', 'layer', 'net', 'start', 'width_mm']"),
    (_without("layer", laier="B.Cu"), "unknown key 'laier' (did you mean 'layer'?)"),
    (_without("net", nett="VCC"), "unknown key 'nett' (did you mean 'net'?)"),
    ({**GOOD, "zz": 1}, "unknown key 'zz'"),
    (_without("start"), "lacks the required key 'start'"),
    ({**GOOD, "width_mm": "0.4"}, "width_mm must be a finite number above 0, got '0.4'"),
    ({**GOOD, "width_mm": True}, "width_mm must be a finite number above 0"),
    ({**GOOD, "width_mm": None}, "width_mm must be a finite number above 0"),
    ({**GOOD, "width_mm": 0}, "width_mm must be a finite number above 0"),
    ({**GOOD, "end": [10.0, "8.73"]}, "end must be [x, y]"),
    ({**GOOD, "end": ["R1", "1"]}, "end must be [x, y]"),
    ({**GOOD, "net": 3}, "net must be a non-empty text"),
    ({**GOOD, "layer": "B.cu"}, "layer 'B.cu' is no copper layer of this board (did you mean 'B.Cu'?)"),
    ({**GOOD, "layer": "F.SilkS"}, "is no copper layer of this board"),
    ({**GOOD, "net": "VCCC"}, "net 'VCCC' is not on this board (did you mean 'VCC'?)"),
    ({**GOOD, "end": GOOD["start"]}, "has no length"),
    ({**GOOD, "width_mm": 1e-9}, "is below KiCad's resolution of 1 nm"),
    ("start", "must be an object"),
])
def test_one_bad_spec_refuses_the_whole_call_and_writes_nothing(pcb, spec, words):
    before = pcb.read_bytes()
    result = _add(pcb, [GOOD, spec])
    assert (result["status"], result["ok"], result["code"], result["added"]) == ("error", False, "invalid_spec", 0)
    assert "specs[1]" in result["reason"] and words in result["reason"] and "nothing was written" in result["reason"]
    assert pcb.read_bytes() == before


def test_one_answer_names_the_faults_of_every_spec(pcb):
    reason = _add(pcb, [{**GOOD, "layer": "F.SilkS", "net": "NOPE"}, {**GOOD, "width": 1}, {**GOOD, "width_mm": "1", "net": "NOPE"}])["reason"]
    for words in ("specs[0].layer 'F.SilkS'", "specs[0].net 'NOPE'", "specs[1] has unknown key 'width'", "specs[2].width_mm must be", "specs[2].net 'NOPE'"):
        assert words in reason, reason


def test_specs_that_is_no_list_is_refused(pcb):
    before = pcb.read_bytes()
    assert _add(pcb, GOOD)["code"] == "invalid_spec" and pcb.read_bytes() == before


def test_the_answer_counts_what_the_file_holds(pcb):
    second = {**GOOD, "start": [5.0, 16.0], "end": [10.0, 16.0]}
    thin = {**GOOD, "start": [5.0, 18.0], "end": [10.0, 18.0], "width_mm": 0.3, "layer": "F.Cu"}
    result = _add(pcb, [GOOD, second, thin])
    assert result["status"] == "complete" and result["added"] == 3
    assert result["tracks"] == [{"width_mm": 0.3, "layer": "F.Cu", "count": 1}, {"width_mm": 0.4, "layer": "B.Cu", "count": 2}]
    assert sorted(_tracks(pcb)) == [(0.3, "F.Cu"), (0.4, "B.Cu"), (0.4, "B.Cu")]
    assert result["defaults_used"] == {} and result["without_net"] == 0 and result["duplicates_skipped"] == []
    assert "diagnostics" in result["look"] and "render_board_routing" in result["look"]  # issue 690: found too late
    assert "look" not in _add(pcb, [GOOD])  # a duplicate: nothing was written


def test_a_default_that_was_used_is_named(pcb):
    result = _add(pcb, [GOOD, {"start": [5.0, 16.0], "end": [10.0, 16.0]}])
    assert result["status"] == "complete"
    assert result["defaults_used"] == {
        "width_mm": {"value": 0.25, "count": 1, "specs": [1], "truncated": False},
        "layer": {"value": "F.Cu", "count": 1, "specs": [1], "truncated": False},
    }
    assert result["without_net"] == 1
    assert (0.25, "F.Cu") in _tracks(pcb)


def test_a_track_that_is_already_there_is_not_counted_as_added(pcb):
    assert _add(pcb, [GOOD])["added"] == 1
    before = pcb.read_bytes()
    again = _add(pcb, [GOOD])
    assert (again["added"], again["duplicates_skipped"], again["tracks"]) == (0, [0], [])
    assert pcb.read_bytes() == before


def test_null_net_means_no_net(pcb):
    result = _add(pcb, [{**GOOD, "net": None}])
    assert result["status"] == "incomplete" and result["without_net"] == 1  # its netless copper ends on VCC pads (issue 894)
