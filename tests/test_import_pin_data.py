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
from tests.test_schematic_import import _first_revision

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
    return _first_revision(proj / f"{NAME}.kicad_pcb", tmp_path, "first") / f"{NAME}.kicad_pcb"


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


def test_an_import_writes_pin_function_and_type_equal_to_the_netlist(proj: Path, tmp_path: Path) -> None:
    assert _import(proj / f"{NAME}.kicad_pcb", tmp_path / "first")["status"] == "imported"  # a real first import, not the kept one
    imported = tmp_path / "first" / f"{NAME}.kicad_pcb"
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


def test_a_pad_with_a_node_but_no_copper_layer_keeps_only_its_pin_type() -> None:
    """KiCad 10.0 updateComponentPadConnections: ``if( !net.IsValid() || !pad->IsOnCopperLayer() )``
    clears the pin function; the pin type is still set from the node."""
    from types import SimpleNamespace as NS

    from kicad_tools.sexp import parse_string

    root = parse_string(
        '(kicad_pcb (footprint "L:R" (property "Reference" "R1")'
        ' (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Mask") (pinfunction "OLD") (uuid "u1"))))'
    )
    node = NS(reference="R1", pin="1", pin_function="A", pin_type="passive")
    netlist = NS(nets=[NS(name="A", nodes=[node])], components=[NS(reference="R1")])
    si._set_pin_data(root, netlist)
    pad = root.find("footprint").find("pad")
    assert _raw(pad, "pinfunction") is None and _raw(pad, "pintype") == "passive"
    assert si._pin_data_problem(root, netlist) is None


# --- the DRC comparison with real item uuids (review of 54fe44d) ----------------------

def _uuid_net(pcb: Path) -> dict[str, tuple[str, str]]:
    """pad uuid -> (reference, net) from the raw board."""
    out = {}
    for ref, _num, pad in _pads(pcb):
        u, n = pad.find("uuid"), pad.find("net")
        if u is not None and n is not None:
            out[str(u.values[0])] = (ref, str(n.values[-1]))
    return out


def _patched(monkeypatch, source: Path, on_source=None, on_revision=None) -> None:
    real = kicad_cli.run_drc

    def drc(path, *a, **k):
        report = real(path, *a, **k)
        hook = on_source if Path(path).resolve() == source.resolve() else on_revision
        if hook:
            hook(Path(path), report)
        return report

    monkeypatch.setattr(kicad_cli, "run_drc", drc)


def test_a_short_between_an_added_pad_and_another_pad_refuses(monkeypatch, proj: Path, tmp_path: Path) -> None:
    src = proj / f"{NAME}.kicad_pcb"

    def short(path: Path, report: dict) -> None:
        uuids = list(_uuid_net(path))
        report["violations"].append(
            {"type": "shorting_items", "severity": "error", "items": [{"uuid": uuids[0]}, {"uuid": uuids[-1]}]}
        )

    _patched(monkeypatch, src, on_revision=short)
    result = _import(src, tmp_path / "out")
    assert result.get("code") == "write_not_verified", result
    assert "shorting_items" in str(result)
    assert not (tmp_path / "out" / f"{NAME}.kicad_pcb").exists()


def test_a_new_error_is_caught_although_another_of_its_type_went_away(monkeypatch, imported: Path, tmp_path: Path) -> None:
    uuids = list(_uuid_net(imported))

    def err(a: int, b: int):
        def hook(path: Path, report: dict) -> None:
            report["violations"].append(
                {"type": "clearance", "severity": "error", "items": [{"uuid": uuids[a]}, {"uuid": uuids[b]}]}
            )
        return hook

    _patched(monkeypatch, imported, on_source=err(0, 1), on_revision=err(2, 3))
    result = _import(imported, tmp_path / "out")
    assert result.get("code") == "write_not_verified", result
    assert not (tmp_path / "out" / f"{NAME}.kicad_pcb").exists()


def _drop_part_on(pcb: Path, net: str) -> str:
    """Remove (through the write layer) one two-pad footprint with a pad on ``net``; its reference."""
    root = write_layer.load(pcb)
    for fp in root.children:
        if fp.name != "footprint":
            continue
        pads = [p for p in fp.children if p.name == "pad"]
        if len(pads) == 2 and any(p.find("net") is not None and str(p.find("net").values[-1]) == net for p in pads):
            root.children[:] = [c for c in root.children if c is not fp]
            write_layer.save(root, pcb)
            return si._reference_of(fp)
    raise AssertionError(f"no two-pad part on {net}")


def test_a_re_added_part_lists_its_excluded_items_and_compares_the_rest(imported: Path, tmp_path: Path) -> None:
    ref = _drop_part_on(imported, "GND")
    result = _import(imported, tmp_path / "out")
    assert result["status"] == "imported", result
    excluded = result["drc_excluded"]
    assert excluded["count"] >= 1
    assert all(any(p.startswith(ref + ".") for p in row["pads"]) for row in excluded["items"]), excluded


def test_an_extra_unconnected_item_on_a_net_of_an_added_part_still_refuses(monkeypatch, imported: Path, tmp_path: Path) -> None:
    ref = _drop_part_on(imported, "GND")

    def extra(path: Path, report: dict) -> None:
        if path.parent.name == "before":  # issue 359: the source's copy with the new pads netless
            return
        nets = _uuid_net(path)
        other = [
            v for v in report["unconnected_items"]
            if all(nets.get(str(i["uuid"]), ("", ""))[0] != ref for i in v["items"])
            and {nets.get(str(i["uuid"]), ("", ""))[1] for i in v["items"]} == {"GND"}
        ]
        assert other, "no GND item between existing pads"
        report["unconnected_items"].append(other[0])

    _patched(monkeypatch, imported, on_revision=extra)
    result = _import(imported, tmp_path / "out")
    assert result.get("code") == "write_not_verified", result
    assert "GND" in str(result)
