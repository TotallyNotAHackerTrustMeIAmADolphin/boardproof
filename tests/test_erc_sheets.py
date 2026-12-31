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


def test_a_symbol_on_a_sub_sheet_is_reported_on_that_sheet(tools, tmp_path):
    root, _sub = _project(tmp_path, tools, 1)
    raw_report = kicad_cli.run_erc(_copy(root, tmp_path))
    # the measured defect: kicad-cli files both mismatches under the root sheet path
    assert {e["path"]: sum(v["type"] == "lib_symbol_mismatch" for v in e["violations"]) for e in raw_report["sheets"]} == {"/": 2, "/Sub0/": 0}
    out = tools["sch_run_erc"](str(root), detail=True)
    mismatches = _mismatches(out)
    assert set(mismatches) == {"Symbol R1 [R]", "Symbol R2 [R]"}, mismatches
    assert mismatches["Symbol R1 [R]"]["sheet"] == "/" and "sheet_status" not in mismatches["Symbol R1 [R]"]
    r2 = mismatches["Symbol R2 [R]"]
    assert r2["sheet"] == "/Sub0/" and r2["sheet_reported"] == "/" and r2["sheet_status"] == "remapped"
    assert "sub.kicad_sch" in r2["sheet_note"]
    assert out["sheet_check"]["status"] == "ok" and out["sheet_check"]["remapped"] >= 1


def test_a_sheet_file_used_twice_lists_the_uses_and_picks_none(tools, tmp_path):
    root, _sub = _project(tmp_path, tools, 2)
    out = tools["sch_run_erc"](str(root), detail=True)
    r2 = _mismatches(out)["Symbol R2 [R]"]
    assert r2["sheet_status"] == "ambiguous" and r2["sheet"] == "/" and "sheet_reported" not in r2
    assert r2["sheet_candidates"] == ["/Sub0/", "/Sub1/"]
    assert "sheet_status" not in _mismatches(out)["Symbol R1 [R]"]
    assert out["sheet_check"]["ambiguous"] >= 1


def test_the_groups_use_the_corrected_sheet(tools, tmp_path, monkeypatch):
    root, _sub = _project(tmp_path, tools, 1)
    # R2's mismatch is ungrouped in this project, so also check the sheets the tool hands to the grouping
    seen = []
    real = verification._erc_grouping
    monkeypatch.setattr(verification, "_erc_grouping", lambda raw, listed, sheets=None: seen.append(sheets) or real(raw, listed, sheets))
    out = tools["sch_run_erc"](str(root), detail=True)
    assert out["grouping"]["status"] == "ok"
    sheets_in_groups = {s for g in out["groups"] for s in g["sheets"]}
    listed = {v["sheet"] for v in out["violations"]}
    assert sheets_in_groups <= listed
    r2 = next(i for i, v in enumerate(out["violations"])
              if v["type_str"] == "lib_symbol_mismatch" and v["items"][0] == "Symbol R2 [R]")
    assert len(seen) == 1 and seen[0] is not None and seen[0][r2] == "/Sub0/", seen


def test_no_sheet_use_is_unresolved_not_ambiguous(tools, tmp_path):
    root, sub = _project(tmp_path, tools, 1)
    tree = sheet_tree.walk(root)
    r = erc_sheets._resolve_one({"items": [{"uuid": "u"}]}, "/", "/x", {"u": {sub.resolve()}}, {}, {}, tree)
    assert r["status"] == "unresolved" and "used 0 times" not in r["note"]


def test_check_project_files_the_finding_under_the_sheet_file_that_holds_it(tools, tmp_path):
    root, _sub = _project(tmp_path, tools, 1)
    res = tools_check(root)
    by_file = {s["sheet"]: s["erc"]["violations"] for s in res["sheets"]}
    names = {f: sorted(v["items"][0]["description"] for v in vs if v["type"] == "lib_symbol_mismatch") for f, vs in by_file.items()}
    assert names["sub.kicad_sch"] == ["Symbol R2 [R]"], names
    assert names[root.name] == ["Symbol R1 [R]"], names
    moved = next(v for v in by_file["sub.kicad_sch"] if v["type"] == "lib_symbol_mismatch")
    assert moved["sheet_path"] == "/Sub0/" and moved["sheet_reported"] == "/" and moved["sheet_status"] == "remapped"
    assert res["erc_sheet_check"]["status"] == "ok"


def test_check_project_with_a_shared_sheet_uses_the_file_and_says_ambiguous(tools, tmp_path):
    root, _sub = _project(tmp_path, tools, 2)
    res = tools_check(root)
    by_file = {s["sheet"]: s["erc"]["violations"] for s in res["sheets"]}
    in_sub = [v for v in by_file["sub.kicad_sch"] if v["type"] == "lib_symbol_mismatch"]
    assert [v["sheet_status"] for v in in_sub] == ["ambiguous"] and in_sub[0]["sheet_path"] == "/"
    assert not [v for v in by_file[root.name] if v["type"] == "lib_symbol_mismatch" and v["items"][0]["description"] == "Symbol R2 [R]"]


def tools_check(root: Path) -> dict:
    mcp = MCPServer("t")
    schematic_toolset.build(mcp)
    fn = {t.name: t.fn for t in mcp._tool_manager.list_tools()}["check_project"]  # type: ignore[attr-defined]
    res = fn(str(root), checks=["erc"], detail=True)
    assert res["status"] == "ok", res
    return res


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


def test_unknown_and_missing_item_uuids_are_unresolved_and_keep_the_reported_sheet(tools, tmp_path):
    root, sub = _project(tmp_path, tools, 1)
    tree = sheet_tree.walk(root)
    res = erc_sheets.resolve(tree, _raw(tree, ("00000000-0000-0000-0000-00000000dead", 0), (None, 0)))
    statuses = [r["status"] for _s, _f, r in res["entries"]]
    assert statuses == ["unresolved", "unresolved"]
    assert all(r["sheet"] == "/" and r["file"] is None for _s, _f, r in res["entries"])
    assert res["counts"]["unresolved"] == 2


def test_a_finding_on_the_sheet_that_holds_its_item_is_left_alone(tools, tmp_path):
    root, sub = _project(tmp_path, tools, 1)
    tree = sheet_tree.walk(root)
    r2 = next(n.get_string(0) for n in tree.parsed[sub.resolve()].find_all("uuid") if n.get_string(0))
    root_uuid = next(c.get_string(0) for c in tree.parsed[root.resolve()].children if c.name == "uuid")
    res = erc_sheets.resolve(tree, _raw(tree, (root_uuid, 0)))
    assert [r for _s, _f, r in res["entries"]] == [None]
    assert r2  # the sub-sheet has uuids to find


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
