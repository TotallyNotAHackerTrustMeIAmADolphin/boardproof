"""GitHub issue 345: the schematic import writes pin function and pin type from the kicad-cli netlist
to the pads, and clears them on pads with no netlist node, as KiCad 10.0's
``BOARD_NETLIST_UPDATER::updateComponentPadConnections`` does (no option gate). KiCad's writer
(``pcb_io_kicad_sexpr.cpp``) omits an empty value and writes ``(pinfunction ...)`` then
``(pintype ...)`` right after ``(net ...)``. The confirm also runs the common check of issue 343:
a fresh kicad-cli DRC shows no new error and no net with more unconnected items.

Fixtures are built through the write layer on tmp copies, never by text edits.
"""

from __future__ import annotations

import difflib
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp, parse_file

from boardproof import kicad_cli
from boardproof import schematic_import as si
from boardproof import write_layer
from boardproof.kicad_cli import find_kicad_cli
from tests._fixture_copy import copy_fixture

REPO = Path(__file__).resolve().parents[1]
RUNG1 = REPO / "evals" / "rung1"
NAME = "rung1_usbc_attiny1616"


def _cli() -> bool:
    try:
        find_kicad_cli()
        return True
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(not _cli(), reason="kicad-cli not installed")


def _import(pcb: Path, out: Path) -> dict:
    proposal = si.propose_schematic_import(pcb, output_dir=out)
    assert proposal["status"] == "proposed", proposal
    return si.confirm_schematic_import(pcb, proposal["revision_token"])


@pytest.fixture()
def proj(tmp_path: Path) -> Path:
    p = tmp_path / "proj"
    copy_fixture(RUNG1 / "project", p)
    return p


@pytest.fixture()
def imported(proj: Path, tmp_path: Path) -> Path:
    assert _import(proj / f"{NAME}.kicad_pcb", tmp_path / "first")["status"] == "imported"
    return tmp_path / "first" / f"{NAME}.kicad_pcb"


def _netlist_pins(sch: Path, tmp: Path) -> dict[tuple[str, str], tuple[str, str]]:
    """(ref, pin) -> (pinfunction, pintype), read raw from a fresh kicad-cli netlist."""
    out = kicad_cli.export_netlist(sch, tmp / "truth.kicad_net")
    pins: dict[tuple[str, str], tuple[str, str]] = {}
    for nets in parse_file(str(out)).find_children("nets"):
        for net in nets.find_children("net"):
            for node in net.find_children("node"):
                def get(key: str, node=node) -> str:
                    n = node.find_children(key)
                    return (n[0].get_string(0) or "") if n else ""
                pins[(get("ref"), get("pin"))] = (get("pinfunction"), get("pintype"))
    return pins


def _pads(pcb: Path):
    for fp in parse_file(str(pcb)).children:
        if fp.name != "footprint":
            continue
        ref = si._reference_of(fp)
        for pad in fp.children:
            if pad.name == "pad" and pad.values:
                yield ref, str(pad.values[0]), pad


def _raw(pad, key: str) -> str | None:
    nodes = [c for c in pad.children if c.name == key]
    assert len(nodes) <= 1, f"{key} twice"
    return str(nodes[0].values[0]) if nodes else None


def _assert_equals_netlist(pcb: Path, truth: dict) -> int:
    refs = {r for r, _ in truth}
    checked = 0
    for ref, num, pad in _pads(pcb):
        if ref not in refs:
            continue
        func, typ = truth.get((ref, num), ("", ""))
        assert _raw(pad, "pinfunction") == (func or None), (ref, num)
        assert _raw(pad, "pintype") == (typ or None), (ref, num)
        names = [c.name for c in pad.children]
        if func and "net" in names:  # KiCad's order: (net) (pinfunction) (pintype)
            i = names.index("net")
            assert names[i + 1] == "pinfunction" and (not typ or names[i + 2] == "pintype"), names
        checked += 1
    return checked


def test_an_import_writes_pin_function_and_type_equal_to_the_netlist(proj: Path, imported: Path, tmp_path: Path) -> None:
    truth = _netlist_pins(proj / f"{NAME}.kicad_sch", tmp_path)
    assert any(f for f, _ in truth.values()) and any(t for _, t in truth.values())
    assert _assert_equals_netlist(imported, truth) >= len(truth)


def _set_child(pad: SExp, key: str, value: str | None) -> None:
    """Change the value in place, remove the token (None), or append it when absent."""
    old = [c for c in pad.children if c.name == key]
    if old and value is not None:
        old[0].children[:] = [write_layer.string(value)]
        return
    for c in old:
        pad.remove(c)
    if value is not None:
        pad.append(SExp.list(key, write_layer.string(value)))


def test_a_reimport_repairs_wrong_pin_data_and_changes_only_those_tokens(proj: Path, imported: Path, tmp_path: Path) -> None:
    truth = _netlist_pins(proj / f"{NAME}.kicad_sch", tmp_path)
    root = write_layer.load(imported)
    pads = [(si._reference_of(fp), str(p.values[0]), p) for fp in root.children if fp.name == "footprint"
            for p in fp.children if p.name == "pad" and p.values]
    with_func = [p for r, n, p in pads if truth.get((r, n), ("", ""))[0]]
    _set_child(with_func[0], "pinfunction", "WRONG")  # a wrong value
    _set_child(with_func[1], "pintype", None)  # a missing token
    _set_child(with_func[2], "pinfunction", None)
    nodeless = [p for r, n, p in pads if (r, n) not in truth]
    assert nodeless, "the fixture needs a pad with no netlist node"
    _set_child(nodeless[0], "pinfunction", "STALE")  # a pad with no node is cleared
    _set_child(nodeless[0], "pintype", "passive")
    write_layer.save(root, imported)

    assert _import(imported, tmp_path / "second")["status"] == "imported"
    out = tmp_path / "second" / f"{NAME}.kicad_pcb"
    _assert_equals_netlist(out, truth)
    before = imported.read_text(encoding="utf-8").splitlines()
    after = out.read_text(encoding="utf-8").splitlines()
    changed = [ln for ln in difflib.ndiff(before, after) if ln[:2] in ("- ", "+ ")]
    assert changed, "nothing was repaired"
    assert all("(pinfunction " in ln or "(pintype " in ln for ln in changed), changed


def test_a_second_import_changes_nothing(imported: Path, tmp_path: Path) -> None:
    assert _import(imported, tmp_path / "again")["status"] == "imported"
    assert (tmp_path / "again" / f"{NAME}.kicad_pcb").read_bytes() == imported.read_bytes()


# --- the common check of issue 343 -------------------------------------------------

def _confirm_with(monkeypatch, imported: Path, tmp_path: Path, drc) -> dict:
    proposal = si.propose_schematic_import(imported, output_dir=tmp_path / "out")
    assert proposal["status"] == "proposed", proposal
    calls: list[Path] = []

    def wrapped(path, *a, **k):
        calls.append(Path(path))
        return drc(len(calls), path, *a, **k)

    monkeypatch.setattr(kicad_cli, "run_drc", wrapped)
    return si.confirm_schematic_import(imported, proposal["revision_token"])


def test_a_new_drc_error_refuses_the_confirm_and_writes_nothing(monkeypatch, imported: Path, tmp_path: Path) -> None:
    real = kicad_cli.run_drc

    def drc(n, path, *a, **k):
        report = real(path, *a, **k)
        if Path(path).resolve() != imported.resolve():  # the revision gets one more error
            report["violations"].append({"type": "clearance", "severity": "error", "items": []})
        return report

    result = _confirm_with(monkeypatch, imported, tmp_path, drc)
    assert result.get("code") == "write_not_verified", result
    assert "clearance" in str(result)
    assert not (tmp_path / "out" / f"{NAME}.kicad_pcb").exists()


def test_a_net_with_more_unconnected_items_refuses_the_confirm(monkeypatch, imported: Path, tmp_path: Path) -> None:
    real = kicad_cli.run_drc

    def drc(n, path, *a, **k):
        report = real(path, *a, **k)
        if Path(path).resolve() != imported.resolve():
            report["unconnected_items"].append(report["unconnected_items"][0])
        return report

    result = _confirm_with(monkeypatch, imported, tmp_path, drc)
    assert result.get("code") == "write_not_verified", result
    assert "unconnected" in str(result)
    assert not (tmp_path / "out" / f"{NAME}.kicad_pcb").exists()


def test_an_unreadable_drc_refuses_the_confirm(monkeypatch, imported: Path, tmp_path: Path) -> None:
    def drc(n, path, *a, **k):
        raise RuntimeError("kicad-cli crashed")

    result = _confirm_with(monkeypatch, imported, tmp_path, drc)
    assert result["status"] != "imported", result
    assert not (tmp_path / "out" / f"{NAME}.kicad_pcb").exists()


def test_a_write_that_misses_the_pin_data_is_not_verified(monkeypatch, imported: Path, tmp_path: Path) -> None:
    root = write_layer.load(imported)
    pad = next(p for fp in root.children if fp.name == "footprint" for p in fp.children
               if p.name == "pad" and any(c.name == "pinfunction" for c in p.children))
    _set_child(pad, "pinfunction", "WRONG")
    write_layer.save(root, imported)
    monkeypatch.setattr(si, "_set_pin_data", lambda root, netlist: None)  # the corrupted write
    result = _import(imported, tmp_path / "out")
    assert result.get("code") == "write_not_verified", result
    assert "WRONG" in str(result)
    assert not (tmp_path / "out" / f"{NAME}.kicad_pcb").exists()


def test_tokens_go_right_after_net_in_a_kicad_ordered_pad() -> None:
    """KiCad's writer order: (net) (pinfunction) (pintype), then (uuid); not at the pad's end."""
    from types import SimpleNamespace as NS

    from kicad_tools.sexp import parse_string

    root = parse_string(
        '(kicad_pcb (footprint "L:R" (property "Reference" "R1")'
        ' (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net "A") (uuid "u1"))))'
    )
    node = NS(reference="R1", pin="1", pin_function="P/A_1", pin_type="passive")
    si._set_pin_data(root, NS(nets=[NS(name="A", nodes=[node])], components=[NS(reference="R1")]))
    pad = root.find("footprint").find("pad")
    assert [c.name for c in pad.children][-4:] == ["net", "pinfunction", "pintype", "uuid"]
    assert _raw(pad, "pinfunction") == "P/A_1"  # a raw '/', never {slash}
