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

Panelization (P5-02, added 2026-09-04) is delegated to **KiKit**
(https://github.com/yaqwsx/KiKit). License re-confirmed **MIT** three
independent ways before depending on it, per this project's standing
policy after being burned by `kiutils` (GPLv3), `easyeda2kicad`
(AGPL-3.0) and Freerouting (GPLv3):
  1. `gh api repos/yaqwsx/KiKit --jq .license.spdx_id` -> `MIT`
  2. the PyPI wheel's own METADATA classifier
     `License :: OSI Approved :: MIT License`
  3. the verbatim MIT text in the wheel's `kikit-1.8.1.dist-info/LICENCE`
     ("Copyright (c) 2020 Jan Mrazek").
MIT would permit importing KiKit directly (unlike the copyleft tools,
which must stay subprocess-isolated) -- but it is **not importable from
this project's interpreter**, for a purely technical reason:

  KiKit imports `pcbnew`, KiCad's own SWIG Python binding, which ships
  only inside KiCad's bundled interpreter and is not on PyPI. This repo
  runs on a standalone CPython 3.13; KiCad 10.0.5's bundled interpreter
  is CPython 3.11. So `pip install kikit` into our venv would install a
  package that cannot import. KiKit must be installed into KiCad's own
  Python (`"C:/Program Files/KiCad/<ver>/bin/python.exe" -m pip install
  kikit` on Windows -- which lands the `kikit` console script in
  `~/Documents/KiCad/<ver>/3rdparty/Python311/Scripts/`, a directory
  that is NOT on PATH) and driven as a subprocess. Hence the
  `find_kikit()` discovery below follows the same shape as
  `kicad_cli.find_kicad_cli()`: `KIKIT_PATH` env override -> PATH ->
  platform-specific glob fallback, matching `KICAD_CLI_PATH` /
  `NGSPICE_PATH` / `JAVA_PATH` / `FREEROUTING_JAR_PATH`.

Because of this, KiKit deliberately is NOT a `pyproject.toml` dependency
-- adding it there would install a broken copy into our venv. It is an
optional external tool, like Freerouting and ngspice.

Verified for real on 2026-09-04 with KiKit 1.8.1 + KiCad 10.0.5:
  * `simple_led`, 2x2 grid, mousebites: 3 source footprints -> 12 board
    footprints (3 x 4) + 32 `KiKit_MB_*` mousebite marker footprints.
  * `golden_attiny1616_board`, 2x3 grid, V-cuts + 5 mm frame + 3 tooling
    holes + 3 fiducials: 6 source footprints -> 36 board footprints
    (6 x 6) + 9 `KiKit_*` auxiliary footprints (3 `KiKit_TO_*` tooling,
    6 `KiKit_FID_[TB]_*` fiducials). Real `kicad-cli pcb drc`: source
    0 violations / 11 unconnected, panel 0 violations / 66 unconnected
    -- exactly 11 x 6, i.e. the panel introduced no new DRC problems.
All KiKit option names/enums used below were read out of KiKit's own
`panelize_ui_sections.py` and a `--dump`ed resolved preset, not guessed.
"""

from __future__ import annotations

import glob as _glob
import os
import shutil
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from pydantic import Field

from boardproof import fab_assembly, kicad_cli, outside_changes, rule_files, write_layer
from boardproof.kicad_cli import ensure_kicad_cli_on_path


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
        return {"status": "incomplete", "reason": f"failed to load PCB: {exc}"}

    refusal = _unconfirmed_fill(pcb_path)
    if refusal:
        return refusal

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
        return {"status": "incomplete", "reason": f"export failed: {exc}"}

    errors: list[str] = list(getattr(result, "errors", []) or [])
    gerbers = None
    try:
        gerbers = _export_gerbers(pcb_path, output_dir / config.gerbers_subdir, pkg.fab_family, subtract_soldermask)
    except Exception as exc:  # noqa: BLE001 -- evidence-gated
        errors.append(f"Gerber generation failed: {exc}")
    if kicad_cli_reason:
        errors.append(f"kicad-cli resolution: {kicad_cli_reason}")

    bom = _bom_from_root(root, pcb_path, output_dir, pkg.fab_family, config.bom_filename, lcsc_overrides or {})
    if bom.error:
        errors.append(bom.error)
    cpl = _cpl_from_board(pcb_path, output_dir / config.pnp_filename.format(manufacturer=pkg.fab_family),
                          pkg.fab_family, bom, rotation_corrections, position_offsets)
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
    if warnings := _export_warnings(response):
        response["warnings"] = warnings
    if errors:
        response["errors"] = errors
    return response


def _export_warnings(response: dict[str, Any]) -> list[str]:
    """Issue 799: sentences that name what an order from these files would not show by itself."""
    overridden = [row["reference"] for row in response.get("lcsc_from_overrides", [])]
    return [f"{len(names)} {what}: {', '.join(n or '(none)' for n in names)}" for names, what in (
        (overridden, "part number(s) in the BOM come from lcsc_overrides, not from the schematic (lcsc_from_overrides)"),
        (response.get("cpl_not_in_bom"), "part(s) are in the placement file but not in the BOM"),
        (response.get("bom_not_in_cpl"), "part(s) are in the BOM but not in the placement file"),
    ) if names]


def _export_gerbers(pcb_path: Path, folder: Path, fab_family: str, subtract_soldermask: bool) -> Path:
    """The zip of Gerber and drill files with the fab's preset of kicad_tools. Called here and not by ``AssemblyPackage``, which
    drops every Gerber option of the caller for a fab with a preset (issue 705)."""
    from kicad_tools.export.gerber import MANUFACTURER_PRESETS, GerberConfig, GerberExporter

    preset = MANUFACTURER_PRESETS.get(fab_family)
    config = replace(preset.config if preset else GerberConfig(), subtract_soldermask=subtract_soldermask)
    return GerberExporter(pcb_path).export(config, folder)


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


_LCSC_FIELDS = ("lcsc", "lcsc_pn", "lcsc part", "lcsc part #", "lcsc#", "jlc", "jlcpcb", "jlcpcb part", "jlcpcb part #")
_MPN_FIELDS = ("mpn", "mfr_pn", "manufacturer_pn", "pn")
_MANUFACTURER_FIELDS = ("manufacturer", "mfr", "mfg")


def _lcsc_of(fields: dict[str, str]) -> str:
    """The LCSC part number among a symbol's fields; "Supplier Part" counts only when "Supplier" is LCSC (issue 473)."""
    lower = {k.lower(): v for k, v in fields.items() if v}
    found = next((lower[n] for n in _LCSC_FIELDS if n in lower), "")
    return found or (lower.get("supplier part", "") if lower.get("supplier", "").strip().lower() == "lcsc" else "")


@dataclass
class _Bom:
    path: Path | None = None
    error: str | None = None
    tree_report: dict[str, Any] = field(default_factory=dict)
    report: dict[str, Any] = field(default_factory=dict)
    items: list[Any] = field(default_factory=list)  # every netlist part, excluded ones too


def _bom_from_root(
    root: Path, pcb_path: Path, output_dir: Path, fab_family: str, filename: str, overrides: dict[str, str]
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
        return refused(f"BOM not produced: kicad-cli netlist export failed: {exc}")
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
            mpn=field_of(c, _MPN_FIELDS),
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
    listed = [i for i in items if not (i.is_virtual or i.dnp)]
    # Issue 799: every BOM number that the schematic does not hold, also one that fills an empty field.
    from_override = [{"reference": i.reference, "override": i.lcsc, "schematic": in_schematic[i.reference]}
                     for i in listed if overrides.get(i.reference) and in_schematic[i.reference] != i.lcsc]
    groups = fab_assembly.part_groups(listed)
    try:
        text, added = fab_assembly.bom_csv(groups, fab_family)
    except Exception as exc:  # noqa: BLE001 -- e.g. a fab without a BOM format
        return refused(f"BOM not produced: {exc}")
    path.write_text(text, encoding="utf-8", newline="\n")

    summary: dict[str, Any] = {
        "lcsc_part_numbers_filled": sum(1 for i in listed if overrides.get(i.reference)),
        "parts_without_part_number": sorted(i.reference for i in listed if not (i.lcsc or i.mpn)),
        "parts_without_lcsc": sorted(i.reference for i in listed if i.mpn and not i.lcsc),
        "not_in_bom": sorted(
            ({"reference": i.reference, "reason": "dnp" if i.dnp else "exclude_from_bom"}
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
    return _Bom(path=path, tree_report=report, report=summary, items=items)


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
        rows, left_out = fab_assembly.placements(write_layer.load(pcb_path), {i.reference for i in bom.items if i.dnp})
        numbers = {i.reference: (i.lcsc, i.mpn) for i in bom.items}
        # the offsets first: they are turned by KiCad's own angle
        rows, position, errors = fab_assembly.offset_positions(rows, offsets, numbers)
        rows, rotation, ambiguous = fab_assembly.correct_rotations(rows, table, numbers)
        errors += ambiguous
        if errors:
            return _Cpl(errors=["CPL not produced: " + e for e in errors])
        text = fab_assembly.cpl_csv(rows, fab_family)
    except Exception as exc:  # noqa: BLE001 -- evidence-gated
        return _Cpl(errors=[f"CPL not produced: {exc}"])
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


# --------------------------------------------------------------------------
# Panelization (P5-02) -- KiKit subprocess wrapper
# --------------------------------------------------------------------------


class KikitError(RuntimeError):
    """Raised when the KiKit executable can't be found."""


_KIKIT_INSTALL_HINT = (
    "KiKit (MIT, https://github.com/yaqwsx/KiKit) is not installed. It cannot be "
    "installed into this project's venv, because it imports `pcbnew`, which ships only "
    "inside KiCad's own bundled Python. Install it into KiCad's interpreter instead -- "
    'Windows: `"C:/Program Files/KiCad/<version>/bin/python.exe" -m pip install kikit`; '
    "Linux/macOS: run `pip install kikit` with the Python that can `import pcbnew`. "
    "Then either add the resulting `kikit` script's directory to PATH or set KIKIT_PATH "
    "to the executable."
)


def _kikit_candidate_globs() -> list[str]:
    """Platform-specific fallback locations for the `kikit` executable.

    On Windows, `pip install kikit` under KiCad's bundled interpreter puts
    the console script under the *user's* KiCad 3rdparty dir (confirmed
    with KiCad 10.0: `~/Documents/KiCad/10.0/3rdparty/Python311/Scripts/`),
    which pip itself warns is not on PATH -- so PATH lookup alone is not
    enough and this fallback is load-bearing, not defensive padding.
    """
    home = Path.home()
    if sys.platform == "win32":
        return [
            str(home / "Documents/KiCad/*/3rdparty/Python*/Scripts/kikit.exe"),
            "C:/Program Files/KiCad/*/bin/Scripts/kikit.exe",
            "C:/Program Files/KiCad/*/bin/kikit.exe",
        ]
    if sys.platform == "darwin":
        return [
            str(home / "Library/Application Support/kicad/*/3rdparty/Python*/bin/kikit"),
            "/Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/*/bin/kikit",
        ]
    return [
        str(home / ".local/share/kicad/*/3rdparty/Python*/bin/kikit"),
        str(home / ".local/bin/kikit"),
    ]


def find_kikit() -> Path:
    """Resolve the KiKit executable.

    Resolution order matches `kicad_cli.find_kicad_cli()`: the
    ``KIKIT_PATH`` env override, then PATH, then platform-specific globs.
    """
    env_override = os.environ.get("KIKIT_PATH")
    if env_override:
        path = Path(env_override)
        if path.is_file():
            return path
        raise KikitError(f"KIKIT_PATH={env_override!r} does not point to a file")

    which = shutil.which("kikit")
    if which:
        return Path(which)

    for pattern in _kikit_candidate_globs():
        matches = sorted(_glob.glob(pattern), reverse=True)  # newest KiCad version first
        if matches:
            return Path(matches[0])

    raise KikitError(_KIKIT_INSTALL_HINT)


def kikit_version(kikit_path: Path | None = None) -> str | None:
    """Return KiKit's reported version, or None if it can't be queried."""
    try:
        exe = kikit_path or find_kikit()
        proc = subprocess.run(
            [str(exe), "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=False, timeout=120,
        )
    except Exception:  # noqa: BLE001 -- purely informational
        return None
    return (proc.stdout or proc.stderr).strip() or None


def _param_list(params: dict[str, Any]) -> str:
    """Render KiKit's `key: value; key: value` PARAMETER_LIST syntax."""
    return "; ".join(f"{k}: {v}" for k, v in params.items() if v is not None)


# Enum values read directly out of KiKit 1.8.1's own panelize_ui_sections.py
# (SChoice declarations), not guessed from documentation.
_SEPARATION_TYPES = ("mousebites", "vcuts")
_FRAMING_TYPES = ("none", "railstb", "railslr", "frame", "tightframe")
_TOOLING_TYPES = ("none", "3hole", "4hole")
_FIDUCIAL_TYPES = ("none", "3fid", "4fid")
_SIDECAR_SUFFIXES = (".kicad_pro", ".kicad_prl", ".kicad_dru")


def panelize_board(
    pcb_path: str | Path,
    output_path: str | Path,
    *,
    rows: int = 2,
    cols: int = 2,
    hspace_mm: float = 2.0,
    vspace_mm: float = 2.0,
    separation: str = "mousebites",
    tab_width_mm: float = 3.0,
    tab_count: int = 1,
    mousebite_drill_mm: float = 0.5,
    mousebite_spacing_mm: float = 1.0,
    mousebite_offset_mm: float = 0.2,
    vcut_layer: str = "Cmts_User",
    vcut_clearance_mm: float = 0.0,
    framing: str = "none",
    frame_width_mm: float = 5.0,
    frame_space_mm: float = 3.0,
    tooling: str = "none",
    tooling_hole_size_mm: float = 1.5,
    tooling_offset_mm: float = 2.5,
    fiducials: str = "none",
    fiducial_copper_size_mm: float = 1.0,
    fiducial_opening_mm: float = 1.0,
    fiducial_hoffset_mm: float = 5.0,
    fiducial_voffset_mm: float = 2.5,
    run_drc: bool = True,
    timeout_s: int = 900,
) -> dict[str, Any]:
    """Panelize a single board into an rows x cols grid panel via KiKit, in
    one fully-parameterized call -- never one knob per call.

    Evidence-gated in the strongest sense this project uses: a zero exit
    code is NOT treated as success. After KiKit runs, the resulting panel
    is loaded back through `kicad_tools` and its footprints counted; the
    call only reports `status: "ok"` if the panel actually contains
    `rows * cols` copies of every source footprint. Real DRC
    (`kicad-cli pcb drc`, KiCad's own engine, not the gate -- see archived backlog
    P1-14) is run on both the source board and the panel so the caller can
    see whether panelization introduced new violations, rather than
    inheriting the source board's pre-existing ones.

    If KiKit isn't installed, this returns `status: "incomplete"` with
    install instructions and produces no output file -- it never copies
    the source board through and calls it a panel.

    Refuses with file_open_in_kicad, naming the lock file, while KiCad holds a lock file for a file
    it would write; close the file in KiCad, then retry.
    """
    pcb_path = Path(pcb_path)
    output_path = Path(output_path)

    if not pcb_path.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    if rows < 1 or cols < 1:
        return {"status": "incomplete", "reason": f"rows/cols must be >= 1, got {rows}x{cols}"}
    if separation not in _SEPARATION_TYPES:
        return {
            "status": "incomplete",
            "reason": f"separation must be one of {list(_SEPARATION_TYPES)}, got {separation!r}",
        }
    for name, value, allowed in (
        ("framing", framing, _FRAMING_TYPES),
        ("tooling", tooling, _TOOLING_TYPES),
        ("fiducials", fiducials, _FIDUCIAL_TYPES),
    ):
        if value not in allowed:
            return {
                "status": "incomplete",
                "reason": f"{name} must be one of {list(allowed)}, got {value!r}",
            }

    # Issue 480: KiKit saves the panel with pcbnew, which writes default rules when the source has none.
    if refused := rule_files.refusal(pcb_path, "panelizing"):
        return refused

    try:  # first, before KiKit is looked up: it also writes the project sidecars beside the panel
        write_layer.check_writable(output_path, output_path.with_suffix(".kicad_pro"))
    except write_layer.WriteLayerError as exc:
        return write_layer.lock_refusal_result(exc)

    try:
        kikit = find_kikit()
    except KikitError as exc:
        return {"status": "incomplete", "reason": str(exc)}

    # KiKit runs on KiCad's own interpreter and touches KiCad libraries; and
    # kicad_tools' Windows kicad-cli discovery gap bites here too (this
    # project has hit it four separate times). Non-fatal -- report, don't abort.
    try:
        ensure_kicad_cli_on_path()
    except Exception as exc:  # noqa: BLE001
        kicad_cli_reason = str(exc)
    else:
        kicad_cli_reason = None

    try:
        source_refs = _footprint_refs(pcb_path)
    except Exception as exc:  # noqa: BLE001
        return {"status": "incomplete", "reason": f"failed to load source PCB: {exc}"}

    cuts: dict[str, Any]
    if separation == "mousebites":
        cuts = {
            "type": "mousebites",
            "drill": f"{mousebite_drill_mm}mm",
            "spacing": f"{mousebite_spacing_mm}mm",
            "offset": f"{mousebite_offset_mm}mm",
        }
    else:
        cuts = {
            "type": "vcuts",
            "layer": vcut_layer,
            "clearance": f"{vcut_clearance_mm}mm",
        }

    args: list[str] = [
        "panelize",
        "-l",
        _param_list(
            {
                "type": "grid",
                "rows": rows,
                "cols": cols,
                "hspace": f"{hspace_mm}mm",
                "vspace": f"{vspace_mm}mm",
            }
        ),
        "-t",
        _param_list(
            {
                "type": "fixed",
                "hcount": tab_count,
                "vcount": tab_count,
                "hwidth": f"{tab_width_mm}mm",
                "vwidth": f"{tab_width_mm}mm",
            }
        ),
        "-c",
        _param_list(cuts),
    ]
    if framing != "none":
        args += [
            "-r",
            _param_list(
                {
                    "type": framing,
                    "width": f"{frame_width_mm}mm",
                    "space": f"{frame_space_mm}mm",
                }
            ),
        ]
    if tooling != "none":
        args += [
            "-o",
            _param_list(
                {
                    "type": tooling,
                    "size": f"{tooling_hole_size_mm}mm",
                    "hoffset": f"{tooling_offset_mm}mm",
                    "voffset": f"{tooling_offset_mm}mm",
                }
            ),
        ]
    if fiducials != "none":
        args += [
            "-f",
            _param_list(
                {
                    "type": fiducials,
                    "coppersize": f"{fiducial_copper_size_mm}mm",
                    "opening": f"{fiducial_opening_mm}mm",
                    "hoffset": f"{fiducial_hoffset_mm}mm",
                    "voffset": f"{fiducial_voffset_mm}mm",
                }
            ),
        ]
    args += [str(pcb_path), str(output_path)]

    output_path.parent.mkdir(parents=True, exist_ok=True)
    command = [str(kikit), *args]
    try:
        with outside_changes.running(*outside_changes.with_rules([str(output_path)])):
            proc = subprocess.run(
                command, capture_output=True, text=True, encoding="utf-8",
                errors="replace", check=False, timeout=timeout_s,
            )
    except subprocess.TimeoutExpired:
        return {
            "status": "incomplete",
            "reason": f"kikit panelize timed out after {timeout_s}s",
            "command": command,
        }
    except Exception as exc:  # noqa: BLE001
        return {"status": "incomplete", "reason": f"kikit panelize failed to run: {exc}"}

    if proc.returncode != 0 or not output_path.is_file():
        return {
            "status": "incomplete",
            "reason": (
                f"kikit panelize failed (exit {proc.returncode}).\n"
                f"stdout: {proc.stdout.strip()}\nstderr: {proc.stderr.strip()}"
            ),
            "command": command,
        }

    # ---- Real verification: a zero exit code proves nothing ----
    try:
        panel_refs = _footprint_refs(output_path)
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "incomplete",
            "reason": f"kikit exited 0 but the panel could not be loaded back: {exc}",
            "panel_path": str(output_path),
            "command": command,
        }

    boards = rows * cols
    # KiKit's own auxiliary footprints (mousebite markers KiKit_MB_*, tooling
    # holes KiKit_TO_*, fiducials KiKit_FID_[TB]_*) are all `KiKit_`-prefixed --
    # confirmed on real output; they must not count toward the board multiple.
    aux = [r for r in panel_refs if r.startswith("KiKit")]
    board_fps = [r for r in panel_refs if not r.startswith("KiKit")]
    expected = len(source_refs) * boards
    multiple_ok = len(board_fps) == expected

    verification: dict[str, Any] = {
        "source_footprints": len(source_refs),
        "expected_board_footprints": expected,
        "panel_board_footprints": len(board_fps),
        "kikit_auxiliary_footprints": len(aux),
        "footprint_multiple_ok": multiple_ok,
    }

    warnings: list[str] = []
    if kicad_cli_reason:
        warnings.append(f"kicad-cli resolution: {kicad_cli_reason}")
    if not multiple_ok:
        warnings.append(
            f"panel contains {len(board_fps)} board footprints, expected "
            f"{len(source_refs)} x {boards} = {expected}"
        )

    if run_drc:
        drc = _drc_pair(pcb_path, output_path)
        verification["drc"] = drc
        if drc.get("status") != "complete":
            warnings.append(f"DRC did not complete: {drc.get('reason')}")
        elif more := _more_than_inherited(drc, boards):
            warnings.append(
                "panel has more DRC violations than it inherits from the source board: "
                + ", ".join(f"{k} {n}, inherited {drc['source_by_type'].get(k, 0) * boards}" for k, n in sorted(more.items()))
            )

    sidecars = [
        str(p)
        for suffix in _SIDECAR_SUFFIXES
        if (p := output_path.with_suffix(suffix)).is_file()
    ]

    return {
        "status": "ok" if not warnings else "partial",
        **({"warnings": warnings} if warnings else {}),
        "panel_path": str(output_path),
        "boards": boards,
        "layout": {
            "rows": rows,
            "cols": cols,
            "hspace_mm": hspace_mm,
            "vspace_mm": vspace_mm,
            "separation": separation,
            "framing": framing,
            "tooling": tooling,
            "fiducials": fiducials,
        },
        "verification": verification,
        "sidecar_files": sidecars,
        "kikit_path": str(kikit),
        "kikit_version": kikit_version(kikit),
        "command": command,
    }


def _footprint_refs(pcb_path: Path) -> list[str]:
    """Reference designators of every footprint on a board, via kicad_tools.

    Deliberately goes through `kicad_tools` rather than reading the
    `.kicad_pcb` as text -- same rule as every other board access here.
    """

    return [fp.reference for fp in write_layer.load_pcb(pcb_path).footprints]


def _more_than_inherited(drc: dict, boards: int) -> dict[str, int]:
    """The violation types of which the panel has more than its copies of the source board account for. Per type, not one total; not finding
    by finding, because the panel's items have new uuids, net names and places."""
    return {k: n for k, n in drc["panel_by_type"].items() if n > drc["source_by_type"].get(k, 0) * boards}


def _drc_pair(source: Path, panel: Path) -> dict[str, Any]:
    """Run the real kicad-cli DRC on both boards so a caller can tell
    panel-introduced violations apart from ones the source board already had.
    """
    from boardproof import drc_limits, kicad_cli

    try:
        src_report = kicad_cli.run_drc(source)
        panel_report = kicad_cli.run_drc(panel)
        by_type = [Counter(str(v.get("type")) for v in r["violations"]) for r in (src_report, panel_report)]
        cut = sorted({*drc_limits.truncated_codes(src_report), *drc_limits.truncated_codes(panel_report)})
    except Exception as exc:  # noqa: BLE001 -- evidence-gated, never raise out of a tool
        return {"status": "incomplete", "reason": str(exc)}

    return {
        "status": "incomplete" if cut else "complete",
        **({"reason": f"KiCad stops listing {', '.join(cut)} at its limit, so the panel cannot be compared with the source board"} if cut else {}),
        "source_by_type": dict(by_type[0]),
        "panel_by_type": dict(by_type[1]),
        "source_violations": len(src_report.get("violations", [])),
        "source_unconnected": len(src_report.get("unconnected_items", [])),
        "panel_violations": len(panel_report.get("violations", [])),
        "panel_unconnected": len(panel_report.get("unconnected_items", [])),
        "panel_violation_details": panel_report.get("violations", []),
    }


def build(mcp: MCPServer) -> list[str]:
    mcp.add_tool(
        export_manufacturing_package,
        name="export_manufacturing_package",
        description=(
            "Export the manufacturing files (gerbers, drill, BOM, CPL) for a PCB in one call, "
            "targeting a manufacturer's expected format (default 'jlcpcb', which produces "
            "JLCPCB's BOM/CPL CSV columns, with MPN and Manufacturer columns added when a part has an MPN). Pass 'lcsc_overrides' (ref -> LCSC "
            "part number, from this project's own sourcing pipeline) to populate the BOM's LCSC "
            "column; lcsc_from_overrides names every part whose BOM number is not the schematic's. warnings names those "
            "parts and the parts that are in only one of BOM and placement file (KiCad excludes them separately, so it "
            "can be meant); report them. The BOM has one row per LCSC number (else MPN), value and footprint, split where the parts "
            "name different MPNs (without an LCSC number: different manufacturers); a part with neither number gets "
            "its own row and is listed. "
            "'rotation_corrections' (LCSC number, MPN or footprint-name pattern -> degrees) corrects CPL "
            "rotations: none are built in, and uncorrected ones are listed and unverified against the fab. "
            "'position_offsets' (same keys -> [x, y] in mm) names the point of the footprint the fab places, from the footprint's "
            "origin in the footprint editor's frame (x right, y down, 0 degrees, seen from the top; the export turns and mirrors it "
            "with the part). It replaces the position written otherwise: KiCad's, or for a through-hole part the centre of its pads. "
            "position lists every part not at KiCad's position, and unused keys. An ambiguous key of either table writes no CPL. "
            "subtract_soldermask=true cuts the silkscreen where the solder mask is open; the result names the setting. "
            + kicad_cli.PRL_SENTENCE + " "
            "Never call this once per output format. It refuses a board whose stored zone "
            "fill a fresh refill does not confirm; it checks nothing else: the "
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
    mcp.add_tool(
        panelize_board,
        name="panelize_board",
        description=(
            ("Panelize a single board into a rows x cols production panel using KiKit (MIT), "
            "fully parameterized in ONE call: grid size, board spacing, separation method "
            "('mousebites' or 'vcuts'), tab geometry, framing/rails, tooling holes and "
            "fiducials -- never one call per knob. Requires KiKit installed into KiCad's own "
            "bundled Python (it needs `pcbnew`); set KIKIT_PATH if the `kikit` executable is "
            "not on PATH. Evidence-gated: the panel is loaded back and its footprints counted "
            "to prove it really contains rows*cols copies of the source board, and real "
            "kicad-cli DRC is run on both source and panel -- if KiKit is missing the call "
            "returns status 'incomplete' with install instructions and writes no file, it "
            "never passes an un-panelized board off as a panel. Those DRC counts are single "
            "runs for spotting violations the panel added, not the acceptance gate: run "
            "verify_board on the source board, and only its PASS may be reported as routed or "
            "done." + " " + kicad_cli.PRL_SENTENCE + " " + rule_files.SENTENCE + " " + write_layer.LOCK_SENTENCE)
        ),
        annotations={
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    _fab_rule_tools(mcp)
    _pre_order_tool(mcp)
    return ["export_manufacturing_package", "panelize_board", "propose_fab_rules", "confirm_fab_rules", "check_fab_rules",
            "run_pre_order_check"]


def _pre_order_tool(mcp: MCPServer) -> None:
    from boardproof import pre_order_check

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
        import anyio.from_thread

        sent = 0

        def tell(message: str) -> None:
            nonlocal sent
            anyio.from_thread.run(ctx.report_progress, sent, None, message)  # type: ignore[union-attr]
            sent += 1

        return pre_order_check.run_pre_order_check(
            pcb_path, output_dir, parity=parity, parity_reason=parity_reason, baseline_path=baseline_path,
            manufacturer=manufacturer, layer_count=layer_count, copper_weight_oz=copper_weight_oz, config_id=config_id,
            schematic_path=schematic_path, order_files_dir=order_files_dir, lcsc_overrides=lcsc_overrides,
            rotation_corrections=rotation_corrections, position_offsets=position_offsets, subtract_soldermask=subtract_soldermask,
            order_file_names=order_file_names, power_nets=power_nets, not_applicable=not_applicable,
            not_decoupling=not_decoupling, time_limit_s=time_limit_s, detail=True, progress=tell if ctx is not None else None, also_short=True,
        )  # every item and the default items, from one run of the checks: answer below picks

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
            "Items: board_gate (a full verify_board run with your "
            "parity, parity_reason, baseline_path from pin_rule_baseline, and time_limit_s; only its PASS counts for the board), "
            "schematic_check (check_project: connectivity and ERC of the sheet tree; an ERC check that reports errors and is switched off makes it incomplete), "
            "vias_in_pads (check_vias_in_pads: holes in soldered pads, for example an open via under paste), "
            "bom_fields (check_bom_against_lcsc, plus parts with neither LCSC number nor MPN; incomplete when the values of parts with one LCSC number "
            "are proven neither equal nor different), silkscreen_minimums (visible "
            "texts below the manufacturer's text height or stroke), decoupling_distance (check_decoupling_placement; name "
            "further supply nets in power_nets; not_decoupling ({capacitor: what it belongs to}, for example the input capacitors of a "
            "half bridge) lists those capacitors as left out instead of judging them, and then every IC supply pin on their nets must "
            "still have another capacitor near it; where a net has a flagged capacitor and more than one, measured_against says which pin each was measured to; otherwise see nearest in capacitors), copper_to_edge (copper past the outline, KiCad's edge clearance findings, the "
            "board's edge rule against the manufacturer's figure), revision_marking (the title block revision is missing in "
            "the silkscreen texts, or a file name carries another version or a number that may be one), order_files (export_manufacturing_package: "
            "Gerber zip with drill files, BOM, CPL; lcsc_overrides, rotation_corrections, position_offsets and subtract_soldermask as there), order_files_match "
            "(the fresh files against the existing ones in order_files_dir, by file name, zip members included, ignoring "
            "dates and the project id's name and GUID; a file it cannot compare or place makes it incomplete; files from another drill/place origin match only when every "
            "Gerber, drill and placement file is shifted by the same offset, which origin_offset_mm gives: always report it; order_file_names ({'bom': file name, 'placement': file name}) names an existing "
            "BOM or placement file that has another name than the fresh one; pass subtract_soldermask as the existing Gerbers were exported, "
            "otherwise their silkscreen is a difference). Each item has a state, best to worst: not_applicable and "
            "no_findings, warnings, incomplete (it could not run or prove its point), findings. status is the worst "
            "item's state; it is not a verdict on the board and not a go-ahead: report every item that is not no_findings with its "
            "reasons. no_findings is not a full fab check; the answer's not_checked names what was not looked at: "
            + "; ".join(pre_order_check.NOT_CHECKED) + ". not_applicable ({item: reason}) can leave out only "
            "schematic_check, decoupling_distance and order_files_match, and only where the check finds nothing that contradicts it. "
            "parity not_applicable is a warning of its own, and incomplete when schematic_path names a schematic. "
            "layer_count defaults to the board's own; config_id names a manufacturer rule set, as in "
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
    "marked DERIVED, NOT STATED or ASSUMED, is left out too (reason unverified). No creepage rule is written."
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
