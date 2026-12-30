"""Assembly variants (issue 418): list, propose and confirm KiCad 10 variants with per-symbol field overrides and DNP.

Storage format, from the KiCad source (``.tools/kicad-src``, master; read by kicad-cli 10.0.7 as the tests show):

* the registry is ``schematic.variants`` of the ``.kicad_pro``, a list of ``{"name": ..., "description": ...}``
  (``eeschema/schematic_settings.cpp``, the ``"variants"`` PARAM_LAMBDA; KiCad 10's own demo
  ``pic_programmer.kicad_pro`` carries the key as an empty list);
* the per-symbol data sits in the symbol's instance, ``(instances (project "<name>" (path "/..." (reference "R1")
  (unit 1) (variant (name "X") (dnp yes) (field (name "LCSC") (value "C1"))))))``
  (``eeschema/sch_io/kicad_sexpr/sch_io_kicad_sexpr.cpp``, the writer, and ``..._parser.cpp`` ``T_variant``).
  KiCad writes a variant only when it differs from the base symbol; ``(dnp ...)`` only when it differs from the
  symbol's own DNP. KiCad's names compare without case and ``< Default >`` is the UI placeholder for no variant.

Checkpoint pattern (``checkpoint.Pending``, as ``property_rename``): the proposal writes nothing and returns a
``revision_token`` bound to the root sheet, every sheet file and the ``.kicad_pro``. Confirm stages every sheet,
checks each staged tree (``sheet_editing._staged_check``: only the addressed symbols changed) and that the staged
variants read back as requested, saves each sheet and then the project with a reload compare, and finally reads
the result back through ``kicad-cli sch export bom --variant``, for DNP and a part kept out of the BOM from a scratch copy of the project
(``_bom_copy``); a mismatch restores every file (``write_not_verified``).
"""

from __future__ import annotations

import csv
import json
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from kicad_tools.sexp import SExp

from boardproof import checkpoint, field_check, kicad_cli, sheet_authoring, sheet_editing, sheet_tree, spec_check, whole_sheets, write_layer
from boardproof.sheet_authoring import SheetAuthoringError


def _clock() -> float:
    return time.monotonic()


_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "drift_detected: a sheet, the project file or the board changed since the proposal; propose again"
_DEFAULT = "< Default >"


def _kids(node: SExp, tag: str) -> list[SExp]:
    return [c for c in node.children if not c.is_atom and c.name == tag]


def _text(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise SheetAuthoringError("invalid_spec", f"{what} must be a non-empty string without white space at the ends: {value!r}")
    try:
        write_layer.check_text(value)
    except ValueError as exc:
        raise SheetAuthoringError("invalid_spec", f"{what} {value!r}: {exc}") from exc
    if any(ch in value for ch in "\r\n\t  \x85"):
        raise SheetAuthoringError("invalid_spec", f"{what} {value!r} holds a line break or tab")
    return value


def _project_file(root_file: Path) -> Path:
    pro = root_file.with_suffix(".kicad_pro")
    if not pro.is_file():
        raise SheetAuthoringError("project_not_found", f"no {pro.name} beside the root sheet {root_file.name}; variants live in the project file")
    return pro


def _registry(pro: Path) -> list[dict]:
    data = json.loads(pro.read_text(encoding="utf-8"))
    return list((data.get("schematic") or {}).get("variants") or [])


def _instances(symbol: SExp, root_uuid: str) -> list[SExp]:
    """The (path ...) instance nodes of ``symbol`` in the hierarchy of the root sheet ``root_uuid``.

    Matched by path, not by the ``(project "...")`` name: KiCad writes the top-level sheet's instances under the
    current project's name whatever older files say, and tools write other names (the fixture has "project")."""
    return [p for inst in _kids(symbol, "instances") for proj in _kids(inst, "project") for p in _kids(proj, "path")
            if (p.get_string(0) or "").split("/")[1:2] == [root_uuid]]


def _variant_rows(path_node: SExp) -> dict[str, dict]:
    out = {}
    for v in _kids(path_node, "variant"):
        name = next((n.get_string(0) for n in _kids(v, "name")), "") or ""
        row: dict[str, Any] = {"fields": {}}
        for d in _kids(v, "dnp"):
            row["dnp"] = d.get_string(0) == "yes"
        for f in _kids(v, "field"):
            fname = next((n.get_string(0) for n in _kids(f, "name")), "") or ""
            row["fields"][fname] = next((n.get_string(0) for n in _kids(f, "value")), "") or ""
        out[name] = row
    return out


def _board_file(root_file: Path) -> Path | None:
    pcb = root_file.with_suffix(".kicad_pcb")
    return pcb if pcb.is_file() else None


def _footprints(board: SExp) -> dict[str, SExp]:
    """reference -> footprint node, read from the raw (property "Reference" ...) token."""
    out = {}
    for fp in _kids(board, "footprint"):
        ref = next((v for n, v, _ in map(sheet_tree.property_parts, _kids(fp, "property")) if n == "Reference"), None)
        if ref:
            out[ref] = fp
    return out


def _fp_dnp(fp: SExp) -> bool:
    return any(c.is_atom and c.value == "dnp" for a in _kids(fp, "attr") for c in a.children)


def _fp_variant_dnp(fp: SExp, name: str) -> bool:
    """The footprint's DNP in variant ``name``: the variant's (dnp ...) or the footprint's own (GetDNPForVariant)."""
    row = _variant_rows(fp).get(name, {})
    return row.get("dnp", _fp_dnp(fp))


def _apply_board(board: SExp, spec: list[dict], registry: list[dict]) -> list[dict]:
    """Write ``spec`` into the loaded board in place; returns findings for references with no footprint.

    Format from KiCad 10 (``pcbnew/pcb_io/kicad_sexpr/pcb_io_kicad_sexpr.cpp``): the board list
    ``(variants (variant (name "X") (description "d")))`` after the header's properties (formatVariants), and per
    footprint ``(variant (name "X") (dnp yes) (field (name "Value") (value "22k")))`` where dnp and each field are
    written only when they differ from the footprint's own (format of FOOTPRINT, "Save variants")."""
    findings = []
    fps = _footprints(board)
    for v in spec:
        for s in v["symbols"]:
            fp = fps.get(s["reference"])
            if fp is None:
                findings.append({"variant": v["name"], "reference": s["reference"], "problem": "no footprint on the board"})
                continue
            old = next((n for n in _kids(fp, "variant") if any(x.get_string(0) == v["name"] for x in _kids(n, "name"))), None)
            cur = _variant_rows(fp).get(v["name"], {"fields": {}})
            dnp = s.get("dnp", cur.get("dnp", _fp_dnp(fp)))
            base = {n: v for n, v, _ in map(sheet_tree.property_parts, _kids(fp, "property"))}
            fields = {k: val for k, val in {**cur["fields"], **s["fields"]}.items() if base.get(k, "") != val}
            node = SExp.list("variant", SExp.list("name", write_layer.string(v["name"])))
            if dnp != _fp_dnp(fp):
                node.children.append(SExp.list("dnp", write_layer.symbol("yes" if dnp else "no")))
            # exclude_from_bom, exclude_from_sim, exclude_from_pos_files are kept as they were
            node.children += [c for c in (old.children if old is not None else []) if not c.is_atom and c.name.startswith("exclude_")]
            for k, val in fields.items():
                node.children.append(SExp.list("field", SExp.list("name", write_layer.string(k)), SExp.list("value", write_layer.string(val))))
            if old is not None:
                fp.children[fp.children.index(old)] = node
            else:
                fp.children.append(node)
    lst = next(iter(_kids(board, "variants")), None)
    have = {n.get_string(0) for v in (_kids(lst, "variant") if lst is not None else []) for n in _kids(v, "name")}
    if lst is None:
        lst = SExp.list("variants")
        anchor = (_kids(board, "property") or _kids(board, "setup") or _kids(board, "layers"))[-1]
        board.children.insert(board.children.index(anchor) + 1, lst)
    for e in registry:
        name = e.get("name", "")
        desc = [SExp.list("description", write_layer.string(e["description"]))] if e.get("description") else []
        node = SExp.list("variant", SExp.list("name", write_layer.string(name)), *desc)
        if name in have:
            old = next(v for v in _kids(lst, "variant") if any(n.get_string(0) == name for n in _kids(v, "name")))
            lst.children[lst.children.index(old)] = node
        else:
            lst.children.append(node)
    return findings


def _pos_rows(pcb: Path, variant: str | None, scratch: Path) -> dict[str, dict]:
    """reference -> row of kicad-cli's position file (csv, DNP excluded) of ``variant`` (None: the default)."""
    return {r["Ref"]: r for r in csv.DictReader(_pos_text(pcb, variant, scratch).splitlines())}


def _pos_text(pcb: Path, variant: str | None, scratch: Path) -> str:
    # kicad-cli writes or creates the .kicad_prl beside the board it reads: export from copies, never the user's folder
    work = scratch / f"in-{abs(hash(variant))}"
    work.mkdir(exist_ok=True)
    shutil.copyfile(pcb, work / pcb.name)
    if pcb.with_suffix(".kicad_pro").is_file():
        shutil.copyfile(pcb.with_suffix(".kicad_pro"), work / pcb.with_suffix(".kicad_pro").name)
    out = scratch / f"pos-{abs(hash(variant))}.csv"
    args = ["pcb", "export", "pos", "--format", "csv", "--units", "mm", "--exclude-dnp", "--output", str(out), str(work / pcb.name)]
    if variant is not None:
        args[3:3] = ["--variant", variant]
    proc = kicad_cli._run(args, timeout=300)
    if proc.returncode != 0 or not out.is_file():
        raise SheetAuthoringError("write_not_verified", f"kicad-cli pcb export pos --variant {variant!r} exited {proc.returncode}: {proc.stderr.strip()}")
    return out.read_text(encoding="utf-8-sig")


def _board_disagreements(
    sch_variants: dict[str, list[dict]],
    board: SExp,
    sch_base: dict[str, bool],
    sch_unknown: set[tuple[str | None, str]] | frozenset[tuple[str | None, str]] = frozenset(),
) -> list[dict]:
    """Every place where the board's variant data differs from the schematic's (issue 421, never a silent pass).

    ``sch_base``: reference -> KiCad's resolved base DNP (symbol and sheet symbols). Effective DNP is compared
    per variant on both sides; entries whose schematic DNP is unknown (``None`` or in ``sch_unknown``) are not
    compared."""
    out = []
    lst = next(iter(_kids(board, "variants")), None)
    board_names = {n.get_string(0) for v in (_kids(lst, "variant") if lst is not None else []) for n in _kids(v, "name")}
    fps = _footprints(board)
    for ref, fp in sorted(fps.items()):
        if ref in sch_base and _fp_dnp(fp) != sch_base[ref]:
            out.append({"reference": ref, "problem": "base DNP differs between board and schematic", "schematic_dnp": sch_base[ref],
                        "board_dnp": _fp_dnp(fp)})
    for name, rows in sch_variants.items():
        if name not in board_names:
            out.append({"variant": name, "problem": "variant missing from the board's variant list"})
        for row in rows:
            fp = fps.get(row["reference"])
            if fp is None:
                out.append({"variant": name, "reference": row["reference"], "problem": "no footprint on the board"})
            elif row["dnp"] is not None and _fp_variant_dnp(fp, name) != row["dnp"]:
                out.append({"variant": name, "reference": row["reference"], "schematic_dnp": row["dnp"], "board_dnp": _fp_variant_dnp(fp, name)})
        listed = {row["reference"] for row in rows}
        for ref, fp in sorted(fps.items()):
            if ref not in listed and ref in sch_base and (name, ref) not in sch_unknown and _fp_variant_dnp(fp, name) != sch_base[ref]:
                out.append({"variant": name, "reference": ref, "problem": "DNP differs in this variant on the board only",
                            "schematic_dnp": sch_base[ref], "board_dnp": _fp_variant_dnp(fp, name)})
    for name in sorted(board_names - set(sch_variants)):
        out.append({"variant": name, "problem": "variant on the board only"})
    return out


def _symbol_dnp(symbol: SExp) -> bool:
    return any(d.get_string(0) == "yes" for d in _kids(symbol, "dnp"))


def _scan(tree: Any, root_file: Path) -> dict[str, list[tuple[Path, SExp, SExp, SExp]]]:
    """reference -> [(file, root, symbol, path node)] for every placed symbol instance of the project."""
    out: dict[str, list] = {}
    root_uuid = sheet_editing._uuid(write_layer.load(root_file))
    for path in tree.files:
        root = write_layer.load(path)
        for sym in _kids(root, "symbol"):
            for p in _instances(sym, root_uuid):
                ref = next((r.get_string(0) for r in _kids(p, "reference")), "") or ""
                out.setdefault(ref, []).append((path, root, sym, p))
    return out


def _sheet_variant_names(tree: Any, root_file: Path) -> set[str]:
    """The variant names on the instances of the sheet symbols: kicad-cli applies them to every part on the sheet,
    also when no symbol and no project entry has the name (issue 764)."""
    root_uuid = sheet_editing._uuid(write_layer.load(root_file))
    return {name for path in tree.files for sheet in _kids(write_layer.load(path), "sheet")
            for p in _instances(sheet, root_uuid) for name in _variant_rows(p)}


def _resolve(sch_path: str, root_sch: str | None) -> tuple[Path, Any, Path]:
    root_file, tree = field_check._resolve(sch_path, root_sch)
    return root_file, tree, _project_file(root_file)


def _resolve_dnp(
    root_file: Path,
    scan: dict[str, list[tuple[Path, SExp, SExp, SExp]]],
    variants: list[str],
    tree: Any,
) -> tuple[dict[str | None, dict[str, bool]], list[dict[str, Any]], list[str]]:
    """Effective DNP (symbol, sheet symbols and variants) for the default (None) and every variant in ``variants``,
    read from ``kicad-cli sch export bom --exclude-dnp`` on ``_bom_copy`` (issue 697's read-back, no second rule).

    Returns ``(resolved, unknown, reasons)``: ``resolved[variant][ref]`` is ``bool`` for every part whose placed
    units agree and were all aliased; ``unknown`` lists every part/variant whose DNP could not be told; ``reasons``
    holds project-level reasons when the copy or kicad-cli failed."""
    non_power_set = {ref for ref in scan if not ref.startswith("#")}
    root_uuid = sheet_editing._uuid(write_layer.load(root_file))
    for path in tree.files:  # a symbol without an instance entry is only named by its property text
        for sym in _kids(write_layer.load(path), "symbol"):
            if _instances(sym, root_uuid):
                continue
            ref = next((v for n, v, _ in map(sheet_tree.property_parts, _kids(sym, "property")) if n == "Reference"), "")
            if ref and not ref.startswith("#"):
                non_power_set.add(ref)
    non_power = sorted(non_power_set)
    resolved: dict[str | None, dict[str, bool]] = {None: {}, **{name: {} for name in variants}}
    unknown: list[dict[str, Any]] = []
    reasons: list[str] = []
    try:
        with tempfile.TemporaryDirectory(prefix="bp-variants-list-") as tmp:
            scratch = Path(tmp)
            copy_root, aliases = _bom_copy(root_file, scratch)
            all_rows = _bom(copy_root, None, [], scratch)
            by_ref: dict[str, list[str]] = {}
            for alias in all_rows:
                by_ref.setdefault(aliases.get(alias, alias), []).append(alias)
            all_refs = sorted(set(non_power) | {ref for ref in by_ref if not ref.startswith("#")})
            unaliased = {ref for ref in all_refs if any(u == ref for u in by_ref.get(ref, []))}
            for name in (None, *variants):
                fitted = _bom(copy_root, name, [], scratch, "--exclude-dnp")
                for ref in all_refs:
                    units = by_ref.get(ref, [])
                    if not units:
                        unknown.append({"variant": name, "reference": ref, "problem": "not in the kicad-cli BOM copy"})
                    elif ref in unaliased:
                        unknown.append({"variant": name, "reference": ref,
                                        "problem": "a placed unit has no instance entry, so whether every unit is fitted is not checked"})
                    else:
                        states = {u not in fitted for u in units}
                        if len(states) > 1:
                            unknown.append({"variant": name, "reference": ref,
                                            "problem": "placed units disagree on DNP (some fitted, some DNP)"})
                        else:
                            resolved[name][ref] = next(iter(states))
    except (SheetAuthoringError, kicad_cli.KicadCliError, write_layer.WriteLayerError) as exc:
        reasons.append(str(exc))
        resolved = {None: {}, **{name: {} for name in variants}}  # one failed export leaves no state proven
        for name in (None, *variants):
            for ref in non_power:
                unknown.append({"variant": name, "reference": ref, "problem": str(exc)})
    return resolved, unknown, reasons


def list_assembly_variants(sch_path: str, root_sch: str | None = None) -> dict[str, Any]:
    try:
        root_file, tree, pro = _resolve(sch_path, root_sch)
        registry = _registry(pro)
        found: dict[str, dict[str, dict]] = {}
        field_conflicts: list[str] = []
        scan = _scan(tree, root_file)
        for ref, rows in sorted(scan.items()):
            for _f, _r, _sym, p in rows:
                for name, row in _variant_rows(p).items():
                    bucket = found.setdefault(name, {})
                    if ref not in bucket:
                        bucket[ref] = {"reference": ref, "fields": dict(row["fields"])}
                    elif bucket[ref]["fields"] != row["fields"]:
                        note = f"variant {name!r} has differing field overrides across placed units of {ref}"
                        if note not in field_conflicts:
                            field_conflicts.append(note)
        registered = [e.get("name", "") for e in registry]
        names = registered + sorted((set(found) | _sheet_variant_names(tree, root_file)) - set(registered))
        resolved, dnp_unknown, incomplete_reasons = _resolve_dnp(root_file, scan, names, tree=tree)
        incomplete_reasons.extend(field_conflicts)
        sch_base = resolved[None]
        unknown_keys = {(u["variant"], u["reference"]) for u in dnp_unknown}
        variants = []
        for n in names:
            entries = dict(found.get(n, {}))
            for ref, dnp in resolved[n].items():
                if ref in sch_base and dnp != sch_base[ref] and ref not in entries:
                    entries[ref] = {"reference": ref, "fields": {}}
            symbols = [{**entries[ref], "dnp": resolved[n].get(ref)} for ref in sorted(entries)]
            variants.append({"name": n, "description": next((e.get("description", "") for e in registry if e.get("name") == n), ""),
                             "in_project_file": any(e.get("name") == n for e in registry), "symbols": symbols})
        pcb = _board_file(root_file)
        findings = _board_disagreements({v["name"]: v["symbols"] for v in variants}, write_layer.load(pcb), sch_base, unknown_keys) if pcb else []
        status = "incomplete" if dnp_unknown or incomplete_reasons else ("differs" if findings else "ok")
        return {"status": status, "ok": True, "root": tree.rel(root_file), "project_file": pro.name,
                "variants": variants, "variant_count": len(variants), "board_file": pcb.name if pcb else None,
                "board_findings": findings, "dnp_unknown": dnp_unknown, "incomplete_reasons": incomplete_reasons}
    except SheetAuthoringError as exc:
        return sheet_authoring.refusal(exc)


def _normalise(variants: Any) -> list[dict]:
    if not isinstance(variants, list) or not variants:
        raise SheetAuthoringError("invalid_spec", "variants must be a non-empty list of {name, description?, symbols}")
    out, names = [], set()
    for v in variants:
        if not isinstance(v, dict) or set(v) - {"name", "description", "symbols"}:
            raise SheetAuthoringError("invalid_spec", f"a variant is {{name, description?, symbols}}: {v!r}{spec_check.hint(v, ('name', 'description', 'symbols'))}")
        name = _text(v.get("name"), "variant name")
        if name.lower() == _DEFAULT.lower():
            raise SheetAuthoringError("invalid_spec", f"{_DEFAULT!r} is KiCad's placeholder for no variant, not a variant name")
        if name.lower() in names:
            raise SheetAuthoringError("invalid_spec", f"variant {name!r} is given twice (KiCad compares names without case)")
        names.add(name.lower())
        desc = v.get("description", None)
        if desc is not None and not isinstance(desc, str):
            raise SheetAuthoringError("invalid_spec", f"description of {name!r} must be a string")
        symbols = v.get("symbols")
        if not isinstance(symbols, list) or not symbols:
            raise SheetAuthoringError("invalid_spec", f"symbols of variant {name!r} must be a non-empty list of {{reference, dnp?, fields?}}")
        rows, refs = [], set()
        for s in symbols:
            if not isinstance(s, dict) or set(s) - {"reference", "dnp", "fields"} or not ({"dnp", "fields"} & set(s)):
                raise SheetAuthoringError("invalid_spec", f"a symbol entry is {{reference, dnp and/or fields}}: {s!r}{spec_check.hint(s, ('reference', 'dnp', 'fields'))}")
            ref = _text(s.get("reference"), "reference")
            if ref in refs:
                raise SheetAuthoringError("invalid_spec", f"reference {ref!r} is given twice in variant {name!r}")
            refs.add(ref)
            if "dnp" in s and not isinstance(s["dnp"], bool):
                raise SheetAuthoringError("invalid_spec", f"dnp of {ref!r} must be true or false")
            fields = s.get("fields", {})
            if not isinstance(fields, dict):
                raise SheetAuthoringError("invalid_spec", f"fields of {ref!r} must be an object {{name: value}}")
            for fname, fval in fields.items():
                _text(fname, "field name")
                if fname == "Reference":
                    raise SheetAuthoringError("invalid_spec", "the Reference field cannot differ per variant")
                if not isinstance(fval, str) or any(ch in fval for ch in "\r\n  \x85"):
                    raise SheetAuthoringError("invalid_spec", f"value of {fname!r} on {ref!r} must be a string without line breaks")
                write_layer.check_text(fval)
            rows.append({"reference": ref, **({"dnp": s["dnp"]} if "dnp" in s else {}), "fields": dict(fields)})
        out.append({"name": name, "description": desc, "symbols": rows})
    return out


def _check_names(spec: list[dict], registry: list[dict], found_names: set[str]) -> None:
    known = {e.get("name", "") for e in registry} | found_names
    for v in spec:
        clash = [k for k in known if k.lower() == v["name"].lower() and k != v["name"]]
        if clash:
            raise SheetAuthoringError("variant_name_case", f"variant {v['name']!r} differs only in case from the existing {clash[0]!r}; "
                                      "KiCad compares names without case: use the existing spelling")


def _apply(scan: dict, spec: list[dict]) -> tuple[dict[int, set[str]], list[dict]]:
    """Write ``spec`` into the loaded trees of ``scan`` in place; ({id of changed sheet root: changed symbol uuids}, plan rows)."""
    changed_roots: dict[int, set[str]] = {}
    plan = []
    missing, bad_fields = [], []
    for v in spec:
        for s in v["symbols"]:
            rows = scan.get(s["reference"])
            if not rows:
                missing.append({"variant": v["name"], "reference": s["reference"]})
                continue
            unknown = sorted({f for f in s["fields"] for _a, _b, sym, _p in rows if not any(sheet_tree.property_parts(p)[0] == f for p in _kids(sym, "property"))})
            if unknown:
                bad_fields.append({"variant": v["name"], "reference": s["reference"], "fields": unknown})
    if missing:
        raise SheetAuthoringError("symbol_not_found", f"{len(missing)} reference(s) match no placed symbol of the project; nothing was written",
                                  not_found=missing)
    if bad_fields:
        raise SheetAuthoringError("field_not_found", "a variant may only override a field the symbol has (add it first with set_properties); "
                                  "nothing was written", unknown_fields=bad_fields)
    for v in spec:
        for s in v["symbols"]:
            for _f, root, sym, p in scan[s["reference"]]:
                old = next((n for n in _kids(p, "variant") if any(x.get_string(0) == v["name"] for x in _kids(n, "name"))), None)
                cur = _variant_rows(p).get(v["name"], {"fields": {}})
                dnp = s.get("dnp", cur.get("dnp", _symbol_dnp(sym)))
                fields = {**cur["fields"], **s["fields"]}
                base = {n: v for n, v, _ in map(sheet_tree.property_parts, _kids(sym, "property"))}
                fields = {k: val for k, val in fields.items() if base.get(k) != val}  # KiCad keeps only differences
                # Children the tool does not own (exclude_from_sim, in_bom, on_board, in_pos_files, symbol_override,
                # pin map: sch_io_kicad_sexpr.cpp, variant writer) are kept in their order; name, dnp and field are rebuilt.
                kept = [c for c in (old.children if old is not None else []) if c.is_atom or c.name not in ("name", "dnp", "field")]
                first_field = next((i for i, c in enumerate(old.children) if not c.is_atom and c.name == "field"), None) if old is not None else None
                before_fields = [c for c in kept if first_field is None or old.children.index(c) < first_field]
                after_fields = [c for c in kept if c not in before_fields]
                node = SExp.list("variant", SExp.list("name", write_layer.string(v["name"])))
                if dnp != _symbol_dnp(sym):
                    node.children.append(SExp.list("dnp", write_layer.symbol("yes" if dnp else "no")))
                node.children += before_fields
                for k, val in fields.items():
                    node.children.append(SExp.list("field", SExp.list("name", write_layer.string(k)), SExp.list("value", write_layer.string(val))))
                node.children += after_fields
                differs = len(node.children) > 1
                if old is not None and write_layer.serialise(old, compact=True) == write_layer.serialise(node, compact=True):
                    continue
                if old is not None:
                    idx = p.children.index(old)
                    if differs:
                        p.children[idx] = node
                    else:
                        del p.children[idx]
                elif differs:
                    p.children.append(node)
                else:
                    continue
                changed_roots.setdefault(id(root), set()).add(sheet_editing._uuid(sym))
            rows = scan[s["reference"]]
            plan.append({"variant": v["name"], "reference": s["reference"], "dnp": s.get("dnp"), "fields": s["fields"],
                         "units": len(rows)})
    return changed_roots, plan


def _new_registry(registry: list[dict], spec: list[dict]) -> list[dict]:
    out = [dict(e) for e in registry]
    for v in spec:
        entry = next((e for e in out if e.get("name") == v["name"]), None)
        if entry is None:
            entry = {"name": v["name"]}
            out.append(entry)
        if v["description"] is not None:
            if v["description"]:
                entry["description"] = v["description"]
            else:
                entry.pop("description", None)
    return out


def _plan(sch_path: str, spec: list[dict], root_sch: str | None) -> tuple[Path, Any, Path, dict, dict[int, set[str]], list[dict], list[dict]]:
    root_file, tree, pro = _resolve(sch_path, root_sch)
    sheet_authoring.require_checkable(tree)  # for the proposal and the confirm alike (issue 829)
    registry = _registry(pro)
    scan = _scan(tree, root_file)
    _refuse_further_parts(tree, spec)
    found = {n for rows in scan.values() for *_x, p in rows for n in _variant_rows(p)} | _sheet_variant_names(tree, root_file)
    _check_names(spec, registry, found)
    _refuse_unread_top_sheets(root_file, tree, scan, spec)
    changed, plan = _apply(scan, spec)
    return root_file, tree, pro, scan, changed, plan, _new_registry(registry, spec)


def _refuse_further_parts(tree: Any, spec: list[dict]) -> None:
    """Variants are written into the root's tree only. A requested reference that a further top-level sheet holds too is refused
    by that reason, not as ``symbol_not_found`` or half written (issue 843). Where the further sheets are not read as KiCad reads
    them, every reference their files state counts."""
    asked = {s["reference"] for v in spec for s in v["symbols"]}
    project = whole_sheets.read_project(tree)
    if project.not_read:
        try:
            found = sorted((ref, sheet) for ref, sheet in _stated_on_further_sheets(tree) if ref in asked)
        except Exception as exc:  # noqa: BLE001 - what cannot be read could hold the part
            raise SheetAuthoringError("sheet_tree_incomplete", f"{project.unread_reason}; a requested part could be on one of them "
                                      f"({exc}); nothing was written") from exc
    elif project.read:
        here = {path for _file, path in tree.uses}
        found = sorted({(r["ref"], r["sheet"]) for r in sheet_tree.placed_instances(project.tree, tree.root.stem)
                        if r["ref"] in asked and r["path"] not in here})
    else:
        return
    if found:
        advice = ("variants are written for parts of the root sheet's tree only (set these in KiCad instead)" if not project.not_read else
                  f"{project.unread_reason}; check the top_level_sheets list of {tree.root.stem}.kicad_pro and these sheets")
        here = {path for _file, path in tree.uses}
        twice = {ref for ref, _sheet in found}
        found += sorted({(r["ref"], r["sheet"]) for r in sheet_tree.placed_instances(tree) if r["ref"] in twice and r["path"] in here})
        raise SheetAuthoringError(
            "part_on_further_sheet", "placed below a further top-level sheet of the project (every sheet that holds it is named): "
            + ", ".join(f"{ref} on {sheet}" for ref, sheet in found) + f"; {advice}; nothing was written",
            parts=[{"reference": ref, "sheet": sheet} for ref, sheet in found])


def _stated_on_further_sheets(tree: Any) -> set[tuple[str, str]]:
    """(reference, sheet) of every reference text a sheet file below a further top-level sheet states; of a file the root's
    tree holds too, only those of instance paths that are not the root's. Raises where a sheet cannot be read."""
    here = {path for _file, path in tree.uses}
    out: set[tuple[str, str]] = set()
    for top in whole_sheets.further_top_sheets(tree.root):
        other = sheet_tree.walk(top)
        if not top.is_file() or other.problems:
            raise ValueError(f"{top.name}: " + ("; ".join(other.problems) or "there is no such file"))
        for file in other.files:
            shared = file in tree.files
            for symbol in _kids(sheet_tree.parsed_sheet(other, file), "symbol"):
                refs = [] if shared else [v for n, v, _ in map(sheet_tree.property_parts, _kids(symbol, "property")) if n == "Reference"]
                refs += [r.get_string(0) for i in _kids(symbol, "instances") for p in _kids(i, "project") for path in _kids(p, "path")
                         if not (shared and path.get_string(0) in here) for r in _kids(path, "reference")]
                out.update((ref, other.rel(file)) for ref in refs)
    return out


def _out_of_bom(node: SExp, use: SExp | None, variant: str) -> bool:
    """Whether the symbol or sheet symbol ``node`` may keep its parts out of the BOM of ``variant``. An ``in_bom`` of that
    variant in ``use`` (the instance path) counts whatever it says: its meaning depends on the file version."""
    rows = [] if use is None else [v for v in _kids(use, "variant") if any(n.get_string(0) == variant for n in _kids(v, "name"))]
    return any(_kids(v, "in_bom") for v in rows) or any(n.get_string(0) == "no" for n in _kids(node, "in_bom"))


def _refuse_unread_top_sheets(root_file: Path, tree: Any, scan: dict, spec: list[dict]) -> None:
    """The read-back takes DNP, and the values of a part kept out of the BOM, from the copy of ``_bom_copy``, which holds no
    further top-level sheet: what would be refused after the write is refused before it (issue 829)."""
    if any("dnp" in s for v in spec for s in v["symbols"]):
        _further_tops_refused(root_file)
        return
    sheets = {sheet_editing._uuid(node): node for f in tree.files for node in _kids(sheet_tree.parsed_sheet(tree, f), "sheet")}
    for v in spec:
        for s in v["symbols"]:
            for _file, _root, symbol, path in scan.get(s["reference"], []):
                chain = [(symbol, path)]
                steps = (path.get_string(0) or "").split("/")  # "", the root's uuid, then one per sheet symbol
                for i in range(2, len(steps)):
                    if (sheet := sheets.get(steps[i])) is not None:
                        above = "/".join(steps[:i])
                        uses = [p for i_ in _kids(sheet, "instances") for pr in _kids(i_, "project") for p in _kids(pr, "path")]
                        chain.append((sheet, next((p for p in uses if p.get_string(0) == above), None)))
                if any(_out_of_bom(node, use, v["name"]) for node, use in chain):
                    _further_tops_refused(root_file)
                    return


def _further_tops_refused(root_file: Path) -> None:
    try:
        tops = whole_sheets.further_top_sheets(root_file)
    except ValueError as exc:
        raise SheetAuthoringError("sheet_tree_incomplete", str(exc)) from exc
    if tops:  # the copy of ``_bom_copy`` holds the root's tree only (issue 821)
        raise SheetAuthoringError("sheet_tree_incomplete", "DNP and parts kept out of the BOM are not checked: the project file names further "
                                  f"top-level sheets ({', '.join(t.name for t in tops)}), which the copy for kicad-cli's BOM does not hold")


@checkpoint.reads_before_issue
def propose_assembly_variants(sch_path: str, variants: Any, root_sch: str | None = None) -> dict[str, Any]:
    try:
        spec = _normalise(variants)
        root_file, tree, pro, scan, changed, plan, registry = _plan(sch_path, spec, root_sch)
        try:  # what the confirm would write: refused now, not after the user confirmed (issue 811)
            write_layer.check_not_linked(tree.named(pro), *filter(None, [_board_file(root_file)]),
                                         *{tree.named(f) for rows in scan.values() for f, root, _s, _p in rows if id(root) in changed})
        except write_layer.LinkedFileError as exc:
            return write_layer.lock_refusal_result(exc)
        try:
            token = _PENDING.issue(root_file, {"variants": spec, "root_sch": str(root_file)}, extra_files=[*tree.files, pro, *filter(None, [_board_file(root_file)])])
        except checkpoint.Refused as exc:
            return {"status": "incomplete", "ok": False, "written": False, "code": "no_project_hash", "reason": str(exc)}
        return {"status": "ok", "ok": True, "written": False, "revision_token": token, "root": tree.rel(root_file),
                "variants": [v["name"] for v in spec], "registry": registry, "symbols": plan}
    except SheetAuthoringError as exc:
        return sheet_authoring.refusal(exc)


def _bom(root_file: Path, variant: str | None, fields: list[str], scratch: Path, *extra: str) -> dict[str, dict]:
    """reference -> {field: value} from kicad-cli's BOM of ``variant`` (None: the default; no grouping)."""
    out = scratch / f"bom-{abs(hash((str(root_file), variant, extra)))}.csv"
    cols = ["Reference", *fields]
    args = ["sch", "export", "bom", "--fields", ",".join(cols), "--labels", ",".join(cols),
            "--group-by", "", *extra, "--output", str(out), str(root_file)]
    if variant is not None:
        args[3:3] = ["--variant", variant]
    try:
        with kicad_cli.whole_sheets_first(root_file):
            proc = kicad_cli._run(args, timeout=300)
    except kicad_cli.KicadCliError as exc:  # a refusal, not an unexpected error (issue 821)
        if isinstance(exc, kicad_cli.SheetsNotWholeError) and not exc.no_answer:  # its own code and text (issue 829)
            raise SheetAuthoringError("sheet_tree_incomplete", f"DNP and parts kept out of the BOM are not checked: {exc}") from exc
        raise SheetAuthoringError("write_not_verified", f"kicad-cli sch export bom --variant {variant!r} did not run, so DNP and parts "
                                  f"kept out of the BOM are not checked: {exc}") from exc
    if proc.returncode != 0 or not out.is_file():
        raise SheetAuthoringError("write_not_verified", f"kicad-cli sch export bom --variant {variant!r} exited {proc.returncode}: {proc.stderr.strip()}")
    rows = {}
    with out.open(encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            for ref in (row.get("Reference") or "").split(","):
                if ref.strip():
                    rows[ref.strip()] = row
    return rows


def _all_in_bom(node: SExp) -> bool:
    """Set every (in_bom no) below ``node`` to yes and drop a variant's (in_bom ..), whose meaning depends on the file version."""
    changed = False
    for child in [c for c in node.children if not c.is_atom and c.name != "lib_symbols"]:
        if child.name == "in_bom" and node.name == "variant":
            node.children.remove(child)
            changed = True
        elif child.name == "in_bom" and child.get_string(0) == "no":
            node.children[node.children.index(child)] = SExp.list("in_bom", write_layer.symbol("yes"))
            changed = True
        else:
            changed |= _all_in_bom(child)
    return changed


def _bom_copy(root_file: Path, scratch: Path) -> tuple[Path, dict[str, str]]:
    """(root sheet, alias -> reference) of a copy of the project in ``scratch`` for kicad-cli's BOM to read. No symbol, sheet or variant keeps
    a part out of the BOM there, and every placed symbol instance has a reference of its own: KiCad makes one row of all units of a
    reference, and ``--exclude-dnp`` keeps that row while any of them is fitted. The project is not written."""
    folder = scratch / "as-read"
    _further_tops_refused(root_file)
    try:
        copy_root, _tree = sheet_tree.copy_as_kicad_reads(root_file, folder)
    except sheet_tree.SheetsNotWhole as exc:
        raise SheetAuthoringError("write_not_verified", f"DNP and parts kept out of the BOM are not checked, because the sheets cannot be copied for kicad-cli: {exc}; "
                                  "every file was restored") from None
    shutil.copyfile(_project_file(root_file), copy_root.with_suffix(".kicad_pro"))
    files = sheet_tree.walk(copy_root).files  # refuses a file outside the copy, so no original is written below
    root_uuid = sheet_editing._uuid(write_layer.load(copy_root))
    aliases: dict[str, str] = {}
    for f in files:
        sheet = write_layer.load(f)
        changed = _all_in_bom(sheet)
        for sym in _kids(sheet, "symbol"):
            for p in _instances(sym, root_uuid):
                for node in _kids(p, "reference"):
                    ref = node.get_string(0) or ""
                    if ref.startswith("#"):  # power symbols and flags: in no BOM
                        continue
                    alias = f"BoardproofUnit{len(aliases) + 1}"  # no project names a part so
                    aliases[alias] = ref
                    write_layer.set_string(node, 0, alias)
                    changed = True
        if changed:
            write_layer.save(sheet, f, sub_sheets=False)
    return copy_root, aliases


def _read_back(root_file: Path, spec: list[dict]) -> list[dict]:
    """Mismatches between ``spec`` and what kicad-cli reports per variant (``_read_back_bom``)."""
    # kicad-cli sch export writes or creates the project's .kicad_prl (viewer state): put it back as it was
    prl = root_file.with_suffix(".kicad_prl")
    saved = prl.read_bytes() if prl.is_file() else None
    try:
        return _read_back_bom(root_file, spec)
    finally:
        if saved is None:
            prl.unlink(missing_ok=True)
        elif prl.read_bytes() != saved:
            prl.write_bytes(saved)


def _read_back_bom(root_file: Path, spec: list[dict]) -> list[dict]:
    """A field is read from the BOM of the project. DNP, and every value of a part that BOM leaves out, come from the copy of ``_bom_copy``,
    one row per placed symbol instance: every one of a reference must be as asked. DNP is what ``--exclude-dnp`` leaves out, which follows
    the flag KiCad resolves (symbol, sheet and variant); the ``${DNP}`` column gives the text of a user field named dnp, in any case."""
    bad = []
    copy: tuple[Path, dict[str, str]] | None = None
    with tempfile.TemporaryDirectory(prefix="bp-variants-") as tmp:
        for v in spec:
            name = v["name"]
            fields = sorted({f for s in v["symbols"] for f in s["fields"]})
            rows = _bom(root_file, name, fields, Path(tmp))
            instances: dict[str, list[dict]] = {}
            fitted: dict[str, dict] = {}
            if any("dnp" in s or s["reference"] not in rows for s in v["symbols"]):
                copy = copy or _bom_copy(root_file, Path(tmp))
                copy_rows = _bom(copy[0], name, fields, Path(tmp))
                fitted = _bom(copy[0], name, [], Path(tmp), "--exclude-dnp")
                for alias, row in copy_rows.items():
                    instances.setdefault(copy[1].get(alias, alias), []).append({**row, "Reference": alias})
            for s in v["symbols"]:
                ref = s["reference"]
                units = instances.get(ref, [])
                if not units and (ref not in rows or "dnp" in s):
                    bad.append({"variant": name, "reference": ref, "problem": "not in the kicad-cli BOM"})
                    continue
                if s.get("dnp") is False and any(u["Reference"] == ref for u in units):  # a unit without an instance entry has no alias
                    bad.append({"variant": name, "reference": ref, "problem": "a placed unit has no instance entry, so whether every unit is fitted is not checked"})
                if "dnp" in s and (wrong := [u for u in units if (u["Reference"] not in fitted) != s["dnp"]]):
                    bad.append({"variant": name, "reference": ref, "dnp_expected": s["dnp"], "dnp_read": not s["dnp"],
                                "placed_units_that_differ": len(wrong), "placed_units": len(units)})
                for f, val in s["fields"].items():
                    for row in [rows[ref]] if ref in rows else units:
                        if (row.get(f) or "") != val:
                            bad.append({"variant": name, "reference": ref, "field": f, "expected": val, "read": row.get(f)})
                            break
    return bad


def _write(root_file: Path, tree: Any, pro: Path, scan: dict, changed: dict[int, set[str]], spec: list[dict],
           registry: list[dict]) -> tuple[list[str], list[dict]]:
    roots = {}
    for rows in scan.values():
        for f, root, _s, _p in rows:
            if id(root) in changed:
                roots[f] = root
    files = list(roots)
    originals = {f: write_layer.load(f) for f in files}
    for f in files:
        sheet_editing._staged_check(originals[f], roots[f], sheet_editing.Outcome(changed=changed[id(roots[f])]))
    pro_bytes = pro.read_bytes()
    data = json.loads(pro_bytes.decode("utf-8"))
    data.setdefault("schematic", {})["variants"] = registry
    pcb = _board_file(root_file)
    pcb_original = write_layer.load(pcb) if pcb else None
    findings: list[dict] = []
    write_layer.check_writable(*files, pro, *([pcb] if pcb else []))
    write_layer.check_not_read_only(*map(tree.named, (*files, pro)), *([pcb] if pcb else []))  # the board too: its restore could not write it
    written: list[Path] = []
    try:
        for f in files:
            write_layer.save(roots[f], f, verify=sheet_editing._expected_verify(roots[f]))
            written.append(f)
        write_layer.save_project(data, pro, verify=lambda p: _verify_registry(p, registry))
        written.append(pro)
        if bad := _read_back(root_file, spec):
            raise SheetAuthoringError("write_not_verified", "kicad-cli's BOM per variant does not show what was written; every file was "
                                      "restored", mismatches=bad)
        if pcb:
            written.append(pcb)  # before the write: a refused read-back restores the board too
            findings = _write_board(pcb, spec, registry)
    except BaseException as failure:
        not_restored = []
        for f in written:
            try:
                if f == pro:
                    write_layer.save_project(json.loads(pro_bytes.decode("utf-8")), pro)
                elif f == pcb:
                    write_layer.save(pcb_original, pcb)
                else:
                    write_layer.save(originals[f], f)
            except Exception:  # noqa: BLE001 - reported below, never swallowed
                not_restored.append(f.name)
        if not_restored:
            raise SheetAuthoringError("write_not_verified", f"the write failed ({failure}) and these files could NOT be restored: "
                                      f"{', '.join(not_restored)}", restore_failed=not_restored) from failure
        raise
    board_written = pcb is not None and write_layer.serialise(write_layer.load(pcb), compact=True) != write_layer.serialise(pcb_original, compact=True)
    return [tree.rel(f) for f in files] + [pro.name] + ([pcb.name] if board_written else []), findings


def _write_board(pcb: Path, spec: list[dict], registry: list[dict]) -> list[dict]:
    """Write the board side and prove it with kicad-cli pcb export pos: per variant the DNP parts are left out,
    the others kept, and the default position file is unchanged. Raises write_not_verified on any mismatch."""
    board = write_layer.load(pcb)
    findings = _apply_board(board, spec, registry)
    with tempfile.TemporaryDirectory(prefix="bp-variants-pos-") as tmp:
        default_before = _pos_text(pcb, None, Path(tmp))
        if write_layer.serialise(board, compact=True) != write_layer.serialise(write_layer.load(pcb), compact=True):
            write_layer.save(board, pcb, verify=sheet_editing._expected_verify(board))
        bad = []
        if _pos_text(pcb, None, Path(tmp)) != default_before:
            bad.append({"variant": None, "problem": "the default position file changed"})
        fps = _footprints(board)
        for v in spec:
            rows = _pos_rows(pcb, v["name"], Path(tmp))
            for s in v["symbols"]:
                fp = fps.get(s["reference"])
                if fp is None:
                    continue
                dnp = _fp_variant_dnp(fp, v["name"])
                if (s["reference"] in rows) == dnp:
                    bad.append({"variant": v["name"], "reference": s["reference"], "dnp": dnp, "in_position_file": s["reference"] in rows})
                elif not dnp and "Value" in s["fields"]:  # the position file shows Value only; other fields are not read back
                    want = _variant_rows(fp).get(v["name"], {"fields": {}})["fields"].get(
                        "Value", next((v for n, v, _ in map(sheet_tree.property_parts, _kids(fp, "property")) if n == "Value"), ""))
                    if rows[s["reference"]].get("Val") != want:
                        bad.append({"variant": v["name"], "reference": s["reference"], "field": "Value", "expected": want,
                                    "read": rows[s["reference"]].get("Val")})
    if bad:
        raise SheetAuthoringError("write_not_verified", "kicad-cli pcb export pos --variant does not show what was written; every file "
                                  "was restored", mismatches=bad)
    return findings


def _verify_registry(path: Path, registry: list[dict]) -> None:
    got = (json.loads(Path(path).read_text(encoding="utf-8")).get("schematic") or {}).get("variants")
    if got != registry:
        raise write_layer.WriteLayerError("write_not_verified", f"the project file's schematic.variants reads back as {got!r}")


def confirm_assembly_variants(sch_path: str, revision_token: str) -> dict[str, Any]:
    try:
        root_file = sheet_authoring.find_root(Path(sch_path), None)
        _, locked_tree = field_check._resolve(sch_path, str(root_file))
        pro = _project_file(root_file)
        board = [b] if (b := _board_file(root_file)) else []
        with write_layer.path_lock(sorted({f.resolve() for f in [*locked_tree.files, pro, *board]})):
            payload, refusal = _PENDING.claim(revision_token, root_file, drift_reason=_DRIFT)
            if refusal is not None:
                return {**refusal, "ok": False, "written": False}
            spec = payload["variants"]
            root_file, tree, pro, scan, changed, plan, registry = _plan(sch_path, spec, payload["root_sch"])
            written, findings = _write(root_file, tree, pro, scan, changed, spec, registry)
        _PENDING.spend(revision_token)
        return {"status": "differs" if findings else "ok", "ok": True, "written": True, "written_files": written,
                "variants": [v["name"] for v in spec], "registry": registry, "symbols": plan, "board_findings": findings,
                "read_back": "kicad-cli sch export bom --variant (DNP per placed unit, and a part kept out of the BOM, from a scratch copy) matched every override and DNP"
                + ("; kicad-cli pcb export pos --variant left out exactly the DNP footprints and the default position file is unchanged"
                   if _board_file(root_file) else "; no .kicad_pcb beside the root sheet, board not written")}
    except SheetAuthoringError as exc:
        return {**sheet_authoring.refusal(exc), "written": False}
    except write_layer.WriteLayerError as exc:
        if (locked := write_layer.as_lock_refusal(exc)) is not None:
            return locked
        return {"status": "incomplete", "ok": False, "written": False, "code": exc.code, "reason": str(exc), **exc.details}
