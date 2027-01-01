"""Manufacturing export toolset (archived backlog Phase 5, P5-01 + P5-02 + P5-03).

Wraps `kicad_tools`' assembly-export system (`kicad_tools.export.AssemblyPackage`)
rather than hand-rolling gerber/BOM/CPL generation -- per this project's
"use existing libraries" principle, and consistent with `kicad_tools`
repeatedly covering more than initial research credited it for.

Two real gaps found and worked around while building this (2026-09-02):

1. `PCB.export_manufacturing()` (the documented one-call convenience
   wrapper) always uses `AssemblyConfig`'s default `auto_lcsc=True`,
   which tries to hit a live LCSC-parts API via the optional `requests`
   dependency (`kicad-tools[parts]` extra) -- not installed here, and we
   don't want an implicit network dependency crashing the whole export
   anyway. This module calls `AssemblyConfig`/`AssemblyPackage` directly
   instead, with `auto_lcsc=False`, and fills in LCSC part numbers
   ourselves from `lcsc_overrides` (this project's own sourcing pipeline,
   `sourcing/asset_fetch.py`'s `fetch_part_assets`, already knows real
   LCSC IDs -- no need for kicad_tools' live-API auto-suggestion at all).
2. `kicad_tools`' internal gerber generation only searches PATH and a
   macOS-style install dir for `kicad-cli` -- same class of Windows
   path-resolution gap already found and fixed for `Schematic.run_erc()`
   in `kicad_cli.py`. Reused via `ensure_kicad_cli_on_path()`.
3. (build ticket 26, 2026-10-20) `kicad_tools`' schematic BOM is not used:
   its `build_hierarchy` resolves a sub-sheet against the working directory
   first (a stray same-named copy there became the BOM), lists a sheet used
   twice under the references of its symbols' own Reference property both
   times (`complex_hierarchy`: the 29 parts of the second use missing), lists the power
   symbols and PWR_FLAGs of a project symbol library (`#U0101`...), and
   skips KiCad 6's `Sheet file` key. The
   BOM is built from kicad-cli's netlist of the root sheet instead (one entry
   per placed, on-board instance), after `sheet_tree.walk` reached every
   sheet and agrees with that netlist, grouped by `fab_assembly` (issue 517)
   in `kicad_tools`' per-fab column shapes.

4. (issue 517) `kicad_tools`' CPL exporter is not used: it adds its own unsourced
   per-footprint rotation table. `fab_assembly` builds the CPL from raw tokens.

Output shape for `manufacturer="jlcpcb"`: BOM columns
`Comment,Designator,Footprint,LCSC Part #`, followed by `MPN,Manufacturer`
when a listed part has an MPN (issue 517; reported as `bom_columns_added`);
CPL columns `Designator,Val,Package,Mid X,Mid Y,Rotation,Layer`.
"""

from __future__ import annotations

import json

import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from pydantic import Field

from boardproof import bom_lcsc, export_checks, fab_assembly, field_check, kicad_cli, order_report, owner_report, rule_files, whole_sheets, write_layer
from boardproof.kicad_cli import ensure_kicad_cli_on_path
from boardproof.owner_report import Said


# position_offsets: [x, y] in mm for each key
_Offset = Annotated[list[Annotated[float, Field(strict=True)]], Field(min_length=2, max_length=2)]


def export_manufacturing_package(
    pcb_path: str | Path,
    output_dir: str | Path,
    *,
    schematic_path: str | Path | None = None,
    manufacturer: str = "jlcpcb",
    lcsc_overrides: dict[str, str] | None = None,
    rotation_corrections: dict[str, Annotated[float, Field(strict=True)]] | None = None,
    position_offsets: dict[str, _Offset] | None = None,
    subtract_soldermask: Annotated[bool, Field(strict=True)] = False,
) -> dict[str, Any]:
    """Export the manufacturing files (gerbers, drill, BOM, CPL) for a
    PCB, in one call -- never call this once per file format. Refuses a
    board whose stored zone fill a fresh refill does not confirm (issue
    320); checks nothing else: only verify_board gives a verdict.

    A part whose order-number or maker-number fields hold different values gets no
    BOM: order_field_disagreements names reference, fields and values, go_on the
    calls. Differing maker numbers beside one C<digits> order number are only
    maker_number_warnings, for manufacturer jlcpcb.
    A brace (a text variable or expression) in an order-number, maker-number, Supplier
    or Supplier Part field of a BOM part gets no BOM either: one was written before.
    `lcsc_overrides` maps reference designator -> LCSC part number (from this
    project's own sourcing pipeline); it applies before the BOM is grouped.
    `rotation_corrections` maps LCSC number, MPN or footprint-name pattern ->
    degrees added to the CPL rotation; the project ships no table (issue 517,
    see `fab_assembly`). `position_offsets` has the same keys and gives the
    point of the footprint to place, [x, y] in mm from its origin in the
    footprint editor's frame, in place of KiCad's position or the pad centre
    (issue 705). `subtract_soldermask` is kicad-cli's --subtract-soldermask.
    Parts without a part number, parts left out, uncorrected rotations,
    parts not at KiCad's position, numbers taken from `lcsc_overrides` and parts
    in only one of BOM and CPL are listed in the result.
    """
    from kicad_tools.export import AssemblyConfig, AssemblyPackage

    pcb_path = Path(pcb_path)
    output_dir = Path(output_dir)
    if not pcb_path.exists():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    if why := kicad_cli.unsupported_in_use():  # issue 875: not the advice the fill check would give below
        return {"status": "incomplete", "reason": why}
    problem = (fab_assembly.table_problem(rotation_corrections) or fab_assembly.offset_problem(position_offsets)
               or _override_problem(lcsc_overrides))
    if problem:
        return {"status": "refused", "reason": problem}

    try:
        ensure_kicad_cli_on_path()
    except Exception as exc:  # noqa: BLE001 -- evidence-gated: report, gerbers just won't be produced
        kicad_cli_reason = str(exc)
    else:
        kicad_cli_reason = None

    try:
        write_layer.load_pcb(pcb_path)  # validate the board loads before attempting export
    except Exception as exc:  # noqa: BLE001
        return {"status": "incomplete", "reason": Said(f"failed to load PCB: {exc}", owner="the board could not be loaded")}

    refusal = _unconfirmed_fill(pcb_path)
    if refusal:
        return refusal

    if reason := order_report.remove_older(output_dir):  # issue 810: no older report beside newer order files
        return {"status": "refused", "reason": reason}
    output_dir.mkdir(parents=True, exist_ok=True)
    # AssemblyConfig has no create_zip field (that only exists on the
    # higher-level PCB.export_manufacturing()/export_gerbers_zip() wrappers
    # this function deliberately bypasses, per the auto_lcsc issue in the
    # module docstring) -- callers wanting a zip can archive output_dir
    # themselves; not worth reimplementing zip creation here for now.
    # The CPL is built here from the board's raw tokens (issue 517): kicad_tools' exporter applied
    # its own unsourced rotation table and read positions through the model's properties.
    # The BOM is built here from kicad-cli's netlist of the root sheet (build ticket 26), not by
    # kicad_tools: its build_hierarchy resolved a sub-sheet in the working directory first (a
    # stray copy there became the BOM), gave both uses of a sheet used twice the first use's
    # references (complex_hierarchy: the 29 parts of the second use missing), and it does not
    # follow KiCad 6's "Sheet file" key.
    config = AssemblyConfig(output_dir=output_dir, auto_lcsc=False, include_bom=False, include_pnp=False, include_gerbers=False)
    root = Path(schematic_path) if schematic_path else pcb_path.with_suffix(".kicad_sch")

    try:
        pkg = AssemblyPackage(
            pcb_path=pcb_path,
            schematic_path=root if root.is_file() else None,
            manufacturer=manufacturer,
            config=config,
        )
        result = pkg.export(output_dir)
    except Exception as exc:  # noqa: BLE001 -- evidence-gated, never let a partial export look like a crash with no info
        return {"status": "incomplete", "reason": Said(f"export failed: {exc}", owner=f"the export failed ({type(exc).__name__})")}

    errors: list[str] = list(getattr(result, "errors", []) or [])
    gerbers = None
    try:
        gerbers = _export_gerbers(pcb_path, output_dir / config.gerbers_subdir, pkg.fab_family, subtract_soldermask)
    except Exception as exc:  # noqa: BLE001 -- evidence-gated
        errors.append(Said(f"Gerber generation failed: {exc}", owner=f"Gerber generation failed ({type(exc).__name__})"))
    if kicad_cli_reason:
        errors.append(Said(f"kicad-cli resolution: {kicad_cli_reason}", owner="KiCad's command line program was not found"))

    # kicad_tools has no table format under Eurocircuits' name: its plain columns are written, and the answer says so
    columns = "generic" if pkg.fab_family == "eurocircuits" else pkg.fab_family
    bom = _bom_from_root(root, pcb_path, output_dir, pkg.fab_family, config.bom_filename, lcsc_overrides or {}, columns)
    if bom.error:
        errors.append(bom.error)
    cpl = _cpl_from_board(pcb_path, output_dir / config.pnp_filename.format(manufacturer=pkg.fab_family),
                          columns, bom, rotation_corrections, position_offsets)
    errors += cpl.errors
    formulas = fab_assembly.formula_values([
        (i.reference, name, getattr(i, name))
        for i in bom.items if not (i.is_virtual or i.dnp)
        for name in ("reference", "value", "footprint", "lcsc", "mpn", "manufacturer")
    ] + [(p.reference, name, getattr(p, name)) for p in cpl.rows for name in ("reference", "value", "footprint")])

    response: dict[str, Any] = {
        "status": "ok" if not errors else "partial",
        "manufacturer": manufacturer,
        "gerbers": str(gerbers) if gerbers else None,
        "subtract_soldermask": subtract_soldermask,
        "bom": str(bom.path) if bom.path else None,
        "placement": str(cpl.path) if cpl.path else None,
        "schematic": str(root) if root.is_file() else None,
        **bom.tree_report,
        **bom.report,
        **cpl.report,
    }
    if formulas:
        response["spreadsheet_formula_values"] = formulas
        response["spreadsheet_formula_note"] = fab_assembly.FORMULA_NOTE
    said = [gerbers and _left_beside(gerbers), _earlier_tables(output_dir, (bom.path, cpl.path))]
    if columns != pkg.fab_family:
        said.append(Said(f"the parts list and placement file are in plain columns, as this tool has no {pkg.fab_family} "
                         "format: check the column assignment in the fab's uploader",
                         owner="the parts list and placement file are in plain columns: check the columns when you upload them"))
    if warnings := [*_export_warnings(response), *filter(None, said)]:
        response["warnings"] = warnings
    if errors:
        response["errors"] = errors
    return response


def _export_manufacturing_package(
    pcb_path: str | Path,
    output_dir: str | Path,
    *,
    schematic_path: str | Path | None = None,
    manufacturer: str = "jlcpcb",
    lcsc_overrides: dict[str, str] | None = None,
    rotation_corrections: dict[str, Annotated[float, Field(strict=True)]] | None = None,
    position_offsets: dict[str, _Offset] | None = None,
    subtract_soldermask: Annotated[bool, Field(strict=True)] = False,
    check_report: Annotated[bool, Field(strict=True)] = False,
    run_checks: Annotated[bool, Field(strict=True)] = True,
) -> dict[str, Any]:
    """The MCP tool ``export_manufacturing_package``: the export, then the checks before an order on these files and the
    owner's report beside them (issue 810). A finding neither stops the export nor changes its status. ``run_checks=False``:
    no check. ``check_report``: write nothing, compare the report that is there with the files."""
    given = {"schematic_path": schematic_path, "lcsc_overrides": lcsc_overrides, "rotation_corrections": rotation_corrections,
             "position_offsets": position_offsets, "subtract_soldermask": subtract_soldermask or None,
             "manufacturer": None if manufacturer == "jlcpcb" else manufacturer, "run_checks": None if run_checks else False}
    if check_report:
        if extra := sorted(k for k, v in given.items() if v is not None):
            return {"status": "refused", "reason": f"check_report writes no file, so it takes no {', '.join(extra)}"}
        return order_report.check(pcb_path, output_dir)
    board_sha = _board_sha(pcb_path)  # before the export reads the board
    result = export_manufacturing_package(
        pcb_path, output_dir, schematic_path=schematic_path, manufacturer=manufacturer, lcsc_overrides=lcsc_overrides,
        rotation_corrections=rotation_corrections, position_offsets=position_offsets, subtract_soldermask=subtract_soldermask)
    if "gerbers" not in result:  # refused or failed: there are no order files to describe
        return {**result, "report": None, "report_note": "No report was written."}
    content = order_report.Content(problems=[*result.get("errors", []), *result.get("warnings", [])],
                                   first=None if run_checks else order_report.SWITCHED_OFF)
    said: dict[str, Any] = {}
    if run_checks:
        checked = export_checks.run(pcb_path, output_dir, result, manufacturer=manufacturer, schematic_path=schematic_path)
        lists = {key: getattr(checked, key) for key, _ in owner_report.SIDE_KEYS}
        content.verdict, content.entries, content.told = checked.verdict, owner_report.every_entry(lists), checked.told
        content.not_checked = checked.not_checked
        from boardproof import pre_order_check

        said["copper_weight"] = pre_order_check._copper_said(
            lambda: write_layer.load(Path(pcb_path)), manufacturer, None, None, None)
        said[owner_report.KEY] = {"note": owner_report.PRE_ORDER_NOTE, "count": len(content.entries), **lists}
        if checked.stopped:
            content.first = (
                f"The checks did not finish: {checked.stopped}. Finished: {', '.join(checked.finished) or 'none'}. Not finished: "
                f"{', '.join(checked.unfinished)}. Ask your assistant to run the checks before an order, which have no such "
                "limit, and open the report that this run writes.")
            said["checks_incomplete"] = content.first
    files = [result[key] for key in ("gerbers", "bom", "placement") if result.get(key)]
    written = _report(pcb_path, output_dir, board_sha, files, content, [schematic_path])
    result = {**result, **said}
    if written["report"] is None:
        return {**result, **written, "status": "partial", "errors": [*result.get("errors", []), written["report_note"]]}
    return {**result, **written}


def _board_sha(pcb_path: str | Path) -> str | None:
    try:
        return order_report.sha256(Path(pcb_path))
    except OSError:
        return None


def _report(pcb_path: str | Path, output_dir: str | Path, board_sha: str | None, files: list, content: order_report.Content,
            folders: list) -> dict[str, Any]:
    """Write the report; the two keys of the answer that name it, or say that there is none."""
    try:
        content.problems = [owner_report.owner_form(p) for p in content.problems]
        path = order_report.publish(pcb_path, output_dir, board_sha=board_sha, files=files, content=content,
                                  folders=[Path(f).parent for f in folders if f])
    except Exception as exc:  # noqa: BLE001 - said, never at the cost of the files and findings
        return {"report": None, "report_note": f"The report for the owner could not be written ({type(exc).__name__}: {exc}), "
                                              "so none stands beside these order files: tell the owner."}
    return {"report": str(path), "report_note": order_report.NOTE}


def _export_warnings(response: dict[str, Any]) -> list[str]:
    """Issue 799: sentences that name what an order from these files would not show by itself."""
    overridden = [row["reference"] for row in response.get("lcsc_from_overrides", [])]
    def said(names: list, what: str, owner: str) -> str:
        listed = ", ".join(n or "(none)" for n in names)
        return Said(f"{len(names)} {what}: {listed}", owner=f"{len(names)} {owner}: {listed}")

    makers = [f"{r['reference']} (" + ", ".join(f"{n}={v}" for n, v in r["fields"].items()) + ")"
              for r in response.get("maker_number_warnings", [])]
    return [*([said(makers, "part(s) carry different manufacturer part numbers; the BOM goes by the LCSC number",
                    "part(s) carry different manufacturer part numbers, ordered by their LCSC number")] if makers else []), *[said(names, what, owner) for names, what, owner in (
        *(((response.get(key) or {}).get("unused_keys"),
           f"{table} key(s) fit no part and changed nothing (a key is an LCSC number, MPN or footprint-name pattern, not a reference)",
           f"given {what} fit no part and changed nothing") for key, table, what in (
               ("rotation", "rotation_corrections", "rotation correction(s)"), ("position", "position_offsets", "position(s)"))),
        (overridden, "part number(s) in the BOM come from lcsc_overrides, not from the schematic (lcsc_from_overrides)",
         "part number(s) in the BOM come from the numbers given to the export, not from the schematic"),
        (response.get("cpl_not_in_bom"), "part(s) are in the placement file but not in the BOM",
         "part(s) are in the placement file but not in the BOM"),
        (response.get("bom_not_in_cpl"), "part(s) are in the BOM but not in the placement file",
         "part(s) are in the BOM but not in the placement file"),
    ) if names]]


def _export_gerbers(pcb_path: Path, folder: Path, fab_family: str, subtract_soldermask: bool) -> Path:
    """The zip of Gerber and drill files with the fab's preset of kicad_tools. Called here and not by ``AssemblyPackage``, which
    drops every Gerber option of the caller for a fab with a preset (issue 705)."""
    from kicad_tools.export.gerber import MANUFACTURER_PRESETS, GerberConfig, GerberExporter

    preset = MANUFACTURER_PRESETS.get(fab_family)
    config = replace(preset.config if preset else GerberConfig(), subtract_soldermask=subtract_soldermask)
    # Audit 860: the exporter zips every file of the folder it writes to and then deletes them, so it gets an empty
    # folder of its own; and an earlier package must not stay beside newer files when this export fails.
    package = folder / config.zip_name
    package.unlink(missing_ok=True)
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="boardproof-gerbers-") as scratch:
        # an absolute zip_name puts the package itself in ``folder``; the loose files stay in the scratch folder
        GerberExporter(pcb_path).export(replace(config, zip_name=str(package.resolve())), Path(scratch))
    return package


def _earlier_tables(folder: Path, written: tuple) -> str | None:
    """The sentence on parts lists and placement files in ``folder`` that this export did not write, else None."""
    mine = {p.name for p in written if p}
    others = sorted(p.name for p in folder.iterdir()
                    if p.is_file() and p.name.startswith(("bom_", "cpl_")) and p.suffix == ".csv" and p.name not in mine)
    if not others:
        return None
    return Said(f"{', '.join(others)} in the output folder are from an earlier export, not from this one: do not upload them",
                owner="the output folder also holds parts lists or placement files of an earlier export: do not upload those")


def _left_beside(package: Path) -> str | None:
    """The sentence on what lies in the folder of the Gerber package and is not in it, else None."""
    others = sorted(p.name for p in package.parent.iterdir() if p.name != package.name)
    if not others:
        return None
    listed = ", ".join(others[:10]) + (f" and {len(others) - 10} more" if len(others) > 10 else "")
    what = f"{len(others)} other file(s) in the folder of the Gerber package are not part of this package"
    return Said(f"{what}: {listed}. Send the fab {package.name} only", owner=f"{what}: {listed}")


def _override_problem(overrides: dict[str, str] | None) -> str | None:
    """Why ``lcsc_overrides`` cannot be used (a value that names no part number), else None."""
    bad = sorted(str(k) for k, v in (overrides or {}).items() if not isinstance(v, str) or not v.strip())
    if bad:
        return f"lcsc_overrides has an empty or non-text LCSC number for: {', '.join(bad)}. Leave the reference out instead."
    return None


def _refill_board(path: Path) -> None:
    """Refill the SCRATCH copy ``path`` with kicad-cli under its timeout (a seam tests stub)."""
    from boardproof import verify_board as gate

    gate.kicad_refill_in_place(path, compare_only=True)


def _unconfirmed_fill(pcb_path: Path) -> dict[str, Any] | None:
    """Issue 320: a refusal when the stored fill is stale (issue 600: also one KiCad would plot larger than
    stored) or could not be compared (unknown refuses), else None. Reuses verify_board's comparison (one refill of a scratch copy, as schematic_import's
    _stale_fills); a board with no copper zone needs no refill."""
    from boardproof import verify_board as gate

    report = gate.stored_fill_report(pcb_path)
    summary = gate.stored_fill_comparison(pcb_path, report, _refill_board)
    if summary["status"] in ("matches", "no_copper_zones"):
        return None
    zones = [
        {"zone": z.get("name") or z.get("uuid"), "net": z.get("net"), "comparison": z.get("comparison"),
         "differences": z.get("differences", []), "teardrop": bool(z.get("teardrop"))}
        for z in report.get("zones", []) if z.get("comparison") != "matches"
    ]
    cap = 5
    named = "; ".join(f"zone {z['zone']} (net {z['net']}): " + ", ".join([z["comparison"], *z["differences"]]) for z in zones[:cap])
    if len(zones) > cap:
        named += f"; and {len(zones) - cap} more (see stale_zones)"
    parts = [f"the stored zone fill is {summary['status']}" + (f" ({summary['reason']})" if summary.get("reason") else ""),
             (f"{named}. " if named else "") + f"Gerbers would carry this fill. First {gate.fill_repair(report.get('zones', []))}, then export again"]
    return {"status": "refused", "reason": ". ".join(parts), "stale_zones": zones}


_MANUFACTURER_FIELDS = ("manufacturer", "mfr", "mfg")


def _lcsc_of(fields: dict[str, str]) -> str:
    """The LCSC part number among a symbol's fields; "Supplier Part" counts only when "Supplier" is LCSC (issue 473)."""
    lower = {k.lower(): v for k, v in fields.items() if v}
    found = field_check.order_value(fields, field_check.ORDER_NUMBER_NAMES)
    return found or (lower.get("supplier part", "") if lower.get("supplier", "").strip().lower() == "lcsc" else "")


@dataclass
class _Bom:
    path: Path | None = None
    error: str | None = None
    tree_report: dict[str, Any] = field(default_factory=dict)
    report: dict[str, Any] = field(default_factory=dict)
    items: list[Any] = field(default_factory=list)  # every netlist part, excluded ones too
    nothing: dict[str, str] = field(default_factory=dict)  # {reference: why} of the parts that are nothing to fit (issue 914)


def _bom_from_root(
    root: Path, pcb_path: Path, output_dir: Path, fab_family: str, filename: str, overrides: dict[str, str],
    columns: str | None = None,
) -> _Bom:
    """The BOM of kicad-cli's netlist of the root
    sheet, one entry per placed instance, after the sheet tree walked from the root reached
    every sheet, the gate's annotation check finds nothing, and the netlist agrees with the
    placed instances (no reference naming two symbols); otherwise there is no BOM, no BOM file
    from an earlier run is left in ``output_dir``, and the error says why. Field names map as
    kicad_tools' own schematic BOM maps them."""
    from kicad_tools.schema.bom import BOMItem, backfill_footprints_from_pcb

    from boardproof import sheet_tree
    from boardproof import verify_board as gate

    path = output_dir / filename.format(manufacturer=fab_family)
    path.unlink(missing_ok=True)  # a refused BOM must not leave the previous run's file behind
    if not root.is_file():
        return _Bom(error=(
            f"BOM not produced: root schematic not found: {root}. The root is <board>.kicad_sch "
            "unless schematic_path names the root .kicad_sch."
        ))
    tree = sheet_tree.walk(root)  # tree.parsed: this call's parsed sheets, shared below
    report = tree.report()

    def refused(error: str) -> _Bom:
        return _Bom(error=error, tree_report=report)

    if tree.problems:
        return refused(f"BOM not produced: the sheet tree of {root.name} is incomplete: " + "; ".join(tree.problems))
    annotation = gate._annotation_problems_in(root, tree.parsed)  # read only: the gate's own check
    if annotation:
        return refused("BOM not produced: " + "; ".join(annotation))
    try:
        comps = sheet_tree.netlist_components(root)
    except Exception as exc:  # noqa: BLE001 -- evidence-gated
        return refused(Said(f"BOM not produced: kicad-cli netlist export failed: {exc}",
                            owner="BOM not produced: KiCad could not export the netlist"))
    disagreement = sheet_tree.netlist_disagreement(tree, [c["ref"] for c in comps])
    if disagreement:
        return refused("BOM not produced: " + "; ".join(disagreement))

    def field_of(comp: dict, names: tuple[str, ...]) -> str:
        return next((v for k, v in comp["fields"].items() if k.lower() in names and v), "")

    items = [
        BOMItem(
            reference=c["ref"],
            value=c["value"],
            footprint=c["footprint"],
            lib_id=c["lib_id"],
            datasheet=c["datasheet"],
            description=c["description"],
            manufacturer=field_of(c, _MANUFACTURER_FIELDS),
            mpn=field_check.order_value(c["fields"], field_check.MAKER_NUMBER_NAMES),
            lcsc=_lcsc_of(c["fields"]),
            dnp="dnp" in c["properties"],
            in_bom="exclude_from_bom" not in c["properties"],
            on_board="exclude_from_board" not in c["properties"],
        )
        for c in comps
        if not c["ref"].startswith("#")
    ]
    try:
        backfill_footprints_from_pcb(items, pcb_path)
    except Exception:  # noqa: BLE001,S110 -- as kicad_tools does: a blank footprint stays blank
        pass

    replaced: list[dict[str, str]] = []
    in_schematic = {i.reference: i.lcsc for i in items}
    for item in items:
        number = overrides.get(item.reference)
        if number:
            if item.lcsc and item.lcsc != number:
                replaced.append({"reference": item.reference, "schematic": item.lcsc, "override": number})
            item.lcsc = number
    # issue 914: a net tie or mounting hole that has no part number is no part to buy; one with a number stays listed
    bare = _nothing_to_fit(pcb_path)
    footprints = {c["ref"]: c["footprint"] for c in comps}
    nothing: dict[str, str] = {}
    for item in items:
        name, kind = bare.get(item.reference, ("", ""))
        same = footprints.get(item.reference, "").split(":", 1)[-1] == name.split(":", 1)[-1]  # else the board is not the schematic's
        if kind and same and not (item.lcsc or item.mpn or item.dnp):
            item.in_bom = False
            nothing[item.reference] = f"nothing to fit: {kind}, without a part number"
    listed = [i for i in items if not (i.is_virtual or i.dnp)]
    by_lcsc = fab_family == "jlcpcb"  # only JLCPCB's assembler is known to order by the LCSC number
    stop, maker_only, not_compared = _disagreeing(tree, [i for i in listed if i.in_bom], overrides, by_lcsc)
    if stop or not_compared:
        go_on = _go_on(stop, by_lcsc) if stop else "correct the sheets so that every part of the BOM is read, then export again"
        said = "; ".join(f"{r['reference']} ({r['group']}{', variable_not_resolved' if r.get('variable_not_resolved') else ''}): "
                         + ", ".join(f"{n}={v}" for n, v in r["fields"].items()) for r in stop)
        unread = "; ".join(f"{r}: order fields not compared, {why}" for r, why in sorted(not_compared.items()))
        concerned = sorted({r["reference"] for r in stop} | set(not_compared))
        return _Bom(tree_report=report, items=items, nothing=nothing, report={
            **({"order_field_disagreements": stop} if stop else {}),
            **({"parts_not_compared": sorted(not_compared)} if not_compared else {}), "go_on": go_on,
        }, error=Said(
            "BOM not produced: " + "; ".join(filter(None, [
                stop and f"fields of one part name different parts or hold a brace: {said}", unread])) + f". To go on: {go_on}",
            owner=f"no parts list: the order fields of {', '.join(concerned)} do not name one part"))
    # Issue 799: every BOM number that the schematic does not hold, also one that fills an empty field.
    from_override = [{"reference": i.reference, "override": i.lcsc, "schematic": in_schematic[i.reference]}
                     for i in listed if overrides.get(i.reference) and in_schematic[i.reference] != i.lcsc]
    groups = fab_assembly.part_groups(listed)
    try:
        text, added = fab_assembly.bom_csv(groups, columns or fab_family)
    except Exception as exc:  # noqa: BLE001 -- e.g. a fab without a BOM format
        return refused(Said(f"BOM not produced: {exc}", owner=f"BOM not produced ({type(exc).__name__})"))
    path.write_text(text, encoding="utf-8", newline="\n")

    summary: dict[str, Any] = {
        **({"maker_number_warnings": maker_only} if maker_only else {}),
        "lcsc_part_numbers_filled": sum(1 for i in listed if overrides.get(i.reference)),
        "parts_without_part_number": sorted(i.reference for i in listed if not (i.lcsc or i.mpn)),
        "parts_without_lcsc": sorted(i.reference for i in listed if i.mpn and not i.lcsc),
        "not_in_bom": sorted(
            ({"reference": i.reference, "reason": nothing.get(i.reference) or ("dnp" if i.dnp else "exclude_from_bom")}
             for i in items if i.is_virtual or i.dnp),
            key=lambda entry: entry["reference"],
        ),
    }
    unmatched = sorted(set(overrides) - {i.reference for i in listed})
    for key, value in (
        ("lcsc_overrides_unmatched", unmatched),
        ("lcsc_overrides_replaced", replaced),
        ("lcsc_from_overrides", from_override),
        ("bom_columns_added", added),
        ("part_number_conflicts", fab_assembly.part_number_conflicts(groups)),
    ):
        if value:
            summary[key] = value
    return _Bom(path=path, tree_report=report, report=summary, items=items, nothing=nothing)


def _disagreeing(tree: Any, listed: list[Any], overrides: dict[str, str], by_lcsc: bool,
                 ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
    """Issue 930: ``(stop, warn, not_compared)`` for the BOM's parts (``listed``). The raw texts of every unit on the sheets
    are compared, nothing else. ``warn``: maker numbers that differ where the assembler orders by the order number
    (``by_lcsc``) and the part has a C<digits> one. ``not_compared``: reference -> why. A brace in one of these
    fields is a stop. An override settles the order number of its part."""
    parts: dict[str, list[dict[str, str]]] = {i.reference: [] for i in listed}
    project = whole_sheets.read_project(tree)
    for _rel, rows in field_check._walk(project.tree):
        for symbol in rows:
            for reference in set(symbol.refs) & set(parts):
                parts[reference].append(field_check._props(symbol.node))
    not_compared = {ref: "no symbol with this reference was found on the sheets" for ref, units in parts.items() if not units}
    if project.not_read:
        not_compared = {ref: not_compared.get(ref, project.unread_reason) for ref in parts}
    order_names = {n.casefold() for n in field_check.ORDER_GROUPS[0][1]} | {"supplier"}
    for reference in set(overrides) & set(parts):
        parts[reference] = [{k: v for k, v in props.items() if k.casefold() not in order_names} for props in parts[reference]]
    numbered = {i.reference for i in listed if bom_lcsc.LCSC_RE.match(i.lcsc)}
    found = field_check.disagreement_rows(parts)
    ordered = {r["reference"] for r in found if r["group"] == field_check.ORDER_NUMBER}
    warn = [r for r in found if r["group"] == field_check.MAKER_NUMBER and by_lcsc and r["reference"] in numbered - ordered
            and not r.get("variable_not_resolved")]
    stop = [r for r in found if r not in warn]
    return stop, warn, not_compared


def _go_on(stop: list[dict[str, Any]], by_lcsc: bool) -> str:
    """The calls that end a refused BOM, with the references filled in."""
    items = [{**field_check.selector(r["reference"]), "set": dict.fromkeys(
        r["fields"], "<the literal value>" if r.get("variable_not_resolved") else f"<the right {r['group']}>")} for r in stop]
    call = f"set_properties(items={json.dumps(items)}) on the sheet that holds each part, then export again"
    # an override gives the part its order number, so it ends every row here only where the assembler orders by it
    if by_lcsc and not any(r.get("variable_not_resolved") and r["group"] == field_check.MAKER_NUMBER for r in stop):
        overrides = dict.fromkeys((r["reference"] for r in stop), "<the right LCSC number>")
        call += f"; or export again with lcsc_overrides={json.dumps(overrides)}"
    return call


def _nothing_to_fit(pcb_path: Path) -> dict[str, tuple[str, str]]:
    try:
        return fab_assembly.nothing_to_fit(write_layer.load(pcb_path))
    except Exception:  # noqa: BLE001 -- a board that cannot be read proves nothing: every part stays listed
        return {}


@dataclass
class _Cpl:
    path: Path | None = None
    errors: list[str] = field(default_factory=list)
    report: dict[str, Any] = field(default_factory=dict)
    rows: list[Any] = field(default_factory=list)


def _cpl_from_board(
    pcb_path: Path, path: Path, fab_family: str, bom: _Bom, table: dict[str, float] | None,
    offsets: dict[str, list[float]] | None = None,
) -> _Cpl:
    """Write the CPL to ``path``. No file (and none left from an earlier run) when the board's
    tokens cannot be read, the rotation or offset table is ambiguous, or it cannot be matched by
    part number because there is no BOM."""
    path.unlink(missing_ok=True)
    for name, given in (("rotation_corrections", table), ("position_offsets", offsets)):
        if given and bom.path is None:
            return _Cpl(errors=[f"CPL not produced: {name} needs the BOM's part numbers, and there is no BOM"])
    try:
        rows, left_out = fab_assembly.placements(write_layer.load(pcb_path), {i.reference for i in bom.items if i.dnp}, bom.nothing)
        numbers = {i.reference: (i.lcsc, i.mpn) for i in bom.items}
        # the offsets first: they are turned by KiCad's own angle
        rows, position, errors = fab_assembly.offset_positions(rows, offsets, numbers)
        rows, rotation, ambiguous = fab_assembly.correct_rotations(rows, table, numbers)
        errors += ambiguous
        if errors:
            return _Cpl(errors=["CPL not produced: " + e for e in errors])
        text = fab_assembly.cpl_csv(rows, fab_family)
    except Exception as exc:  # noqa: BLE001 -- evidence-gated
        return _Cpl(errors=[Said(f"CPL not produced: {exc}", owner=f"CPL not produced ({type(exc).__name__})")])
    path.write_text(text, encoding="utf-8", newline="\n")
    report: dict[str, Any] = {"rotation": rotation, "position": position, "not_in_cpl": left_out}
    if bom.path is None:
        report["schematic_dnp"] = (
            "unknown: there is no BOM, so only footprints the board itself marks dnp were left out; "
            "a part that is dnp in the schematic alone is in this CPL"
        )
    else:
        in_bom = {i.reference for i in bom.items if not (i.is_virtual or i.dnp)}
        in_cpl = {p.reference for p in rows}
        report["bom_not_in_cpl"] = sorted(in_bom - in_cpl)
        report["cpl_not_in_bom"] = sorted(in_cpl - in_bom)
    return _Cpl(path=path, errors=fab_assembly.reference_problems(rows), report=report, rows=rows)


def build(mcp: MCPServer) -> list[str]:
    mcp.add_tool(
        _export_manufacturing_package,
        name="export_manufacturing_package",
        description=(
            "Export the manufacturing files (gerbers, drill, BOM, CPL) for a PCB in one call, "
            "targeting a manufacturer's expected format (default 'jlcpcb', which produces "
            "JLCPCB's BOM/CPL CSV columns, with MPN and Manufacturer columns added when a part has an MPN). Pass 'lcsc_overrides' (ref -> LCSC "
            "part number, from this project's own sourcing pipeline) to populate the BOM's LCSC "
            "column; lcsc_from_overrides names every part whose BOM number is not the schematic's. "
            "A BOM part whose order-number or maker-number fields hold different values, or a brace (a text variable or expression, "
            "also in Supplier or Supplier Part), gets no BOM, which was written before: go_on names the calls. Except: for jlcpcb, differing "
            "maker numbers beside one C<digits> order number get the BOM and are only warned about (maker_number_warnings). "
            "warnings names those "
            "parts and the parts that are in only one of BOM and placement file (KiCad excludes them separately, so it "
            "can be meant); it also names other files lying beside the Gerber zip, which are not part of it; report them. The BOM has one row per LCSC number (else MPN), value and footprint, split where the parts "
            "name different MPNs (without an LCSC number: different manufacturers); a part with neither number gets "
            "its own row and is listed. A net tie (every pad in net_tie_pad_groups) or a mounting hole (an unplated hole as the only pad; a MountingHole footprint with a "
            "plated or numbered pad only when the board marks it exclude_from_bom and exclude_from_pos_files) without a part number "
            "is left out of both files and named in not_in_bom and not_in_cpl. "
            "'rotation_corrections' (LCSC number, MPN or footprint-name pattern -> degrees) corrects CPL "
            "rotations: none are built in, and uncorrected ones are listed and unverified against the fab. "
            "'position_offsets' (same keys -> [x, y] in mm) names the point of the footprint the fab places, from the footprint's "
            "origin in the footprint editor's frame (x right, y down, 0 degrees, seen from the top; the export turns and mirrors it "
            "with the part). It replaces the position written otherwise: KiCad's, or for a through-hole part the centre of its pads. "
            "position lists every part not at KiCad's position, and unused keys. An ambiguous key of either table writes no CPL. "
            "subtract_soldermask=true cuts the silkscreen where the solder mask is open; the result names the setting. "
            + kicad_cli.PRL_SENTENCE + " "
            "After the files it runs the checks of run_pre_order_check on them and on the board (tell_the_owner in the answer: "
            "pass on every entry; no finding stops the export or changes its status) and writes boardproof_report.html beside "
            "the files, a page for the owner: report names it: tell the owner to open it. The checks end after 5 minutes; "
            "then checks_incomplete names what did not run; run_pre_order_check has no such limit. run_checks=false skips "
            "them, and the page says that nothing was checked. "
            "check_report=true takes no other option, leaves the folder as it is and says whether that page is for this board file and these order files: "
            "matches, does_not_match or incomplete, by file name; matches is no statement about the board. "
            "Never call this once per output format. It refuses a board whose stored zone "
            "fill a fresh refill does not confirm; no finding of the checks holds the files back: the "
            "files are written for any board that loads, unrouted or failing DRC included, and "
            "status 'ok' means only that the export reported no errors. Run verify_board first: "
            "only its "
            "PASS may be reported as routed or done (the `gate` field shows its last verdict "
            "for this file); pcb_check_manufacturability compares the board's rules with the "
            "fab's limits."
        ),
        annotations={
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
    )
    _fab_rule_tools(mcp)
    _pre_order_tool(mcp)
    return ["export_manufacturing_package", "propose_fab_rules", "confirm_fab_rules", "check_fab_rules",
            "run_pre_order_check"]


_NO_LIST = "The list of what you have to be told is missing: ask your assistant for the answer of this run."


def _pre_order_tool(mcp: MCPServer) -> None:
    from boardproof import pre_order_check, progress

    def run_pre_order_check(
        pcb_path: str,
        output_dir: str,
        parity: Literal["required", "not_applicable"],
        parity_reason: str | None = None,
        baseline_path: str | None = None,
        manufacturer: str = "jlcpcb",
        layer_count: int | None = None,
        copper_weight_oz: float | None = None,
        config_id: str | None = None,
        schematic_path: str | None = None,
        order_files_dir: str | None = None,
        lcsc_overrides: dict[str, str] | None = None,
        rotation_corrections: dict[str, Annotated[float, Field(strict=True)]] | None = None,
        position_offsets: dict[str, _Offset] | None = None,
        subtract_soldermask: Annotated[bool, Field(strict=True)] = False,
        order_file_names: dict[str, str] | None = None,
        power_nets: list[str] | None = None,
        not_applicable: dict[str, str] | None = None,
        not_decoupling: dict[str, str] | None = None,
        time_limit_s: int | None = None,
        detail: bool = False,
        ctx: Context | None = None,
    ) -> dict:
        board_sha = _board_sha(pcb_path)  # before any check reads the board
        told: list[list] = []
        token = owner_report.FULL_SINK.set(told)
        try:
            result = pre_order_check.run_pre_order_check(
                pcb_path, output_dir, parity=parity, parity_reason=parity_reason, baseline_path=baseline_path,
                manufacturer=manufacturer, layer_count=layer_count, copper_weight_oz=copper_weight_oz, config_id=config_id,
                schematic_path=schematic_path, order_files_dir=order_files_dir, lcsc_overrides=lcsc_overrides,
                rotation_corrections=rotation_corrections, position_offsets=position_offsets, subtract_soldermask=subtract_soldermask,
                order_file_names=order_file_names, power_nets=power_nets, not_applicable=not_applicable,
                not_decoupling=not_decoupling, time_limit_s=time_limit_s, detail=True, progress=progress.sender(ctx), also_short=True,
            )  # every item and the default items, from one run of the checks: answer below picks
        finally:
            owner_report.FULL_SINK.reset(token)
        if "items" not in result:  # a refusal: nothing ran and nothing was written
            return result
        out = Path(output_dir)
        content = order_report.Content(
            verdict=result["items"].get("board_gate", {}).get("verdict"), told=told,
            entries=owner_report.every_entry(result[owner_report.KEY]) if owner_report.KEY in result else [_NO_LIST],
            not_checked=[owner_report.owner_form(t) for t in result.get("not_checked", [])])
        files = [p for p in out.rglob("*") if p.is_file() and p.name != order_report.NAME]
        return {**result, **_report(pcb_path, out, board_sha, files, content,
                                    [schematic_path, baseline_path, order_files_dir and Path(order_files_dir) / "x"])}

    def answer(result: dict, arguments: dict) -> dict:
        return pre_order_check.tool_answer(result, detail=arguments.get("detail") is True,
                                           project=Path(arguments["pcb_path"]).parent)

    run_pre_order_check.finish_answer = answer  # type: ignore[attr-defined]  # after the gate field (gate_state)
    mcp.add_tool(
        run_pre_order_check,
        name="run_pre_order_check",
        description=(
            "The checks before a board is ordered, in one call; no design file of the project is written, the fresh order files go to "
            "output_dir (a new or empty folder outside the project). " + kicad_cli.PRL_SENTENCE + " "
            "It writes boardproof_report.html into output_dir, a page for the owner with every entry of tell_the_owner, the "
            "verdict and pictures; report names it: tell the owner to open it with a double click. "
            "tell_the_owner, near the top, is what the owner has to be told before the board is ordered, one sentence per entry: "
            "pass on every entry; an empty or short list is no go-ahead for an order. "
            "Items: board_gate (a full verify_board run with your "
            "parity, parity_reason, baseline_path from pin_rule_baseline, and time_limit_s; only its PASS counts for the board; "
            "it also warns of footprint keepouts and zones that are not where the library footprint puts them, and of those not checked), "
            "schematic_check (check_project: connectivity and ERC of the sheet tree; an ERC check that reports errors and is switched off makes it incomplete), "
            "vias_in_pads (check_vias_in_pads: holes in soldered pads, for example an open via under paste), "
            "bom_fields (check_bom_against_lcsc, plus parts with neither LCSC number nor MPN; incomplete when the values of parts with one LCSC number "
            "are proven neither equal nor different), silkscreen_minimums (visible "
            "texts below the manufacturer's text height or stroke), decoupling_distance (check_decoupling_placement; name "
            "further supply nets in power_nets; not_decoupling ({capacitor: what it belongs to}, for example the input capacitors of a "
            "half bridge) lists those capacitors as left out instead of judging them, and then every IC supply pin on their nets must "
            "still have another capacitor near it; a bulk capacitor of another part (47 uF or more, far from every IC, nearer an L, Q, D or J) is counted and named, not judged; where a net has a flagged capacitor and more than one, measured_against says which pin each was measured to; otherwise see nearest in capacitors), fab_limits (board size, non-plated and largest plated drills, via hole spacing, solder mask bridge, via kinds, measured on the board against the fab's limits), copper_to_edge (copper past the outline, stored copper closer to it than the fab's figure, KiCad's edge clearance findings, the "
            "board's edge rule against the manufacturer's figure), revision_marking (the title block revision is missing in "
            "the silkscreen texts, or a file name carries another version or a number that may be one), order_files (export_manufacturing_package: "
            "Gerber zip with drill files, BOM, CPL; lcsc_overrides, rotation_corrections, position_offsets and subtract_soldermask as there), order_files_match "
            "(the fresh files against the existing ones in order_files_dir, by file name, zip members included, ignoring "
            "dates and the project id's name and GUID; a file it cannot compare or place makes it incomplete; files from another drill/place origin match only when every "
            "Gerber, drill and placement file is shifted by the same offset, which origin_offset_mm gives: always report it; a BOM or placement file "
            "with other columns than the fresh one is compared part by part (compared_by_part, differences by reference and the columns not compared), "
            "a placement file only when Gerber and drill are equal or shifted as a whole; order_file_names ({'bom': file name, 'placement': file name}) names an existing "
            "BOM or placement file that has another name than the fresh one; pass subtract_soldermask as the existing Gerbers were exported, "
            "otherwise their silkscreen is a difference), part_review (to judge, never a blocker: parts marked DNP and parts the board excludes "
            "from both parts list and position files without DNP (of both, only footprints on two or more connected nets that are no net tie; the rest is only counted), and a capacitor C<number> exactly 1000 times below the value that most "
            "capacitors on the same two nets have; resistors and other parts are not compared; also the parts whose footprint "
            "names no 3D model that is drawn, left out: net ties, mounting holes and fiducials excluded from the BOM, test points and drawings without pads excluded from BOM and position files), "
            "polarity (polarised parts to look at, one reason each: a capacitor's plus pad or a "
            "diode the wrong way round going by the net names, a footprint mark on the other pad than the symbol's pin name says, no "
            "direction visible on the silkscreen; only a K, A, + or - text, a drawn + or a diode's bar counts as a footprint mark; "
            "incomplete, with one sentence that counts them by reason, where parts could not be judged). Each item has a state, best to worst: not_applicable and "
            "no_findings, warnings, incomplete (it could not run or prove its point), findings. order, the first field, "
            "says what stands against ordering (not yet: ...) or that no blocker was found; it is never a yes. small_or_to_judge and "
            "not_known list every further point, under the item's title. Report every item that is not "
            "no_findings with its points; the item's own reasons repeat them only with detail=true. no_findings is not a full fab check; the answer's not_checked names what was not looked at: "
            + "; ".join(pre_order_check.NOT_CHECKED) + ". not_applicable ({item: reason}) can leave out only "
            "schematic_check, vias_in_pads (only where no pad could be checked), decoupling_distance and order_files_match, and only where the check finds nothing that contradicts it (decoupling_distance with shared nets it cannot class: warnings). "
            "parity not_applicable is a warning of its own, and incomplete when schematic_path names a schematic. "
            "layer_count defaults to the board's own; copper_weight_oz to the heaviest the board's stackup states or the next heavier with figures, else 1 (copper_weight says which); config_id names a manufacturer rule set, as in "
            "get_manufacturer_design_rules (required for eurocircuits). Without detail=true long lists are cut, each with its count; "
            "The answer stays under 40,000 characters: what is cut is named in truncated and written in full to the file full_lists.path. Takes as long as verify_board plus one "
            "zone refill and the export; sends verify_board's progress notifications."
        ),
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    )


_FAB_LIMITS = (
    "A custom rule REPLACES the board setup minimum (and for clearance every net class clearance) for the items "
    "it matches, so a fab value below what the board's .kicad_pro already demands is left out (not_written, "
    "reason board_stricter), never written as a loosening. A profile value the fab does not publish, or one "
    "marked DERIVED, NOT STATED or ASSUMED, is left out too (reason unverified). No creepage rule is written. "
    "The rule set is for the heaviest outer copper the board's stackup states (copper_weight_basis), as in "
    "pcb_check_manufacturability; a lighter copper_weight_oz is refused."
)


def _fab_rule_tools(mcp: MCPServer) -> None:
    from boardproof import fab_rules

    def propose_fab_rules(
        pcb_path: str,
        manufacturer: str,
        layer_count: int | None = None,
        copper_weight_oz: float | None = None,
        config_id: str | None = None,
        output_dir: str | None = None,
    ) -> dict:
        return fab_rules.propose_fab_rules(
            pcb_path, manufacturer, layer_count=layer_count, copper_weight_oz=copper_weight_oz,
            config_id=config_id, output_dir=output_dir,
        )

    def confirm_fab_rules(pcb_path: str, revision_token: str) -> dict:
        return fab_rules.confirm_fab_rules(pcb_path, revision_token)

    def check_fab_rules(
        pcb_path: str,
        manufacturer: str,
        layer_count: int | None = None,
        copper_weight_oz: float | None = None,
        config_id: str | None = None,
    ) -> dict:
        return fab_rules.check_fab_rules(
            pcb_path, manufacturer, layer_count=layer_count, copper_weight_oz=copper_weight_oz, config_id=config_id
        )

    mcp.add_tool(
        propose_fab_rules,
        name="propose_fab_rules",
        description=(
            "Dry run: all of a manufacturer's published fabrication limits (list_manufacturer_profiles) as custom "
            "rules in ONE managed block of the board's .kicad_dru, right after its (version N) line, each rule with "
            "a comment naming the profile field, source page and fetch date. Hand-written rules are kept byte for "
            "byte and, coming later, win for the items they match. " + _FAB_LIMITS + " Writes nothing; returns a "
            "revision_token for confirm_fab_rules. " + rule_files.SENTENCE + " Incomplete, with the reason and no "
            "token, when the .kicad_pro states a value KiCad is not shown to apply as written: what the board already "
            "demands is then not known."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
    mcp.add_tool(
        confirm_fab_rules,
        name="confirm_fab_rules",
        description=(
            "Apply a propose_fab_rules proposal: writes a NEW project revision (the original is untouched) whose "
            ".kicad_dru carries the fab rules, then reloads it, compares every rule and runs kicad-cli DRC on a copy "
            "to check that KiCad loads the file (KiCad silently ignores a whole rules file with one defect); a mismatch "
            "returns ok false with code write_not_verified and leaves nothing behind. Changed rules void every "
            "earlier verdict: run verify_board on the new revision. " + write_layer.LOCK_SENTENCE
        ),
        annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    )
    mcp.add_tool(
        check_fab_rules,
        name="check_fab_rules",
        description=(
            "Read-only: compare a board's .kicad_dru with a manufacturer profile. Lists for every fab limit whether "
            "the file has a rule of that constraint and condition (matches, differs or missing). KiCad uses the last "
            "matching rule, so a later rule below the fab value makes it differs (same or no condition) or unknown "
            "(another condition, whose overlap is not judged), never matches; a later rule of that constraint "
            "with a severity other than error makes it unknown. Also lists every rule whose minimum "
            "lies below the fab floor for its condition, file defects, and the "
            "profile values not checked because they are unverified. Checks the rules file only; board setup and "
            "net classes are pcb_check_manufacturability's. Not a verdict on the board (verify_board is)."
        ),
        annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    )
