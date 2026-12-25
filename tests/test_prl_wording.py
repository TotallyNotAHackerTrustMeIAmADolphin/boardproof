"""Tools that run kicad-cli on the project's own file say that it can write a .kicad_prl there (issue 664).

kicad-cli 10.0.9 writes ``<name>.kicad_prl`` beside a sheet or board it reads when none is there. These tools
hand it the user's path (measured, and read from the code for the confirm tools), so their text names the file and
claims no more than that no design file is written.
"""

from __future__ import annotations

import asyncio
import re
import subprocess
from pathlib import Path

import pytest
from mcp.client.client import Client

from boardproof import orphan_footprints as of
from boardproof.server import build_server
from tests.test_orphan_footprints import _cli, make_board

_ON_THE_ORIGINAL = (
    "pcb_run_drc", "sch_run_erc", "report_board_tidiness", "propose_dangling_copper_removal", "propose_track_widening",
    "find_floating_connections", "check_connectivity", "export_spice_netlist", "propose_schematic_import",
    "propose_orphan_footprint_removal", "propose_connector_pin_labels", "render_board_diagnostic",
    "render_schematic_diagnostic", "export_manufacturing_package", "run_pre_order_check", "confirm_schematic_import",
    "confirm_connector_pin_labels", "confirm_track_widening", "confirm_keepouts_and_slots",
    "fix_annotation", "panelize_board",
)
_NO_WRITE = re.compile(r"writes? nothing|nothing is written|(?<!is )read-only|only read\b", re.IGNORECASE)


def _descriptions() -> dict[str, str]:
    async def go() -> dict[str, str]:
        async with Client(build_server(), mode="auto") as client:
            for toolset in (await client.call_tool("list_toolsets", {})).structured_content["result"]:
                assert not (await client.call_tool("load_toolset", {"name": toolset["name"]})).is_error
            return {t.name: " ".join(t.description.split()) for t in (await client.list_tools()).tools}

    return asyncio.run(go())


def test_the_tools_that_run_kicad_cli_on_the_original_name_the_prl_and_claim_no_more():
    texts = _descriptions()
    silent = [n for n in _ON_THE_ORIGINAL if ".kicad_prl" not in texts[n]]
    claims = {n: found for n in _ON_THE_ORIGINAL if (found := _NO_WRITE.findall(texts[n]))}
    assert (silent, claims) == ([], {})


@pytest.mark.skipif(not _cli(), reason="kicad-cli not installed")
@pytest.mark.no_netlist_memo  # the memo would answer an export without a run, which the spy would not see
def test_the_orphan_removal_confirm_has_the_sentence_only_if_it_reads_the_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Its proposal reads the source sheet; the confirm works on copies (review round 1, B1)."""
    pcb = make_board(tmp_path)
    proposal = of.propose_orphan_footprint_removal(pcb, output_dir=tmp_path / "out")
    on_source: list[str] = []
    calls: list[list[str]] = []
    real = subprocess.Popen

    class Spy(real):
        def __init__(self, args, *rest, **kwargs):
            calls.append([str(a) for a in args])
            on_source.extend(a for a in map(str, args) if Path(a).parent == pcb.parent and Path(a).suffix in (".kicad_sch", ".kicad_pcb"))
            super().__init__(args, *rest, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", Spy)
    assert of.confirm_orphan_footprint_removal(pcb, proposal["revision_token"])["status"] == "removed"
    assert any("netlist" in c for c in calls)  # the spy saw the run on the copy
    assert (".kicad_prl" in _descriptions()["confirm_orphan_footprint_removal"]) == bool(on_source)
