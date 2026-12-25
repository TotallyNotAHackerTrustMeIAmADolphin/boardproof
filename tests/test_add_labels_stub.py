"""add_labels and connect_pins never put a label on a pin by default (issue 523): the stub, its proof and its refusals."""

from __future__ import annotations

import pytest
from boardproof.toolsets import schematic as schematic_toolset
from tests import _label_stub_fixture as fx
from tests._label_stub_fixture import RES, TOP
from tests import _kicad_faults
from boardproof import write_layer

tools = fx.tools

END = (TOP[0], 44.45)  # 2.54 mm above the pin


def _label(text: str, at: tuple[float, float], kind: str = "label", **extra) -> dict:
    return {"kind": kind, "text": text, "x": at[0], "y": at[1], **extra}


def test_a_point_another_spec_of_the_call_takes_is_not_free(tmp_path, tools):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    out = tools["add_labels"](str(sch), [_label("SIG", TOP), _label("OTHER", (TOP[0], 45.72))])
    assert out["code"] == "stub_blocked" and "specs[1]" in str(out["blocked"]), out


def _broken(monkeypatch, change) -> None:
    """Change the staged sheet after it is written and before it is checked."""
    real = schematic_toolset._verify_schematic_write

    def corrupted(path, written, *args, **kwargs):
        root = write_layer.load(written)
        change(root)
        _kicad_faults.write_unchecked(root, written)
        return real(path, written, *args, **kwargs)

    monkeypatch.setattr(schematic_toolset, "_verify_schematic_write", corrupted)


def _drop_wire(root) -> None:
    root.children[:] = [c for c in root.children if c.is_atom or c.name != "wire"]


def _move_label(root) -> None:
    write_layer.set_number(root.find_children("label")[0].find_children("at")[0], 0, 105.41)


def _short_wire(root) -> None:
    write_layer.set_number(root.find_children("wire")[0].find_children("pts")[0].find_children("xy")[0], 1, 46.355)


def _double_wire(root) -> None:
    """A second wire over the stub: the nets stay, only the count of new wires tells."""
    from boardproof import pin_wiring

    root.children.append(pin_wiring.wire_node(TOP, END))


@pytest.mark.parametrize("change", [_drop_wire, _move_label, _short_wire, _double_wire])
def test_a_corrupted_stub_is_not_verified_and_leaves_the_sheet_alone(tmp_path, tools, monkeypatch, change):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    before = sch.read_bytes()
    _broken(monkeypatch, change)
    out = tools["add_labels"](str(sch), [_label("SIG", TOP)])
    assert out["status"] != "ok" and "write_not_verified" in out["reason"] and "stubs_keep_the_nets" in out["reason"], out
    assert sch.read_bytes() == before


# ---- the proof: each check goes red when the staged sheet is not what the plan says


def test_a_pin_the_netlist_does_not_list_is_not_proven(tmp_path, tools, monkeypatch):
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES)
    real = schematic_toolset._netlist_census

    def without_r1(*args, **kwargs):
        census = real(*args, **kwargs)
        census["exact_nets"] = {n: {k: c for k, c in nodes.items() if k[0] != "R1"} for n, nodes in census["exact_nets"].items()}
        return census

    monkeypatch.setattr(schematic_toolset, "_netlist_census", without_r1)
    before = sch.read_bytes()
    out = tools["add_labels"](str(sch), [_label("SIG", TOP)])
    assert out["status"] != "ok" and "does not list R1.1" in out["reason"] and sch.read_bytes() == before, out


# ---- connect_pins


def test_connect_pins_moves_the_label_off_a_short_leg(tmp_path, tools):
    """An L of two 1.27 mm legs: the middle of a leg is 0.635 mm from a pin, the corner has 1.27 mm to both."""
    sch = fx.new_sheet(tmp_path)
    fx.add(tools, sch, RES, {**RES, "ref": "R2", "x": round(TOP[0] + 1.27 + 3.81, 2), "y": 45.72, "rotation": 90})
    out = tools["connect_pins"](str(sch), [{"from": "R1.1", "to": "R2.1", "via": [[TOP[0], 45.72]], "net_label": "MID"}])
    assert out["ok"] is True, out
    assert fx.labels(sch)["MID"] == (TOP[0], 45.72) and fx.found(tools, sch) == []
