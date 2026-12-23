"""Differential corpus run of set_properties over the large KiCad demo projects (issue 183,
former issue 161 point 4).

Each demo is copied whole under tmp_path (never edited by hand); on a sample of sheets a
harmless new field is set on a few symbols, preferring DNP, lib_name and off-board ones. The
call must report ok or a documented refusal, and the kicad-cli netlist of the whole project
must differ only by the new field on the edited components. A sample with a reference conflict
is applied in part (issue 514): the skipped items carry one of the two skippable codes and stay without the field.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from boardproof import kicad_cli, sheet_editing

FIELD, TEXT = "BP_CORPUS", "corpus-183"
DEMOS = ["cm5_minima", "jetson-agx-thor-baseboard", "vme-wren"]
SHEETS_PER_DEMO, ITEMS_PER_SHEET = 4, 3
# documented refusals of set_properties (its tool description) that a sample may hit
DOCUMENTED = {"ambiguous_reference", "part_spans_sheets", "unannotated_reference"}
# the only refusals of one item that skip it in a partial result (issue 514)
SKIPPABLE = {"ambiguous_reference", "part_spans_sheets"}
# the one sheet file outside its project's tree, refused with parent_not_in_tree
OUTSIDE_TREE = {("vme-wren", "front-panel-io.kicad_sch")}


def _symbols(sch: Path) -> list[tuple[str, str]]:
    """(uuid, raw text) of every placed non-power symbol: units of multi-unit parts first, then
    DNP, lib_name and off-board ones."""
    from kicad_tools.sexp.parser import parse_file

    from boardproof import write_layer

    found = []
    for node in parse_file(str(sch)).find_children("symbol"):
        text = write_layer.serialise(node, compact=True)
        lib = re.search(r'\(lib_id "([^"]*)"\)', text)
        uuid = node.find_children("uuid")
        if not lib or lib.group(1).startswith("power:") or not uuid or '(property "Reference" "#' in text:
            continue
        rank = 1 if ("(dnp yes)" in text or "(lib_name " in text or "(on_board no)" in text) else 2
        found.append((rank, uuid[0].get_string(0), text))
    parts = [_part(t) for _, _, t in found]
    found = [(0 if parts.count(p) > 1 else r, u, t) for (r, u, t), p in zip(found, parts, strict=True)]
    return [(u, t) for _, u, t in sorted(found, key=lambda f: f[0])]


def _part(text: str) -> tuple[frozenset[str], str]:
    """(instance references, lib_id): the units set_properties edits together. lib_name is not part of
    the identity: KiCad's netlist has one component for units that differ only in it (vme-wren IC20,
    issue 183). The instance references (one per use of a reused sheet) are the netlist's; the
    Reference property is the fallback for a symbol without instance data."""
    refs = frozenset(re.findall(r'\(reference "([^"]*)"\)', text))
    refs = refs or frozenset([re.search(r'\(property "Reference" "([^"]*)"', text).group(1)])
    return refs, re.search(r'\(lib_id "([^"]*)"\)', text).group(1)


def _uses_here(text: str, root_uuid: str) -> set[str]:
    """The instance references of the uses in this project: a symbol may keep a stale entry of another project
    (jetson usb_debug_pd R149 also carries "R?"), which is no netlist component."""
    return set(re.findall(rf'\(path "/{root_uuid}[^"]*" \(reference "([^"]*)"\)', text))


def _has_multi_unit(sch: Path) -> bool:
    parts = [_part(t) for _, t in _symbols(sch)]
    return any(parts.count(p) > 1 for p in parts)


def _netlist(root: Path, out: Path) -> str:
    from kicad_tools.sexp.parser import parse_file

    from boardproof import write_layer

    text = write_layer.serialise(parse_file(str(kicad_cli.export_netlist(root, out, timeout=300))), compact=True)
    return text[text.index("(components"):]  # the design block holds the date and the copy's path


@pytest.mark.parametrize("demo", DEMOS)
def test_set_properties_on_a_demo_changes_only_the_edited_field(demo, kicad_demo, tmp_path):
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")
    project = kicad_demo(demo)
    root = next(project.glob("*.kicad_pro")).with_suffix(".kicad_sch")
    before = _netlist(root, tmp_path / "before.net")
    root_uuid = re.search(r'\(uuid "([^"]*)"\)', root.read_text(encoding="utf-8")).group(1)
    # sheets with a multi-unit part first (sorted() is stable), so the unit grouping is exercised
    sheets = sorted((s for s in sorted(project.glob("*.kicad_sch")) if _symbols(s)), key=lambda s: not _has_multi_unit(s))
    sheets = sheets[:SHEETS_PER_DEMO]
    assert sheets, f"{demo}: no sheet with symbols"
    edited = 0
    written: dict[Path, list[str]] = {}
    left: dict[Path, list[str]] = {}  # the units of skipped items (issue 514)
    multi_unit_sampled = False
    for sch in sheets:
        symbols = _symbols(sch)
        sample: dict[tuple, str] = {}  # part -> the uuid of its first symbol node
        for u, t in symbols:
            if len(sample) < ITEMS_PER_SHEET:
                sample.setdefault(_part(t), u)
        members = [(u, t) for u, t in symbols if _part(t) in sample]  # every unit of a sampled part
        items = [{"uuid": u, "set": {FIELD: TEXT}} for u in sample.values()]
        result = sheet_editing.set_properties(str(sch), items, str(root), allow_connectivity_change=False, dry_run=False)
        if result.get("ok") is not True:
            outside = result.get("code") == "parent_not_in_tree" and (demo, sch.name) in OUTSIDE_TREE
            assert outside or result.get("code") in DOCUMENTED, (sch.name, result)
            continue
        skipped = result.get("skipped", [])
        assert result["status"] == ("partial" if skipped else "ok"), (sch.name, result)
        assert {row["code"] for row in skipped} <= SKIPPABLE, (sch.name, result)
        parts = list(sample)  # in item order
        for part in [parts[row["index"]] for row in skipped]:
            left.setdefault(sch, []).extend(u for u, t in members if _part(t) == part)
            del sample[part]
        members = [(u, t) for u, t in members if _part(t) in sample]
        assert result["count"] == len(members), (sch.name, result, [u for u, _ in members])
        written[sch] = [u for u, _ in members]
        multi_unit_sampled |= len(members) > len(sample)
        # one netlist component per instance reference; kicad-cli leaves off-board symbols out
        texts_of = {u: t for u, t in members}
        edited += sum(len(_uses_here(texts_of[sample[part]], root_uuid)) for part in sample
                      if not any("(on_board no)" in t for u, t in members if _part(t) == part))
    for sch, uuids in written.items():  # off-board symbols too, which the netlist cannot show
        texts = dict(_symbols(sch))
        for u in uuids:
            assert f'(property "{FIELD}" "{TEXT}"' in texts[u], (sch.name, u)
    for sch, uuids in left.items():
        texts = dict(_symbols(sch))
        for u in uuids:
            assert f'(property "{FIELD}"' not in texts[u], (sch.name, u)
    if demo == "vme-wren":  # it has multi-unit parts; without one the unit grouping goes untested
        assert multi_unit_sampled, "vme-wren: no multi-unit part was edited"
    after = _netlist(root, tmp_path / "after.net")
    added = after.count(f'(field (name "{FIELD}") "{TEXT}")')
    assert edited and added == edited, (demo, edited, added)
    stripped = re.sub(rf' \(field \(name "{FIELD}"\) "{TEXT}"\)| \(property \(name "{FIELD}"\) \(value "{TEXT}"\)\)', "", after)
    assert stripped == before, f"{demo}: the netlist changed beyond the new field"
