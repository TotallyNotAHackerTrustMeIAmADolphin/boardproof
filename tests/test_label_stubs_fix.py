"""propose_label_stubs / confirm_label_stubs (issue 523): move every label off its pin in one call, the nets unchanged."""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import label_stubs, write_layer
from tests import _label_stub_fixture as fx
from tests._label_stub_fixture import BOTTOM, RES, TOP
from tests._refusal_table import RefusalTable

tools = fx.tools
END = (TOP[0], 44.45)


def test_a_bad_length_is_refused(tmp_path, tools):
    """One project for the whole table: no case writes anything (issue 618)."""
    sch = fx.new_sheet(tmp_path)
    with RefusalTable(sch.parent) as table:
        for bad in [1.0, 0, -2.54, 30, "2.54", True, float("nan"), None]:
            with table.case(bad):
                assert tools["propose_label_stubs"](str(sch), stub_mm=bad)["code"] == "invalid_spec", bad


# ---- the fail-open checklist


@pytest.mark.parametrize("points", [((91.44, 45.72), (111.76, 45.72))])
def test_a_bus_is_in_the_way_like_a_wire(tmp_path, tools, points):
    from boardproof import pin_wiring

    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    root = write_layer.load(sch)
    bus = pin_wiring.wire_node(*points)
    bus.name = "bus"
    root.children.append(bus)
    write_layer.save(root, sch)
    fx.on_pin(tools, sch, ("SIG", TOP))
    out = tools["propose_label_stubs"](str(sch))
    short = points[0][1] == 44.45  # this one ends 2.54 mm above the pin: 1.27 mm is still free
    assert (out["count"], out["blocked_count"]) == ((1, 0) if short else (0, 1)), out
    assert out["would_move"][0]["length"] == 1.27 if short else "a bus" in out["blocked"][0]["reasons"][0]


# ---- a pin that has a wire: where the label may go on it


def _reasons(tools, sch) -> str:
    out = tools["propose_label_stubs"](str(sch))
    assert out["count"] == 0 and out["ok"] is False and out["blocked"], out
    return str([b["reasons"] for b in out["blocked"]])


def test_a_short_wire_to_another_pin_has_no_room(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES, {**RES, "ref": "R2", "y": round(BOTTOM[1] + 2.0 + 3.81, 2)})
    fx.wire(tools, sch, BOTTOM, (BOTTOM[0], round(BOTTOM[1] + 2.0, 2)))
    fx.on_pin(tools, sch, ("SIG", BOTTOM))
    assert "pin R2.1 is only 0.73 mm" in _reasons(tools, sch)


# ---- the token and the checks (checklist 5, 6, 7)


def _ready(tmp_path, tools) -> tuple[Path, str]:
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    fx.on_pin(tools, sch, ("SIG", TOP))
    return sch, tools["propose_label_stubs"](str(sch))["revision_token"]


@pytest.mark.parametrize("what", ["no_wire", "wrong_place", "half_way"])
def test_the_geometry_check_fires_on_a_wrong_staged_sheet(tmp_path, tools, monkeypatch, what):
    sch, token = _ready(tmp_path, tools)
    before = sch.read_bytes()
    if what == "no_wire":
        monkeypatch.setattr(label_stubs.pin_wiring, "wire_node", lambda a, b, real=label_stubs.pin_wiring.wire_node: real((a[0] + 20, a[1]), (b[0] + 20, b[1])))
    else:
        real = label_stubs._shift
        places = {"wrong_place": (END[0] + 1.27, END[1]), "half_way": (END[0], END[1] + 1.27), "still_on_pin": TOP}
        monkeypatch.setattr(label_stubs, "_shift", lambda label, _to: real(label, places[what]))
    for out in (tools["propose_label_stubs"](str(sch)), tools["confirm_label_stubs"](str(sch), token)):
        assert out["ok"] is False and out["code"] == "write_not_verified" and out["check"] == "stub_reaches_label", out
    assert sch.read_bytes() == before


def test_the_geometry_check_fires_when_the_planned_place_is_itself_too_near_a_pin(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    near = (TOP[0], 45.99)
    fx.wire(tools, sch, TOP, near)
    fx.on_pin(tools, sch, ("SIG", near))
    root = write_layer.load(sch)
    uid = root.find_children("label")[0].find_children("uuid")[0].get_string(0)
    stub = label_stubs.Stub(TOP, label_stubs.Planner(root).pins_at(TOP), near, 1.0, (TOP, near))
    assert "still on a pin" in str(label_stubs.staged_problems(root, [(uid, stub)]))


def test_the_plan_of_the_confirm_must_be_the_proposed_one(tmp_path, tools, monkeypatch):
    sch, token = _ready(tmp_path, tools)
    before = sch.read_bytes()
    monkeypatch.setattr(label_stubs, "lengths", lambda longest: [1.27])
    out = tools["confirm_label_stubs"](str(sch), token)
    assert out["ok"] is False and out["check"] == "same_plan" and sch.read_bytes() == before, out


def test_a_corrupted_write_is_refused_and_leaves_the_sheet_alone(tmp_path, tools, monkeypatch):
    sch, token = _ready(tmp_path, tools)
    before = sch.read_bytes()
    real = write_layer.load

    def corrupted(path, *args, **kwargs):
        node = real(path, *args, **kwargs)
        if Path(path).parent == sch.parent and Path(path).name != sch.name:  # the temporary sibling of the save
            write_layer.set_number(node.find_children("label")[0].find_children("at")[0], 0, 1.0)
        return node

    monkeypatch.setattr(write_layer, "load", corrupted)
    out = tools["confirm_label_stubs"](str(sch), token)
    assert out["ok"] is False and out["code"] == "write_not_verified" and sch.read_bytes() == before, out
