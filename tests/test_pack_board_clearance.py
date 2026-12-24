"""Issue 378: pack_footprints_densely takes the clearance between two footprints from the board
rules (largest net-class clearance of their pad nets, the board minimum, the caller value as a
floor) and names a pair a conditioned custom rule may change as not checked."""

from __future__ import annotations

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import board_rules, write_layer
from boardproof.toolsets import placement

REFS = ["R1", "R2"]


def _tools() -> dict:
    mcp = MCPServer("test")
    placement.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}


def _demo(kicad_demo, default_clearance: float | None = None, dru_text: str | None = None):
    pcb = kicad_demo("pic_programmer") / "pic_programmer.kicad_pcb"
    pro = pcb.with_suffix(".kicad_pro")
    if default_clearance is not None:  # through the project's .kicad_pro writer, never a text edit
        data = board_rules._read_project(pro)
        for nc in data["net_settings"]["classes"]:
            if nc.get("name") == "Default":
                nc["clearance"] = default_clearance
        board_rules._write_project(pro, data)
    if dru_text is not None:  # the test-local .kicad_dru under tmp_path, the tolerated exception of P2
        write_layer.save_bytes(dru_text.encode("utf-8"), pcb.with_suffix(".kicad_dru"), verify=lambda _p: None)
    return pcb


PHYSICAL = "(version 1)\n(rule \"ph\"\n\t(constraint physical_clearance (min 1.5mm)))\n"


@pytest.mark.parametrize(("text", "named"), [(PHYSICAL, ["ph"])])
def test_conditioned_rule_marks_the_pair_not_checked(kicad_demo, text, named) -> None:
    pcb = _demo(kicad_demo, dru_text=text)
    out = _tools()["pack_footprints_densely"](str(pcb), REFS)
    (pair,) = out["pairs"]
    assert pair["checked"] is (not named)
    assert pair.get("may_be_overridden_by", []) == named
    assert out["not_checked_count"] == (1 if named else 0)
    if named:
        assert out["status"] == "partial"
