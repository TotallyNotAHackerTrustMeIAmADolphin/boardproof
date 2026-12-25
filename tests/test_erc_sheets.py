"""sch_run_erc and check_project put each ERC finding on the sheet that holds its item (issue 460, item 17).

Measured with kicad-cli 10.0.9 (the project's earlier ERC measurements used 10.0.7), on a project built
through the tools: a project-local symbol library ``scbe``, a symbol from it on the root and one on
``sub.kicad_sch``, then the library file rewritten (a wider body rectangle) so the embedded copies no
longer match it:

* ``lib_symbol_mismatch`` for both symbols, and kicad-cli files BOTH under the root sheet path "/" in
  ``sheets[].violations``; the sub-sheet's symbol is not under "/Sub/". Cause, in KiCad's source
  (``eeschema/erc/erc.cpp`` ``TestLibSymbolIssues`` makes the finding without a sheet path;
  ``erc_report.cpp`` files such a finding under the first sheet of the hierarchy). The same holds for
  ``lib_symbol_issues``, ``footprint_link_issues``, ``footprint_filters``, ``simulation_model`` and others.
* ``sheet_tree`` and the raw ``(uuid ...)`` nodes tell which file holds the item: the finding's first item
  uuid is the symbol's uuid in ``sub.kicad_sch``.
* a sheet file used twice gives ONE finding (the marker is per screen), still filed under "/": the use is
  not knowable from the report, so the tool lists the candidates and picks none.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import erc_sheets, kicad_cli, sheet_authoring, sheet_tree, write_layer
from boardproof.toolsets import library as library_toolset
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from boardproof.toolsets import verification
from tests._fixture_copy import copy_fixture
from tests.test_sheet_pins import _add_twin
from tests.test_symbol_libs import _TINY_LIB, _tools, _write_lib


@pytest.fixture
def tools():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")
    out: dict = {}
    for module in (schematic_toolset, verification):
        mcp = MCPServer("t")
        module.build(mcp)
        out.update({t.name: t.fn for t in mcp._tool_manager.list_tools()})  # type: ignore[attr-defined]
    return out


def _project(tmp_path: Path, tools, sheet_uses: int) -> tuple[Path, Path]:
    """Root with R1 and a sub-sheet file with R2, both from the project library ``scbe``, whose library
    file is then rewritten so every embedded copy mismatches. ``sheet_uses`` sheet symbols point at the file."""
    root = Path(project_toolset._project_create(str(tmp_path / "proj"), "demo")["schematic_path"])
    lib = _write_lib(root.parent / "lib" / "scbe.kicad_sym")
    reg = _tools(library_toolset)["register_library_asset"](str(root.parent), symbol_lib_path=str(lib))
    assert reg["symbol"]["status"] == "ok", reg
    assert sheet_authoring.create_sheets(str(root), [{"file": "sub.kicad_sch"}])["status"] == "ok"
    sub = root.parent / "sub.kicad_sch"
    for sheet, ref in ((root, "R1"), (sub, "R2")):
        placed = tools["add_symbols"](str(sheet), [{"lib_id": "scbe:R", "x": 50.8, "y": 50.8, "ref": ref, "value": "1k"}])
        assert placed["status"] == "ok", placed
    spec = {"file": "sub.kicad_sch", "name": "Sub0", "x": 50.8, "y": 101.6, "pins": [{"name": "A0", "direction": "input"}]}
    attached = sheet_authoring.add_sheet_symbols(str(root), [spec])
    assert attached["status"] == "ok", attached
    if sheet_uses == 2:
        _add_twin(root, "Sub0", "Sub1", "11111111-1111-4111-8111-111111111111", 152.4)
    write_layer.save(parse_string(_TINY_LIB.replace("(end 1.016 2.54)", "(end 1.5 2.54)")), lib)
    return root, sub


def _mismatches(out: dict) -> dict[str, dict]:
    found = {}
    for v in out["violations"]:
        if v["type_str"] == "lib_symbol_mismatch":
            found[v["items"][0]] = v
    return found


def _copy(root: Path, tmp_path: Path) -> Path:
    """kicad-cli writes beside its input: the raw run happens on a copy of the folder."""
    dest = tmp_path / "rawcopy"
    copy_fixture(root.parent, dest)
    return dest / root.name


# ---------------------------------------------------------------------------- the resolver alone


def _raw(tree, *findings):
    """A raw report with every use of the tree listed and each finding (uuid, sheet index) under its sheet."""
    sheets = [{"path": "/" if i == 0 else f"/S{i}/", "uuid_path": up, "violations": []} for i, (_f, up) in enumerate(tree.uses)]
    for uuid, at in findings:
        sheets[at]["violations"].append({"type": "lib_symbol_mismatch", "severity": "warning", "description": "d",
                                         "items": [{"description": "x", "uuid": uuid}] if uuid else []})
    return {"sheets": sheets}


def test_one_sheet_use_needs_no_check(tools, tmp_path):
    root = Path(project_toolset._project_create(str(tmp_path / "solo"), "demo")["schematic_path"])
    tree = sheet_tree.walk(root)
    res = erc_sheets.resolve(tree, {"sheets": [{"path": "/", "uuid_path": tree.uses[0][1], "violations": []}]})
    assert res["status"] == "not_needed" and res["entries"] == []
    assert erc_sheets.resolve(tree, None)["status"] == "unavailable"


def test_grouping_sees_the_corrected_sheet_and_still_checks_alignment_against_kicad_cli():
    from boardproof import erc_groups

    def finding(uuid):
        return {"type": "isolated_pin_label", "severity": "warning", "description": "d",
                "items": [{"description": 'Label "ONLY"', "uuid": uuid}]}

    raw = {"sheets": [{"path": "/", "uuid_path": "/a", "violations": [finding("u1"), finding("u2")]}]}
    listed = [{"type_str": "isolated_pin_label", "description": "d", "sheet": "/"}] * 2
    plain = erc_groups.grouping_for(raw, listed)
    assert [g["sheets"] for g in plain["groups"]] == [["/"]]
    fixed = erc_groups.grouping_for(raw, listed, ["/", "/Sub/"])
    assert [g["sheets"] for g in fixed["groups"]] == [["/", "/Sub/"]]
    # a list that does not line up with the raw report is still refused, whatever the corrected sheets say
    assert erc_groups.grouping_for(raw, [{**listed[0], "sheet": "/Sub/"}] * 2, ["/", "/Sub/"])["status"] == "unavailable"
