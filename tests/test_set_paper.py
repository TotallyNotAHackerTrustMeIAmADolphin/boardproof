"""set_paper (GitHub issue 197): the paper size of schematic sheets, batch, with a fit report.

Fixtures are built through the tools and ``write_layer`` on ``tmp_path`` copies; nothing here edits KiCad
text. The paper facts the tool rests on are measured here against kicad-cli 10 (the test names say which)
and recorded in docs/ARCHITECTURE.md.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import uuid as uuidlib
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from tests import _kicad_faults as faults
from boardproof import kicad_cli, sheet_extents, sheet_paper, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests._fixture_copy import copy_fixture
from boardproof import sheet_authoring
from boardproof import title_block

SExp = write_layer.SExp


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


def _tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _set(sch: Path, items, **kw):
    return _tools()["set_paper"](str(sch), items, **kw)


@pytest.fixture(scope="module")
def template(tmp_path_factory) -> Path:
    """A root with R1 and R2 joined by a labelled wire, a sub-sheet ``sensors.kicad_sch`` and one in a
    folder, ``sub/deep.kicad_sch``; everything lies in the top left 160 x 100 mm of an A4 page."""
    base = tmp_path_factory.mktemp("pp197")
    tools = _tools()
    made = project_toolset._project_create(str(base / "proj"), "demo")
    sch = Path(made["schematic_path"])
    assert tools["add_symbols"](str(sch), [
        {"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": "R1", "value": "10k"},
        {"lib_id": "Device:R", "x": 76.2, "y": 50.8, "ref": "R2", "value": "1k"}])["status"] == "ok"
    assert tools["add_wires"](str(sch), [
        {"p1": [50.8, 46.99], "p2": [50.8, 40.64], "route": "direct", "snap": False},
        {"p1": [50.8, 40.64], "p2": [76.2, 40.64], "route": "direct", "snap": False},
        {"p1": [76.2, 40.64], "p2": [76.2, 46.99], "route": "direct", "snap": False}])["status"] == "ok"
    assert tools["add_labels"](str(sch), [{"kind": "label", "x": 63.5, "y": 40.64, "text": "NETA", "snap": False}])["status"] == "ok"
    (sch.parent / "sub").mkdir()
    assert tools["create_sheets"](str(sch), [{"file": "sensors.kicad_sch"}, {"file": "sub/deep.kicad_sch"}])["status"] == "ok"
    pins = [{"name": "SER", "direction": "input"}]
    added = tools["add_sheet_symbols"](str(sch), [
        {"file": "sensors.kicad_sch", "name": "Sensors", "x": 101.6, "y": 30.48, "pins": pins},
        {"file": "sub/deep.kicad_sch", "name": "Deep", "x": 101.6, "y": 76.2, "pins": pins}])
    assert added["status"] == "ok", added
    return base / "proj"


@pytest.fixture
def proj(template, tmp_path) -> Path:
    dest = tmp_path / "proj"
    copy_fixture(template, dest)
    return dest


def _files(proj: Path) -> dict[str, Path]:
    return {"root": proj / "demo.kicad_sch", "sensors": proj / "sensors.kicad_sch", "deep": proj / "sub" / "deep.kicad_sch"}


def _snapshot(proj: Path) -> dict:
    return {str(p.relative_to(proj)): p.read_bytes() for p in proj.rglob("*") if p.is_file()}


def _raw_paper(sch: Path) -> str:
    """The raw (paper ..) token as it stands in the file text."""
    found = re.findall(r"^\t\(paper [^\n]*\)$", sch.read_text(encoding="utf-8"), re.M)
    assert len(found) == 1, found
    return found[0].strip()


def _svg_page(sch: Path, tmp_path: Path) -> tuple[float, float]:
    out = tmp_path / ("svg-" + uuidlib.uuid4().hex[:6])
    done = subprocess.run([str(kicad_cli.find_kicad_cli()), "sch", "export", "svg", "-o", str(out), str(sch)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    svg = next(f for f in out.glob("*.svg") if f.stem == sch.stem)
    m = re.search(r'<svg[^>]*?\bwidth="([0-9.]+)mm"[^>]*?\bheight="([0-9.]+)mm"', svg.read_text(encoding="utf-8")[:3000], re.S)
    return float(m.group(1)), float(m.group(2))


def _upgrade_ok(sch: Path, tmp_path: Path) -> bool:
    copy_ = tmp_path / ("up-" + uuidlib.uuid4().hex[:6] + ".kicad_sch")
    shutil.copy(sch, copy_)
    return subprocess.run([str(kicad_cli.find_kicad_cli()), "sch", "upgrade", "--force", str(copy_)], capture_output=True, text=True).returncode == 0


def _put_unloadable(sch: Path, parts: list) -> None:
    """A paper token KiCad cannot load. ``write_layer.save`` refuses to write such a sheet (its parse check), so the
    sanctioned fault helper writes it (tests/_kicad_faults.py)."""
    root = write_layer.load(sch)
    node = SExp.list("paper")
    for p in parts:
        node.children.append(write_layer.number(p) if isinstance(p, (int, float)) else (write_layer.symbol(p) if p in ("portrait", "landscape") else write_layer.string(p)))
    root.children[root.children.index(root.find_children("paper")[0])] = node
    faults.write_unchecked(root, sch)


# --------------------------------------------------------------------------- measured paper facts (kicad-cli 10.0.7)


def test_a_user_size_is_width_then_height_and_kicad_rounds_it_to_a_mil(proj, tmp_path):
    sch = _files(proj)["root"]
    result = _set(sch, [{"size": "User", "width": 300, "height": 200}])
    assert result["ok"] is True, result
    assert _raw_paper(sch) == '(paper "User" 300 200)'
    assert _svg_page(sch, tmp_path) == pytest.approx((300.0, 200.0), abs=0.05)
    assert result["sheets"][0]["page_mm_to"] == [300.0, 200.0]
    assert _set(sch, [{"size": "User", "width": 210.0071, "height": 229.9}])["ok"] is True
    assert _raw_paper(sch) == '(paper "User" 210.0071 229.9)'
    assert _svg_page(sch, tmp_path) == pytest.approx((210.0071, 229.9), abs=0.05)     # 209.98 x 229.8954: a mil of rounding


@pytest.mark.parametrize("parts", [["A4", "landscape"]])
def test_tokens_kicad_cannot_load_are_exit_3_and_the_tool_refuses_to_start_from_them(proj, tmp_path, parts):
    """Measured: each of these makes sch upgrade exit 3 (cannot load)."""
    sch = _files(proj)["root"]
    _put_unloadable(sch, parts)
    assert not _upgrade_ok(sch, tmp_path)
    before = _snapshot(proj)
    result = _set(sch, [{"size": "A3"}])
    assert result["ok"] is False and result["code"] == "paper_unusual", result
    assert _snapshot(proj) == before


def test_the_demo_sheets_of_kicad_use_exactly_these_forms():
    demos = Path(str(kicad_cli.find_kicad_cli())).parent.parent / "share" / "kicad" / "demos"
    if not demos.is_dir():
        pytest.skip("KiCad demos not installed")
    found = set()
    for sch in demos.rglob("*.kicad_sch"):
        found.update(re.findall(r"\(paper [^)]*\)", sch.read_text(encoding="utf-8", errors="replace")))
    assert '(paper "A4")' in found and '(paper "A3")' in found
    assert all(re.fullmatch(r'\(paper "(A[0-5]|[A-E]|USLetter|USLegal|USLedger)"( portrait)?\)|\(paper "User" [0-9.]+ [0-9.]+\)', f) for f in found), found


# --------------------------------------------------------------------------- the fit report


def test_an_object_that_cannot_be_measured_refuses_the_call(proj, monkeypatch):
    real = sheet_extents._measure
    monkeypatch.setattr(sheet_extents, "_measure", lambda root, node: (None, "none") if node.name == "junction" else real(root, node))
    sch = _files(proj)["root"]
    assert _tools()["add_junctions"](str(sch), [[60.96, 40.64]])["status"] == "ok"
    before = _snapshot(proj)
    result = _set(sch, [{"size": "A5"}], dry_run=True)
    assert result["ok"] is False and result["code"] == "object_not_classified" and result["total"] == 1 and result["objects"][0]["kind"] == "junction", result
    assert _snapshot(proj) == before
    assert _set(sch, [{"size": "A5"}])["code"] == "object_not_classified" and _snapshot(proj) == before


# --------------------------------------------------------------------------- refusals


@pytest.mark.parametrize("items", [
    [{"size": "User"}],
])
def test_a_bad_request_refuses_and_writes_nothing(proj, items):
    before = _snapshot(proj)
    result = _set(_files(proj)["root"], items)
    assert result["ok"] is False and result["code"] == "invalid_spec", result
    assert _snapshot(proj) == before


def test_one_bad_item_stops_the_whole_batch_before_any_sheet_is_written(proj):
    before = _snapshot(proj)
    result = _set(_files(proj)["root"], [{"size": "A3"}, {"sheet": "sensors.kicad_sch", "size": "A6"}])
    assert result["ok"] is False and result["code"] == "invalid_spec"
    assert _snapshot(proj) == before


def test_a_sheet_not_in_the_project_a_missing_file_and_a_non_boolean_dry_run_are_refused(proj, tmp_path):
    before = _snapshot(proj)
    assert _set(_files(proj)["root"], [{"sheet": "nope.kicad_sch", "size": "A3"}])["code"] == "sheet_not_in_project"
    assert _set(proj / "missing.kicad_sch", [{"size": "A3"}])["code"] == "file_not_found"
    assert _set(_files(proj)["root"], [{"size": "A3"}], dry_run="no")["code"] == "invalid_spec"
    pcb = proj / "demo.kicad_pcb"
    if pcb.exists():
        assert _set(_files(proj)["root"], [{"sheet": "demo.kicad_pcb", "size": "A3"}])["code"] == "sheet_not_in_project"
    assert _snapshot(proj) == before


# --------------------------------------------------------------------------- the self-checks (each fires on a broken write)


def test_a_corrupted_write_is_refused_and_leaves_the_sheet_alone(proj, monkeypatch):
    sch = _files(proj)["root"]
    real = write_layer.load
    before = _snapshot(proj)

    def corrupt(path):
        root = real(path)
        if ".tmp" in Path(path).name and Path(path).parent == sch.parent:
            root.children.pop()
        return root

    monkeypatch.setattr(write_layer, "load", corrupt)
    result = _set(sch, [{"size": "A3"}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and result.get("check") == "reload_equals_serialised", result
    monkeypatch.undo()
    assert _snapshot(proj) == before


def test_the_staged_check_fires_when_the_edit_touches_more_than_the_paper(proj, monkeypatch):
    sch = _files(proj)["root"]
    real = sheet_paper.apply_paper

    def greedy(root, spec, who):
        real(root, spec, who)
        symbol = next(c for c in root.children if not c.is_atom and c.name == "symbol")
        write_layer.set_string(symbol.find_children("property")[0], 1, "STRAY")

    monkeypatch.setattr(sheet_paper, "apply_paper", greedy)
    before = _snapshot(proj)
    result = _set(sch, [{"size": "A3"}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["check"] == "staged", result
    assert _snapshot(proj) == before


def test_the_staged_check_fires_when_the_paper_is_not_what_was_asked(proj, monkeypatch):
    sch = _files(proj)["root"]
    real = sheet_paper.apply_paper

    def other(root, spec, who):
        real(root, {**spec, "size": "A2" if spec["size"] == "A3" else "A3"}, who)

    monkeypatch.setattr(sheet_paper, "apply_paper", other)
    before = _snapshot(proj)
    result = _set(sch, [{"size": "A3"}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["check"] == "staged", result
    assert _snapshot(proj) == before


def test_the_page_check_fires_when_kicad_draws_another_page_than_asked(proj, monkeypatch):
    real = sheet_paper._svg_page_mm
    monkeypatch.setattr(sheet_paper, "_svg_page_mm", lambda d, stem: (real(d, stem)[0] + 5, real(d, stem)[1]))
    before = _snapshot(proj)
    result = _set(_files(proj)["root"], [{"size": "A3"}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["check"] == "page_follows_edit", result
    assert _snapshot(proj) == before


def test_the_staged_check_fires_when_only_the_token_differs_and_the_page_is_the_same(proj, monkeypatch):
    """USLetter and A are the same 279.4 x 215.9 mm page: the check on the token itself must see the difference."""
    sch = _files(proj)["root"]
    real = sheet_paper.apply_paper
    monkeypatch.setattr(sheet_paper, "apply_paper", lambda root, spec, who: real(root, {**spec, "size": "A"}, who))
    before = _snapshot(proj)
    result = _set(sch, [{"size": "USLetter"}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["check"] == "staged", result
    assert "the paper node is" in result["reason"]
    assert _snapshot(proj) == before


def test_the_page_check_fires_when_only_the_height_is_off(proj, monkeypatch):
    real = sheet_paper._svg_page_mm
    monkeypatch.setattr(sheet_paper, "_svg_page_mm", lambda d, stem: (real(d, stem)[0], real(d, stem)[1] + 5))
    result = _set(_files(proj)["root"], [{"size": "A3"}])
    assert result["ok"] is False and result["check"] == "page_follows_edit", result


def test_the_page_check_fires_when_the_page_cannot_be_read_back(proj, monkeypatch):
    monkeypatch.setattr(sheet_paper, "_svg_page_mm", lambda d, stem: None)
    result = _set(_files(proj)["root"], [{"size": "A3"}])
    assert result["ok"] is False and result["check"] == "page_follows_edit", result


def test_the_nets_check_fires_when_the_nets_differ_after_the_edit(proj, monkeypatch):
    real = title_block._read_netlist
    calls = {"n": 0}

    def drifting(root):
        nets, blocks = real(root)
        calls["n"] += 1
        return ({**nets, "EXTRA": frozenset({("R9", "1")})} if calls["n"] == 2 else nets), blocks

    monkeypatch.setattr(title_block, "_read_netlist", drifting)
    before = _snapshot(proj)
    result = _set(_files(proj)["root"], [{"size": "A3"}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["check"] == "netlist_unchanged", result
    assert _snapshot(proj) == before


def test_the_erc_check_fires_when_the_violation_counts_differ(proj, monkeypatch):
    from collections import Counter

    real = sheet_authoring.erc_census
    calls = {"n": 0}

    def drifting(root):
        calls["n"] += 1
        counts = Counter(real(root))
        if calls["n"] == 2:
            counts[("made_up", "error")] += 1
        return counts

    monkeypatch.setattr(sheet_authoring, "erc_census", drifting)
    before = _snapshot(proj)
    result = _set(_files(proj)["root"], [{"size": "A3"}])
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["check"] == "erc_unchanged", result
    assert _snapshot(proj) == before


def test_a_failed_reload_after_the_writes_restores_every_sheet(proj, monkeypatch):
    """The post-write comparison (every written file reads back as the staged tree) fires, and every sheet is put back."""
    files = _files(proj)
    real_load, real_save = write_layer.load, write_layer.save
    state = {"saves": 0}

    def save(root, path, **kw):
        out = real_save(root, path, **kw)
        if Path(path).parent == proj:       # the real files, not the scratch copies
            state["saves"] += 1
        return out

    def load(path):
        root = real_load(path)
        if state["saves"] == 2 and ".tmp" not in Path(path).name:      # both sheets are written; now a reload that differs
            root.children.pop()
        return root

    monkeypatch.setattr(write_layer, "save", save)
    monkeypatch.setattr(write_layer, "load", load)
    result = _set(files["root"], [{"size": "A3"}, {"sheet": "sensors.kicad_sch", "size": "A2"}])
    state["saves"] = 99
    monkeypatch.undo()
    assert result["ok"] is False and result["code"] == "write_not_verified" and result["check"] == "reload_equals_serialised", result
    assert _raw_paper(files["root"]) == '(paper "A4")' and _raw_paper(files["sensors"]) == '(paper "A4")'


def _description() -> str:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return next(t.description for t in mcp._tool_manager.list_tools() if t.name == "set_paper")  # type: ignore[attr-defined]


def test_the_tool_text_states_the_facts_the_tests_pin():
    description = _description()
    for needle in ("A5 A4 A3 A2 A1 A0", "USLetter USLegal USLedger", "User", "25.4 to 3048", "portrait", "(paper \"A4\" portrait)", "mil",
                   "outside_page", "dry_run", "at most 50", "not_measured", "object_not_classified", "paper_unusual", "invalid_spec",
                   "write_not_verified", "SVG", "netlist", "ERC", "file_open_in_kicad", "root_sch", "restored", "changed once", "anchor point only",
                   "warning", "never a refusal", "bezier curve counts by its control points"):
        assert needle in description, needle


# --------------------------------------------------------------------------- the tool text an LLM reads


def test_every_code_the_tool_text_names_exists_in_the_code():
    source = Path(sheet_paper.__file__).read_text(encoding="utf-8")
    for code in ("invalid_spec", "write_not_verified", "paper_unusual", "object_not_classified", "outside_page", "page_follows_edit", "netlist_unchanged", "erc_unchanged"):
        assert f'"{code}"' in source, code


def test_the_schematic_skill_names_set_paper_with_what_it_does_and_does_not_measure():
    repo = Path(__file__).resolve().parent.parent
    skill = " ".join((repo / ".claude" / "skills" / "kicad-schematic" / "SKILL.md").read_text(encoding="utf-8").split())
    for phrase in ("use `set_paper`", "`dry_run` first", "outside the NEW page", "`outside_page`, a warning", "at most 50",
                   "`not_measured`", "not the extent of text", "moves nothing"):
        assert phrase in skill, phrase
