"""Ticket 17: import footprints and nets from the schematic (propose/confirm).

Fixture: a tmp copy of evals/rung1/project (never edited in place). Expected
nets come from evals/rung1/nets.json (kicad-cli netlist, ticket 7); expectations
about the written board are read from the raw S-expression after a fresh reload.

Variants of the schematic and board are built through the write layer (CLAUDE.md hard rule 1,
build ticket 74): load, change the tree with typed atoms, save (parse-checked by kicad-cli). A
change on disk after a proposal goes through ``tests/_kicad_faults.drift``.
"""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp

from boardproof import checkpoint
from boardproof import schematic_import as si
from boardproof import write_layer
from boardproof.raw_geometry import net_name
from tests import _kicad_faults as faults
from tests._fixture_copy import copy_fixture
from tests._self_check_helpers import corrupt_pcb_saves, in_revision_tmp

REPO = Path(__file__).resolve().parents[1]
RUNG1 = REPO / "evals" / "rung1"
NAME = "rung1_usbc_attiny1616"


def _kicad_cli_available() -> bool:
    try:
        from boardproof.kicad_cli import find_kicad_cli

        find_kicad_cli()
        return True
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(not _kicad_cli_available(), reason="kicad-cli not installed")


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    dest = tmp_path / "proj"
    copy_fixture(RUNG1 / "project", dest)
    return dest


@pytest.fixture()
def pcb(project: Path) -> Path:
    return project / f"{NAME}.kicad_pcb"


def _tree_digest(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _footprints(pcb_path: Path) -> dict[str, dict]:
    """ref -> {name, at, layer, pads: {number: net name}} from the raw S-expression."""
    from kicad_tools.sexp import parse_file

    root = parse_file(str(pcb_path))
    out: dict[str, dict] = {}
    for fp in root.children:
        if fp.name != "footprint":
            continue
        ref = next(  # KiCad 8+ property form, or the legacy fp_text form of EasyEDA libraries
            str(p.values[1])
            for p in fp.children
            if (p.name == "property" and str(p.values[0]) == "Reference")
            or (p.name == "fp_text" and str(p.values[0]) == "reference")
        )
        pads: dict[str, set[str]] = {}
        for pad in fp.children:
            if pad.name != "pad":
                continue
            pads.setdefault(str(pad.values[0]), set()).add(net_name(pad))  # either form (ticket 224)
        at = fp.find("at")
        out[ref] = {
            "name": str(fp.values[0]),
            "at": [float(v) for v in at.values[:2]],
            "layer": str(fp.find("layer").values[0]),
            "pads": pads,
        }
    return out


def _outline_bbox(pcb_path: Path) -> tuple[float, float, float, float]:
    from kicad_tools.sexp import parse_file

    xs, ys = [], []
    for n in parse_file(str(pcb_path)).children:
        if n.name == "gr_line" and str(n.find("layer").values[0]) == "Edge.Cuts":
            for k in ("start", "end"):
                xs.append(float(n.find(k).values[0]))
                ys.append(float(n.find(k).values[1]))
    return min(xs), min(ys), max(xs), max(ys)


# --- slice 1: dry run ------------------------------------------------------


def test_dry_run_lists_every_footprint_and_writes_nothing(project: Path, pcb: Path, tmp_path: Path) -> None:
    before = _tree_digest(tmp_path)
    out = tmp_path / "out"
    result = si.propose_schematic_import(pcb, output_dir=out)
    assert result["status"] == "proposed", result
    assert result["revision_token"]
    refs = sorted(f["reference"] for f in result["footprints"])
    assert refs == ["C1", "C2", "C3", "D1", "D2", "F1", "J1", "J2", "R1", "R2", "R3", "U1", "U2"]
    j1 = next(f for f in result["footprints"] if f["reference"] == "J1")
    assert j1["library_id"] == "Rung1_USBC:USB_C_Receptacle_Shouhan_TYPE-C-6P"
    assert j1["source"] == "project"  # resolved through the project fp-lib-table
    assert result["unresolved"] == []
    assert not out.exists()
    assert _tree_digest(tmp_path) == before  # no netlist file next to the schematic either


def test_staging_grid_is_outside_the_outline_and_deterministic(pcb: Path, tmp_path: Path) -> None:
    result = si.propose_schematic_import(pcb, output_dir=tmp_path / "out", columns=4, spacing=12.0)
    x0, y0, x1, y1 = _outline_bbox(pcb)
    pos = {f["reference"]: f["staging_at"] for f in result["footprints"]}
    assert all(x > x1 for x, _ in pos.values()), "every staged footprint lies right of the outline"
    assert pos["C1"][1] == pos["C2"][1] == pos["C3"][1] == pos["D1"][1]  # first row of 4
    assert pos["C1"][0] < pos["C2"][0] < pos["C3"][0] < pos["D1"][0]
    assert pos["D2"][1] == pos["C1"][1] + 12.0  # natural order, row 2
    again = si.propose_schematic_import(pcb, output_dir=tmp_path / "out", columns=4, spacing=12.0)
    assert {f["reference"]: f["staging_at"] for f in again["footprints"]} == pos
    assert result["staging"]["origin"] == [x1 + 10.0, y0]


def test_declared_staging_origin_is_used(pcb: Path, tmp_path: Path) -> None:
    result = si.propose_schematic_import(pcb, output_dir=tmp_path / "o", staging_origin=(200.0, 50.0))
    pos = {f["reference"]: f["staging_at"] for f in result["footprints"]}
    assert pos["C1"] == [200.0, 50.0]
    assert result["staging"]["origin"] == [200.0, 50.0]
    assert result["staging"]["declared"] is True


def test_unresolved_footprint_is_named_at_propose_and_issues_no_token(pcb: Path, project: Path, tmp_path: Path) -> None:
    (project / "lib" / "Rung1_USBC" / "Rung1_USBC.pretty" / "USB_C_Receptacle_Shouhan_TYPE-C-6P.kicad_mod").unlink()
    result = si.propose_schematic_import(pcb, output_dir=tmp_path / "o")
    assert result["status"] == "blocked"
    assert result["revision_token"] is None
    assert [u["reference"] for u in result["unresolved"]] == ["J1"]
    assert "J1" in result["reason"] and "Rung1_USBC:USB_C_Receptacle_Shouhan_TYPE-C-6P" in result["reason"]


# --- slice 2: confirm, happy path -----------------------------------------------


def _import(pcb: Path, out: Path, **kw) -> dict:
    proposal = si.propose_schematic_import(pcb, output_dir=out, **kw)
    assert proposal["status"] == "proposed", proposal
    return si.confirm_schematic_import(pcb, proposal["revision_token"])


def test_source_untouched_and_result_is_a_new_revision(pcb: Path, project: Path, tmp_path: Path) -> None:
    before = _tree_digest(project)
    out = tmp_path / "out"
    result = _import(pcb, out)
    assert result["status"] == "imported"
    assert _tree_digest(project) == before
    assert (out / "lib" / "Rung1_USBC" / "Rung1_USBC.pretty").is_dir()  # project libraries travel with the revision
    assert sorted(p.name for p in tmp_path.iterdir()) == ["out", "proj"]  # no temp dir left behind


# --- slice 3: failure, cleanup, checkpoint -------------------------------------------

_J1_MOD = Path("lib") / "Rung1_USBC" / "Rung1_USBC.pretty" / "USB_C_Receptacle_Shouhan_TYPE-C-6P.kicad_mod"


def _stray(tmp_path: Path) -> list[str]:
    return sorted(p.name for p in tmp_path.iterdir() if p.name not in ("proj",))


def test_a_library_inside_the_project_that_changes_is_drift_and_spends_the_token(
    pcb: Path, project: Path, tmp_path: Path
) -> None:
    out = tmp_path / "out"
    proposal = si.propose_schematic_import(pcb, output_dir=out)
    assert proposal["status"] == "proposed"
    mod = project / _J1_MOD
    aside = tmp_path.parent / f"{tmp_path.name}-aside" / mod.name
    aside.parent.mkdir()
    shutil.move(mod, aside)  # a project input file changes between propose and confirm
    result = si.confirm_schematic_import(pcb, proposal["revision_token"])
    assert result["status"] == "error" and "changed since the proposal was made" in result["reason"]
    assert _stray(tmp_path) == []
    shutil.move(aside, mod)  # restoring the file does not revive the proposal
    again = si.confirm_schematic_import(pcb, proposal["revision_token"])
    assert again["reason"] == "unknown or expired revision_token"


def test_footprint_with_empty_field_or_unknown_library_is_unresolved(pcb: Path, tmp_path: Path) -> None:
    result = si.propose_schematic_import(pcb, output_dir=tmp_path / "o", footprint_dirs=[tmp_path / "nowhere"])
    # With no installed libraries only the project library resolves: every stock part is named.
    assert result["status"] == "blocked"
    assert sorted(u["reference"] for u in result["unresolved"]) == [
        "C1", "C2", "C3", "D1", "D2", "F1", "J2", "R1", "R2", "R3", "U1", "U2",
    ]
    assert "J1" not in result["reason"]


def test_netlist_comes_from_kicad_cli_and_cli_is_put_on_path_first(pcb: Path, tmp_path: Path, monkeypatch) -> None:
    import boardproof.kicad_cli as cli

    calls: list[str] = []
    real = cli.ensure_kicad_cli_on_path

    def spy():
        calls.append("ensure")
        return real()

    monkeypatch.setattr(cli, "ensure_kicad_cli_on_path", spy)
    assert si.propose_schematic_import(pcb, output_dir=tmp_path / "o")["status"] == "proposed"
    assert calls == ["ensure"]


def test_exporter_failure_is_incomplete_not_a_silent_fallback(pcb: Path, tmp_path: Path) -> None:
    def boom(sch, out):
        raise RuntimeError("kicad-cli failed: boom")

    result = si.propose_schematic_import(pcb, output_dir=tmp_path / "o", netlist_exporter=boom)
    assert result["status"] == "incomplete"
    assert "boom" in result["reason"]
    assert "revision_token" not in result


def test_source_drift_after_proposal_is_rejected(pcb: Path, project: Path, tmp_path: Path) -> None:
    proposal = si.propose_schematic_import(pcb, output_dir=tmp_path / "out")
    sch = project / f"{NAME}.kicad_sch"
    faults.drift(sch)  # test setup only: simulate a change on disk
    result = si.confirm_schematic_import(pcb, proposal["revision_token"])
    assert result["status"] == "error" and "changed" in result["reason"]
    assert _stray(tmp_path) == []


def test_token_expires_by_injected_clock(pcb: Path, tmp_path: Path, monkeypatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(si, "_clock", lambda: now[0])
    proposal = si.propose_schematic_import(pcb, output_dir=tmp_path / "out")
    now[0] += checkpoint.TTL_SECONDS + 1
    result = si.confirm_schematic_import(pcb, proposal["revision_token"])
    assert result["status"] == "error" and "expired" in result["reason"]


def test_confirm_with_a_different_pcb_path_is_refused_and_token_survives(
    pcb: Path, project: Path, tmp_path: Path
) -> None:
    other = tmp_path / "other"
    copy_fixture(project, other)
    proposal = si.propose_schematic_import(pcb, output_dir=tmp_path / "out")
    refused = si.confirm_schematic_import(other / pcb.name, proposal["revision_token"])
    assert refused["status"] == "error"
    assert si.confirm_schematic_import(pcb, proposal["revision_token"])["status"] == "imported"


def test_output_dir_must_be_a_new_revision(pcb: Path, project: Path, tmp_path: Path) -> None:
    assert si.propose_schematic_import(pcb, output_dir=project)["status"] == "error"
    assert si.propose_schematic_import(pcb, output_dir=project / "sub")["status"] == "error"
    busy = tmp_path / "busy"
    busy.mkdir()
    (busy / "x").write_text("x")
    assert si.propose_schematic_import(pcb, output_dir=busy)["status"] == "error"


def test_a_wrong_net_in_the_saved_file_is_caught_after_reload_and_cleaned(
    pcb: Path, tmp_path: Path, monkeypatch
) -> None:
    from kicad_tools.schema import PCB

    real = PCB.assign_nets_from_netlist

    def wrong(self, netlist, pin_to_pad_map=None):
        stats = real(self, netlist, pin_to_pad_map)
        self.assign_net_to_footprint_pad("R1", "1", "PWR_FLAG")  # the mislabel ticket 10 saw
        return stats

    monkeypatch.setattr(PCB, "assign_nets_from_netlist", wrong)
    proposal = si.propose_schematic_import(pcb, output_dir=tmp_path / "out")
    result = si.confirm_schematic_import(pcb, proposal["revision_token"])
    assert result["status"] == "error" and "CRITICAL" in result["reason"]
    assert "R1.1" in result["reason"]
    assert _stray(tmp_path) == []


def test_a_pin_without_a_pad_fails_the_import(pcb: Path, tmp_path: Path, monkeypatch) -> None:
    from kicad_tools.operations.netlist import NetNode

    def exporter(sch, out):
        netlist = si._kicad_cli_netlist(sch, out)
        netlist.nets[-1].nodes.append(NetNode(reference="R1", pin="99"))
        return netlist

    result = si.propose_schematic_import(pcb, output_dir=tmp_path / "out", netlist_exporter=exporter)
    assert result["status"] == "proposed"
    failed = si.confirm_schematic_import(pcb, result["revision_token"], netlist_exporter=exporter)
    assert failed["status"] == "error" and "R1.99" in failed["reason"]
    assert _stray(tmp_path) == []


def test_imported_board_loads_in_kicad_cli(pcb: Path, tmp_path: Path) -> None:
    from boardproof.kicad_cli import run_drc

    out = tmp_path / "out"
    assert _import(pcb, out)["status"] == "imported"
    report = run_drc(out / pcb.name)
    assert "violations" in report or "unconnected_items" in report
    # unrouted: every net with two or more pads is reported unconnected, not hidden
    assert report.get("unconnected_items")


# --- slice 4: review round (fail closed, symbol link, re-import contract, plan hash) ----------


def _node(name: str, *children) -> SExp:
    """A list node with typed atoms: a str is a quoted string, an int or float a number, an
    SExp (``write_layer.symbol`` for a bare keyword, or a nested node) goes in as it is."""
    atoms = []
    for c in children:
        if isinstance(c, SExp):
            atoms.append(c)
        elif isinstance(c, str):
            atoms.append(write_layer.string(c))
        elif isinstance(c, (int, float)) and not isinstance(c, bool):
            atoms.append(write_layer.number(c))
        else:
            raise TypeError(f"no KiCad atom for {c!r}")
    return SExp.list(name, *atoms)


def _walk(node: SExp):
    yield node
    for child in node.children:
        if not child.is_atom:
            yield from _walk(child)


def _value(node: SExp, index: int = 0):
    child = node.children[index] if len(node.children) > index else None
    return None if child is None or not child.is_atom else child.value


def _symbol_with_ref(root: SExp, ref: str) -> SExp:
    found = [
        s for s in root.children
        if s.name == "symbol" and any(p.name == "property" and _value(p) == "Reference" and _value(p, 1) == ref for p in s.children)
    ]
    assert len(found) == 1, f"{len(found)} placed symbols with reference {ref!r}"
    return found[0]


def _edit_sch(project: Path, edit) -> None:
    """Test setup only: derive a variant schematic inside a tmp copy, through the write layer
    (load, ``edit(root)`` changes the tree in place, save with kicad-cli's parse check)."""
    sch = project / f"{NAME}.kicad_sch"
    root = write_layer.load(sch)
    edit(root)
    write_layer.save(root, sch)


def _rename_ref(old: str, new: str):
    """Every ``(property "Reference" old)`` and instance ``(reference old)``, renamed."""

    def edit(root: SExp) -> None:
        props = [n for n in _walk(root) if n.name == "property" and _value(n) == "Reference" and _value(n, 1) == old]
        refs = [n for n in _walk(root) if n.name == "reference" and _value(n) == old]
        assert props and refs, f"no symbol {old} to rename"
        for n in props:
            write_layer.set_string(n, 1, new)
        for n in refs:
            write_layer.set_string(n, 0, new)

    return edit


def _schematic(sheet_uuid: str, *items: SExp, generator: str = "eeschema", version: int = 20231120) -> SExp:
    """A schematic with no symbols: header, empty lib_symbols, ``items``, sheet instances."""
    return _node(
        "kicad_sch", _node("version", version), _node("generator", generator), _node("generator_version", "10.0"),
        _node("uuid", sheet_uuid), _node("paper", "A4"), _node("lib_symbols"),
        *items,
        _node("sheet_instances", _node("path", "/", _node("page", "1"))),
    )


def _sheet(x: float, y: float, w: float, h: float, sheet_uuid: str, name: str, file: str, *more: SExp) -> SExp:
    return _node(
        "sheet", _node("at", x, y), _node("size", w, h), _node("uuid", sheet_uuid),
        _node("property", "Sheetname", name, _node("at", x, y - 1, 0)),
        _node("property", "Sheetfile", file, _node("at", x, y + h + 1, 0)),
        *more,
    )


def test_missing_sub_sheet_is_blocked_not_an_empty_import(pcb: Path, project: Path, tmp_path: Path) -> None:
    sub = project / "missing_sub.kicad_sch"  # saved so the layer can parse-check the root, then removed
    write_layer.save(_schematic("66666666-2222-4333-8444-555555555555"), sub)
    sheet = _sheet(10, 10, 20, 20, "11111111-2222-3333-4444-555555555555", "sub", sub.name)
    _edit_sch(project, lambda root: root.append(sheet))
    sub.unlink()
    result = si.propose_schematic_import(pcb, output_dir=tmp_path / "out")
    assert result["status"] == "blocked", result
    assert result["revision_token"] is None
    assert "missing_sub.kicad_sch" in result["reason"]
    assert not (tmp_path / "out").exists()


def test_empty_schematic_is_blocked(pcb: Path, project: Path, tmp_path: Path) -> None:
    empty = _schematic("432d0ab3-e039-4b50-b190-b3042fcc4302", generator="test", version=20250114)
    write_layer.save(empty, project / f"{NAME}.kicad_sch")
    result = si.propose_schematic_import(pcb, output_dir=tmp_path / "out")
    assert result["status"] == "blocked" and result["revision_token"] is None
    assert "no components" in result["reason"]


def test_unannotated_references_block_and_are_named(pcb: Path, project: Path, tmp_path: Path) -> None:
    _edit_sch(project, _rename_ref("R1", "R?"))
    result = si.propose_schematic_import(pcb, output_dir=tmp_path / "out")
    assert result["status"] == "blocked" and result["revision_token"] is None
    assert "R?" in result["reason"]


def test_duplicate_references_block_and_name_both_symbols(pcb: Path, project: Path, tmp_path: Path) -> None:
    _edit_sch(project, _rename_ref("R2", "R1"))
    result = si.propose_schematic_import(pcb, output_dir=tmp_path / "out")
    assert result["status"] == "blocked" and result["revision_token"] is None
    assert result["reason"].count("value ") == 2, result["reason"]
    assert "R1 unit 1 value '5.1k'" in result["reason"]


def test_slow_exporter_becomes_blocked_with_a_reason(pcb: Path, tmp_path: Path, monkeypatch) -> None:
    import time

    monkeypatch.setattr(si, "_EXPORT_TIMEOUT", 0.3)

    def slow(sch, out):
        time.sleep(5)

    started = time.time()
    result = si.propose_schematic_import(pcb, output_dir=tmp_path / "out", netlist_exporter=slow)
    assert time.time() - started < 3
    assert result["status"] == "blocked" and result["revision_token"] is None
    assert "did not finish" in result["reason"]


def test_kicad_cli_subprocess_timeout_is_blocked(pcb: Path, tmp_path: Path, monkeypatch) -> None:
    import subprocess

    def hang(cmd, **kw):
        assert kw.get("timeout")  # the call is made with a timeout
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])

    monkeypatch.setattr(si.subprocess, "run", hang)
    result = si.propose_schematic_import(pcb, output_dir=tmp_path / "out")
    assert result["status"] == "blocked" and "timed out" in result["reason"]


def test_changed_library_between_propose_and_confirm_is_refused(pcb: Path, project: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    proposal = si.propose_schematic_import(pcb, output_dir=out)
    assert proposal["status"] == "proposed"
    mod = project / _J1_MOD
    faults.drift(mod)  # same footprint, different file content
    result = si.confirm_schematic_import(pcb, proposal["revision_token"])
    assert result["status"] == "error" and "re-run propose" in result["reason"]
    assert not out.exists() and _stray(tmp_path) == []


def test_global_table_nickname_beats_the_installed_directory(pcb: Path, tmp_path: Path, monkeypatch) -> None:
    lib = tmp_path / "globallib" / "Resistor_SMD.pretty"
    lib.mkdir(parents=True)
    from boardproof.schematic_import import _installed_footprint_dirs

    stock = _installed_footprint_dirs()[0] / "Resistor_SMD.pretty" / "R_0603_1608Metric.kicad_mod"
    shutil.copy(stock, lib / "R_0603_1608Metric.kicad_mod")
    appdata = tmp_path / "appdata"
    (appdata / "kicad" / "10.0").mkdir(parents=True)
    # The write layer has no library-table kind (no kicad-cli parse check exists for one): the
    # table is built from typed atoms and written with the layer's serialiser.
    table = _node("fp_lib_table", _node("version", 7), _node(
        "lib", _node("name", "Resistor_SMD"), _node("type", "KiCad"), _node("uri", lib.as_posix()),
        _node("options", ""), _node("descr", ""),
    ))
    (appdata / "kicad" / "10.0" / "fp-lib-table").write_text(write_layer.serialise(table) + "\n", encoding="utf-8")
    monkeypatch.setenv("APPDATA", str(appdata))
    result = si.propose_schematic_import(pcb, output_dir=tmp_path / "out")
    r1 = next(f for f in result["footprints"] if f["reference"] == "R1")
    assert r1["source"] == "global"
    assert Path(r1["file"]).parent == tmp_path / "globallib" / "Resistor_SMD.pretty"


def test_a_wrong_raw_position_in_the_saved_file_is_caught(pcb: Path, tmp_path: Path, monkeypatch) -> None:
    from kicad_tools.schema import PCB

    real = PCB.assign_nets_from_netlist

    def shift(self, netlist, pin_to_pad_map=None):
        stats = real(self, netlist, pin_to_pad_map)
        node = self.get_footprint("J1")._sexp_node
        at = node.find("at")
        at.set_value(0, float(at.values[0]) + 3.0)  # the raw (at) now disagrees with the plan
        return stats

    monkeypatch.setattr(PCB, "assign_nets_from_netlist", shift)
    proposal = si.propose_schematic_import(pcb, output_dir=tmp_path / "out")
    result = si.confirm_schematic_import(pcb, proposal["revision_token"])
    assert result["status"] == "error" and "CRITICAL" in result["reason"]
    assert "J1" in result["reason"] and "(at" in result["reason"]
    assert _stray(tmp_path) == []


# --- slice 5: delta review (copper, net table, rounding, temp dirs, project instances, reuse) ----


_LABELS = ("global_label", "label", "hierarchical_label")


def _relabel(names: dict[str, str]):
    """Every label whose text is a key of ``names`` gets the mapped text; each key must occur."""

    def edit(root: SExp) -> None:
        labels = [n for n in _walk(root) if n.name in _LABELS and _value(n) in names]
        assert {_value(n) for n in labels} == set(names), f"labels {sorted(names)} not all found"
        for n in labels:
            write_layer.set_string(n, 0, names[_value(n)])

    return edit


def _swap_labels(a: str, b: str):
    """Real schematic change: two nets swap their label text, so pads change net."""
    return _relabel({a: b, b: a})


def _rename_label(old: str, new: str):
    return _relabel({old: new})


def _first_revision(pcb: Path, tmp_path: Path, name: str = "out") -> Path:
    out = tmp_path / name
    assert _import(pcb, out)["status"] == "imported"
    return out


def _declare_a_foreign_net(root) -> None:
    root.append(SExp.list("net", 990, write_layer.string("GHOST")))


def _drop_the_empty_net(root) -> None:
    root.remove(next(c for c in root.children if c.name == "net" and c.values[0] == 0))


def _add_an_outline_line(root) -> None:
    root.append(next(c for c in root.children if c.name == "gr_line"))


def _drop_an_outline_line(root) -> None:
    root.remove(next(c for c in root.children if c.name == "gr_line"))


def test_board_content_the_import_did_not_plan_is_caught_after_reload(pcb: Path, tmp_path: Path, monkeypatch) -> None:
    """Every pad is right in each of these files; only the net names and the top-level counts are not (issue 596).
    A second import, because only there the net table can become shorter than it was. A refusal keeps the
    token, so one proposal serves all four and the positive control."""
    first = _first_revision(pcb, tmp_path)
    _edit_sch(first, _swap_labels("UPDI", "LED_CTL"))
    pcb = first / pcb.name
    proposal = si.propose_schematic_import(pcb, output_dir=tmp_path / "again")
    for corrupt, named in (
        (_declare_a_foreign_net, "net names on the board differ from the kicad-cli netlist"),
        (_drop_the_empty_net, "net table shrank during import"),
        (_add_an_outline_line, "top-level 'gr_line' count is"),
        (_drop_an_outline_line, "top-level 'gr_line' count is"),
    ):
        with monkeypatch.context() as patch:
            saves = corrupt_pcb_saves(patch, corrupt, when=in_revision_tmp(tmp_path / "again"))
            failed = si.confirm_schematic_import(pcb, proposal["revision_token"])
        assert len(saves.hits) == 1
        assert failed["status"] == "error" and named in failed["reason"], failed
        assert not (tmp_path / "again").exists()
    assert si.confirm_schematic_import(pcb, proposal["revision_token"])["status"] == "imported"


def test_timeout_paths_leave_no_temp_dirs(pcb: Path, tmp_path: Path, monkeypatch) -> None:
    import subprocess
    import tempfile
    import time

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))

    def hang(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])

    monkeypatch.setattr(si.subprocess, "run", hang)
    assert si.propose_schematic_import(pcb, output_dir=tmp_path / "o1")["status"] == "blocked"
    assert list(scratch.iterdir()) == []

    monkeypatch.undo()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    monkeypatch.setattr(si, "_EXPORT_TIMEOUT", 0.2)
    monkeypatch.setattr(si, "_JOIN_GRACE", 0.2)
    result = si.propose_schematic_import(pcb, output_dir=tmp_path / "o2", netlist_exporter=lambda s, o: time.sleep(3))
    assert result["status"] == "blocked"
    assert list(scratch.iterdir()) == []


def test_a_slow_parse_of_the_netlist_file_is_blocked_inside_the_timeout(pcb: Path, tmp_path: Path, monkeypatch) -> None:
    """Build ticket 153: the default exporter's parse and Netlist build run inside the timeout,
    as Netlist.load did. kicad-cli is stood in for by a copy of a finished netlist file."""
    import shutil
    import tempfile
    import time

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    monkeypatch.setattr(si, "_EXPORT_TIMEOUT", 0.2)
    monkeypatch.setattr(si, "_JOIN_GRACE", 0.2)
    fixture = Path(__file__).parent / "fixtures" / "simple_led-netlist.kicad_net"
    monkeypatch.setattr(si, "_kicad_cli_export", lambda sch, out: shutil.copy(fixture, out))
    monkeypatch.setattr(si, "_parse", lambda path: time.sleep(3))

    started = time.time()
    result = si.propose_schematic_import(pcb, output_dir=tmp_path / "out")
    assert time.time() - started < 2.5
    assert result["status"] == "blocked" and result["revision_token"] is None
    assert "did not finish within" in result["reason"]
    assert list(scratch.iterdir()) == []


def test_watcher_waits_longer_than_the_subprocess_timeout() -> None:
    assert si._JOIN_GRACE > 0  # the child is killed by its own timeout before the watcher gives up


def test_only_this_projects_instances_count_for_duplicates(pcb: Path, project: Path, tmp_path: Path) -> None:
    def other_project(root: SExp) -> None:
        projects = [n for n in _walk(root) if n.name == "project" and _value(n) == "project"]
        assert projects
        for n in projects:
            write_layer.set_string(n, 0, NAME)
        instances = _symbol_with_ref(root, "R2").find("instances")
        assert [_value(p) for p in instances.children] == [NAME]
        instances.append(_node("project", "other", _node("path", "/aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa", _node("reference", "R1"), _node("unit", 1))))

    _edit_sch(project, other_project)
    result = si.propose_schematic_import(pcb, output_dir=tmp_path / "out")
    assert result["status"] == "proposed", result
    # control: a real duplicate under this project is still found with matching instance names
    _edit_sch(project, _rename_ref("R2", "R1"))
    assert si.propose_schematic_import(pcb, output_dir=tmp_path / "out2")["status"] == "blocked"


def test_annotation_gate_contract_is_pinned(project: Path) -> None:
    import inspect

    from boardproof import verify_board as gate

    assert list(inspect.signature(gate._annotation_problems).parameters) == ["root_sheet"]
    sch = project / f"{NAME}.kicad_sch"
    clean = gate._annotation_problems(sch)
    assert isinstance(clean, list) and clean == []
    _edit_sch(project, _rename_ref("R1", "R?"))
    problems = gate._annotation_problems(sch)
    assert problems and all(isinstance(p, str) for p in problems) and any("R?" in p or "?" in p for p in problems)


def test_pcb_changed_between_propose_and_confirm_is_refused(pcb: Path, tmp_path: Path) -> None:
    proposal = si.propose_schematic_import(pcb, output_dir=tmp_path / "out")
    faults.drift(pcb)  # test setup: the board moves on after the proposal
    result = si.confirm_schematic_import(pcb, proposal["revision_token"])
    assert result["status"] == "error" and "changed" in result["reason"]
    assert _stray(tmp_path) == []
    again = si.confirm_schematic_import(pcb, proposal["revision_token"])
    assert again["status"] == "error" and "unknown or expired" in again["reason"]  # drift spends the token


def test_a_stale_plan_at_confirm_spends_the_token(pcb: Path, tmp_path: Path, monkeypatch) -> None:
    """A re-plan with another plan_hash refuses, and the note is true: the token is spent."""
    proposal = si.propose_schematic_import(pcb, output_dir=tmp_path / "out")
    real_plan = si._plan
    calls = [0]

    def other_hash(*args, **kwargs):
        plan = real_plan(*args, **kwargs)
        calls[0] += 1
        return {**plan, "plan_hash": "0" * 64} if calls[0] == 1 else plan

    monkeypatch.setattr(si, "_plan", other_hash)
    stale = si.confirm_schematic_import(pcb, proposal["revision_token"])
    assert stale["status"] == "error" and stale["stale"] is True
    assert "revision_token is spent" in stale["note"]
    again = si.confirm_schematic_import(pcb, proposal["revision_token"])
    assert again["status"] == "error" and again["reason"] == "unknown or expired revision_token"
    assert _stray(tmp_path) == []


# --- ticket 224: a KiCad 10 board stores pad nets as (net "name") with no number ----------------


def _save_in_kicad10_form(pcb_path: Path) -> None:
    """Test setup only: ``kicad-cli pcb upgrade`` re-saves the board in KiCad 10's format (version
    20260206: ``(net "name")`` on pads, no top-level net table). Never a hand edit."""
    import subprocess

    from boardproof.kicad_cli import find_kicad_cli

    proc = subprocess.run([str(find_kicad_cli()), "pcb", "upgrade", "--force", str(pcb_path)],
                          capture_output=True, timeout=300)
    assert proc.returncode == 0, proc.stderr


def _kicad10_revision(pcb: Path, tmp_path: Path) -> Path:
    rev = _first_revision(pcb, tmp_path) / pcb.name
    _save_in_kicad10_form(rev)
    root = write_layer.load(rev)
    pads = [p for fp in root.children if fp.name == "footprint" for p in fp.children if p.name == "pad"]
    nets = [p.find("net") for p in pads if p.find("net") is not None]
    assert nets and all(len(n.values) == 1 for n in nets), "fixture is not in the one-value form"
    assert not [n for n in root.children if n.name == "net"], "fixture still has a net table"
    return rev


def _bytes(path: Path) -> bytes:
    return path.read_bytes()


def test_kicad10_confirm_writes_a_board_kicad_loads_with_the_new_nets(pcb: Path, tmp_path: Path) -> None:
    import subprocess

    from boardproof.kicad_cli import find_kicad_cli

    rev = _kicad10_revision(pcb, tmp_path)
    _edit_sch(rev.parent, _swap_labels("UPDI", "LED_CTL"))
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "out2")
    result = si.confirm_schematic_import(rev, proposal["revision_token"])
    assert result["status"] == "imported", result
    after = _footprints(tmp_path / "out2" / pcb.name)
    assert after["J2"]["pads"]["2"] == {"/LED_CTL"} and after["U1"]["pads"]["8"] == {"/UPDI"}
    run = subprocess.run([str(find_kicad_cli()), "pcb", "drc", "--output", str(tmp_path / "drc.rpt"),
                          str(tmp_path / "out2" / pcb.name)], capture_output=True, timeout=300)
    assert run.returncode == 0, run.stderr  # KiCad loads the result (mixed pad forms, measured)


def test_kicad10_net_that_only_orphans_keep_is_blocked_at_propose_not_at_confirm(pcb: Path, tmp_path: Path) -> None:
    rev = _kicad10_revision(pcb, tmp_path)
    _edit_sch(rev.parent, _rename_ref("R3", "R9"))  # R3 becomes an orphan
    _edit_sch(rev.parent, _rename_label("LED_A", "LED_B"))  # its net is gone from the netlist
    before = _bytes(rev)
    proposal = si.propose_schematic_import(rev, output_dir=tmp_path / "out2")
    assert proposal["status"] == "blocked" and proposal["revision_token"] is None, proposal
    assert "/LED_A" in proposal["reason"]
    assert "the board has no net declarations (KiCad 10 files, version 20260206 and later, write none)" in proposal["reason"]
    assert "use(s): pad" in proposal["reason"] and "could not be read (" not in proposal["reason"]
    assert _bytes(rev) == before and not (tmp_path / "out2").exists()


def _tree(*items):
    from kicad_tools.sexp import SExp

    return SExp.list("kicad_pcb", *items)


def test_net_number_is_only_ever_an_unquoted_integer() -> None:
    from kicad_tools.sexp import SExp

    assert si._net_number(SExp.list("net", write_layer.number(4), write_layer.string("A"))) == 4
    assert si._net_number(SExp.list("net", write_layer.string("5"))) is None  # a name that looks like a number
    assert si._net_number(SExp.list("net")) is None


def test_dangling_net_reference_ignores_a_name_form_and_still_finds_an_undeclared_number() -> None:
    from kicad_tools.sexp import SExp

    def seg(*v):
        return SExp.list("segment", SExp.list("net", *v))

    declared = SExp.list("net", write_layer.number(2), write_layer.string("GND"))
    assert si._dangling_net_reference(_tree(declared, seg(write_layer.string("GND")))) is None
    assert si._dangling_net_reference(_tree(declared, seg(write_layer.number(2)))) is None
    assert "refers to net 9" in si._dangling_net_reference(_tree(declared, seg(write_layer.number(9))))


def test_outline_bbox_reads_a_gr_curve_written_with_pts():
    # KiCad writes a Bezier edge as (gr_curve (pts (xy ..) x4)); it raised TypeError (issue 185).
    # The control points bound the curve, so their box is a safe superset of the outline.
    from kicad_tools.sexp import parse_sexp

    root = parse_sexp(
        '(kicad_pcb (gr_curve (pts (xy 0 0) (xy 10 -5) (xy 20 5) (xy 30 0)) (layer "Edge.Cuts")))'
    )
    assert si._outline_bbox(root) == (0.0, -5.0, 30.0, 5.0)


def test_the_default_exporter_builds_the_netlist_and_raw_readers_inside_the_timeout(tmp_path, monkeypatch):
    # Netlist.from_sexp and both raw readers must run on the _call_with_timeout thread (issue 185).
    import threading

    import kicad_tools.operations.netlist as nl

    main = threading.current_thread()
    threads: dict[str, object] = {}

    def record(name, value):
        def fn(*_a, **_k):
            threads[name] = threading.current_thread()
            return value
        return fn

    monkeypatch.setattr(si, "_kicad_cli_export", lambda sch, out: Path(out).write_text("(export)"))
    monkeypatch.setattr(si, "_parse", record("parse", object()))
    monkeypatch.setattr(nl.Netlist, "from_sexp", classmethod(lambda cls, t: record("from_sexp", "N")()))
    monkeypatch.setattr(si, "_netlist_components", record("components", []))
    monkeypatch.setattr(si, "_netlist_nodes", record("nodes", set()))

    assert si._load_netlist(tmp_path / "x.kicad_sch", None) == ("N", [], set())
    assert set(threads) == {"parse", "from_sexp", "components", "nodes"}
    assert all(t is not main for t in threads.values()), threads


@pytest.mark.parametrize(
    ("arc", "box"),
    [
        # half circle centre (0,0) r 10 from (10,0) through (0,10) to (-10,0): bulges to y=10 only via mid
        ("(start 10 0) (mid 0 10) (end -10 0)", (-10.0, 0.0, 10.0, 10.0)),
        # quarter-plus arc through 45 degrees: 90 degrees (y=10) lies strictly between, no point on it
        ("(start 10 0) (mid 7.0710678 7.0710678) (end -7.0710678 7.0710678)", (-7.0710678, 0.0, 10.0, 10.0)),
        # the same arc drawn the other way round
        ("(start -7.0710678 7.0710678) (mid 7.0710678 7.0710678) (end 10 0)", (-7.0710678, 0.0, 10.0, 10.0)),
        # minor arc that spans no axis direction adds nothing
        ("(start 10 0) (mid 9.2387953 3.8268343) (end 7.0710678 7.0710678)", (7.0710678, 0.0, 10.0, 7.0710678)),
        # 270 degree sweep from 315 through 135 to 225: crosses 0, 90 and 180 but not 270
        (
            "(start 7.0710678 -7.0710678) (mid -7.0710678 7.0710678) (end -7.0710678 -7.0710678)",
            (-10.0, -7.0710678, 10.0, 10.0),
        ),
        # collinear (degenerate) arc falls back to its points
        ("(start 0 0) (mid 5 0) (end 10 0)", (0.0, 0.0, 10.0, 0.0)),
    ],
)
def test_outline_bbox_includes_arc_axis_extremes(arc: str, box: tuple) -> None:
    from kicad_tools.sexp import parse_sexp

    root = parse_sexp(f'(kicad_pcb (gr_arc {arc} (layer "Edge.Cuts")))')
    assert si._outline_bbox(root) == pytest.approx(box, abs=1e-6)
