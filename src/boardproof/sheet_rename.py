"""rename_net and rename_ref: a rename with every place that carries the name (GitHub issue 96).

A net name is written in several places and a reference in two per symbol; a rename that changes one
of them and not the others is a half-applied edit, and the downstream project did them with raw text
edits. Two batch tools rename in one transaction over the whole sheet tree:

- ``rename_net``: a net, named as kicad-cli's netlist names it (``VCC``, ``/SDA``, ``/Sub/SDA``).
  The places that carry the name depend on its scope, read from the name itself:
  ``/<sheet path>/<text>`` is a local label or hierarchical label with ``<text>`` on that sheet
  (the sheet path is the chain of sheet names; the root is ``/``), and a hierarchical label's
  sheet pins on the parent sheet symbols are renamed with it so the two sides stay in sync;
  with ``follow_sheet_pins=True``, a sheet pin wired to a renamed local label and its matching
  hierarchical label on the child sheet are renamed too;
  a name without a leading ``/`` is a global label or a power symbol's Value, on every sheet.
- ``rename_ref``: a reference, every unit of the part on every sheet. KiCad reads the reference of
  a symbol from its instance data at the sheet use's path (``(instances (project (path .. (reference
  ..))))``); the ``Reference`` property text is kept equal to it. A sheet file that is used twice
  has one reference per use, and only the entry of the use that carries the old reference changes.

Decision 1 (docs/ARCHITECTURE.md): nothing here edits KiCad text. Every sheet of the tree is loaded
with ``write_layer.load`` into ``kicad_tools``' low-level ``SExp`` tree, changed in memory with typed
atoms (``write_layer.set_string``) and saved with ``write_layer.save`` (kicad-cli parse check,
reload-and-compare, ``os.replace``). Decision 4, the order of work for every call:

1. validate the specs and find every place to change; a name that matches nothing, a name that
   already exists (net: unless ``merge``; reference: never) and a rename that cannot be proven refuse
   the whole call before any edit;
2. change copies of the trees in memory;
3. staged check, per file: every top-level node the call did not mean to touch is unchanged; across
   the tree: no sheet pin and hierarchical label disagree that did not disagree before;
4. the changed files are saved into a scratch copy of the project and kicad-cli's netlist of it is
   compared with the netlist of the unchanged project: the netlist after must equal the netlist
   before modulo the rename (net names mapped, or references mapped), or, with ``merge``, modulo the
   rename and the one union the merge is asked to make; the components (value and every field)
   must be equal too. Any other difference is ``write_not_verified`` and nothing is written;
5. only then the real write, one file after the other, every file reloaded and compared; a failure
   restores the files already written.

Never touched: a library or PCB. The project file is touched only when ``update_net_rules=True`` and
an exact-name ``netclass_patterns`` or dict ``netclass_assignments`` entry must be updated, written
through ``write_layer.save_project`` with reload-and-diff self-check. A net-class assignment or
pattern that would stop matching and is not updated is refused (``net_rule_orphaned``); a custom rules
file that mentions the old net name is reported as a warning. The board keeps its old names until it
is updated from the schematic.
"""

from __future__ import annotations

import copy
import json
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kicad_tools.sexp import SExp

from boardproof import board_rules, kicad_cli, sheet_authoring, sheet_editing as se, sheet_tree, spec_check, write_layer
from boardproof.sheet_authoring import SheetAuthoringError

MAX_LISTED = se.MAX_LISTED
_SPEC_KEYS = {"old", "new"}
_BUS = re.compile(r"\[.*\]|\{.*\}")


# --------------------------------------------------------------------------- the tree in memory


@dataclass
class Session:
    """The sheet tree of one call, loaded twice: ``originals`` stay as read, ``news`` are changed."""

    tree: sheet_tree.SheetTree
    originals: dict[Path, SExp]
    news: dict[Path, SExp]
    changed: dict[Path, set[str]] = field(default_factory=dict)   # file -> uuids of nodes changed in place
    original_bytes: dict[Path, bytes] = field(default_factory=dict)  # each sheet as read, for a byte-exact restore
    pro_path: Path | None = None
    pro_original_bytes: bytes | None = None
    pro_original_data: dict[str, Any] | None = None
    pro_new_data: dict[str, Any] | None = None
    pro_changed: bool = False

    def touch(self, file: Path, node: SExp) -> None:
        self.changed.setdefault(file, set()).add(se._uuid(node))


def _kids(node: SExp, tag: str) -> list[SExp]:
    return [c for c in node.children if not c.is_atom and c.name == tag]


def _specs(value: Any, what: str) -> list[tuple[str, str]]:
    if not isinstance(value, list) or not value:
        raise SheetAuthoringError("invalid_spec", f"{what} must be a non-empty list of {{old, new}}")
    out: list[tuple[str, str]] = []
    for i, item in enumerate(value):
        where = f"{what}[{i}]"
        if not isinstance(item, dict) or set(item) != _SPEC_KEYS:
            raise SheetAuthoringError("invalid_spec", f"{where} must be an object with exactly the keys old and new, got {item!r}{spec_check.hint(item, _SPEC_KEYS)}")
        for key in ("old", "new"):
            if not isinstance(item[key], str) or not item[key]:
                raise SheetAuthoringError("invalid_spec", f"{where}.{key} must be a non-empty string, got {item[key]!r}")
            if sheet_authoring.has_label_break(item[key]):
                raise SheetAuthoringError("invalid_spec", f"{where}.{key} holds a control character, line break or invisible format character")
            if item[key] != item[key].strip():
                raise SheetAuthoringError("invalid_spec", f"{where}.{key} has leading or trailing white space: {item[key]!r}")
        out.append((item["old"], item["new"]))
    olds = [o for o, _n in out]
    if len(set(olds)) != len(olds):
        raise SheetAuthoringError("invalid_spec", f"{what} names the same old name twice: {sorted({o for o in olds if olds.count(o) > 1})}")
    return out


def _session(tree: sheet_tree.SheetTree) -> Session:
    files = [f.resolve() for f in tree.files]
    original_bytes = {f: f.read_bytes() for f in files}
    originals = {f: write_layer.load(f) for f in files}
    for f, node in originals.items():
        if node.name != "kicad_sch":
            raise SheetAuthoringError("invalid_spec", f"{f.name} is not a schematic sheet")
    return Session(tree, originals, {f: write_layer.load(f) for f in files}, original_bytes=original_bytes)


def _name_paths(session: Session) -> dict[str, str]:
    """Instance path -> the sheet-name path kicad-cli prefixes local net names with (``/`` for the root,
    ``/Sub/`` for the sheet named Sub on it): built from the sheet symbols of the tree, never guessed."""
    tree = session.tree
    file_of = {path: file.resolve() for file, path in tree.uses}
    names: dict[str, str] = {}
    for file, path in tree.uses:
        if path == tree.uses[0][1]:
            names[path] = "/"
            continue
        parent_path, _, sheet_uuid = path.rpartition("/")
        parent_file = file_of.get(parent_path)
        sheet = next((s for s in _kids(session.originals[parent_file], "sheet") if se._uuid(s) == sheet_uuid), None) if parent_file else None
        name = sheet_tree.sheet_name_property(sheet) if sheet is not None else None
        if not name or parent_path not in names:
            raise SheetAuthoringError("sheet_path_unresolved", f"cannot name the sheet use {path} ({file.name}); nothing was written")
        names[path] = f"{names[parent_path]}{name}/"
    return names


def _sheet_file(tree: sheet_tree.SheetTree, parent_file: Path, sheet: SExp) -> Path | None:
    rel = sheet_tree.sheet_file_property(sheet)[0]
    if not rel:
        return None
    target = (parent_file.parent / rel.replace("\\", "/")).resolve()
    return target if target in {f.resolve() for f in tree.files} else None


# --------------------------------------------------------------------------- the netlist oracle


def _nets_and_components(tree: sheet_tree.SheetTree, replace: dict[Path, SExp] | None) -> tuple[dict[str, frozenset], list[dict]]:
    """kicad-cli's netlist (name -> pins) and components of the project, from a scratch copy in which the
    sheets of ``replace`` hold the given trees."""
    capture: dict = {}
    with tempfile.TemporaryDirectory(prefix="boardproof-rename-") as tmp:
        scratch = Path(tmp) / "p"
        root = sheet_authoring._copy_project(tree, [], scratch)
        for file, node in (replace or {}).items():
            sheet_authoring._save(node, scratch / file.relative_to(tree.project_dir))
        nets = se.nets_from(root, capture)
    return nets, capture["components"]


def _first(items: list, limit: int = 5) -> list:
    return items[:limit]


# --------------------------------------------------------------------------- project rules


def _project_rules(tree: sheet_tree.SheetTree) -> tuple[list[str], list[tuple[str, str]], str]:
    """(net names with a class assignment, (pattern, class) pairs, text of the custom rules file) of the project
    file beside the root sheet, read only. A project file that does not parse refuses: nothing is proven then."""
    pro = tree.root.resolve().with_suffix(".kicad_pro")
    assignments: list[str] = []
    patterns: list[tuple[str, str]] = []
    if pro.is_file():
        try:
            data = json.loads(pro.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SheetAuthoringError("project_file_unreadable", f"{pro.name} cannot be read as JSON ({exc}); the net rules cannot be checked; nothing was written") from exc
        settings = data.get("net_settings") if isinstance(data, dict) else None
        settings = settings if isinstance(settings, dict) else {}
        raw = settings.get("netclass_assignments")
        if isinstance(raw, dict):
            assignments = [str(k) for k in raw]
        elif isinstance(raw, list):
            assignments = [str(k.get("netname", k)) if isinstance(k, dict) else str(k) for k in raw]
        for entry in settings.get("netclass_patterns") or []:
            if isinstance(entry, dict) and isinstance(entry.get("pattern"), str):
                patterns.append((entry["pattern"], str(entry.get("netclass", ""))))
    dru = tree.root.resolve().with_suffix(".kicad_dru")
    dru_text = dru.read_text(encoding="utf-8", errors="replace") if dru.is_file() else ""
    return assignments, patterns, dru_text


# --------------------------------------------------------------------------- rename_net


@dataclass
class _Target:
    file: Path
    node: SExp
    kind: str        # label, global_label, hierarchical_label, sheet_pin, power_symbol
    old: str
    owner: SExp | None = None   # the top-level node that changes with this one (the sheet symbol of a pin); default: node


def _is_power(root: SExp, symbol: SExp) -> bool:
    lib = se._lib_symbol(root, symbol)
    return lib is not None and bool(lib.find_children("power"))


def _scope(net: str) -> tuple[str, str]:
    """('/Sub/', 'SDA') for ``/Sub/SDA``; ('', 'VCC') for a global name. kicad-cli writes a slash inside a
    label text as ``{slash}``, so the label text gets its slash back."""
    if net.startswith("/"):
        prefix, _, text = net.rpartition("/")
        return prefix + "/", text.replace("{slash}", "/")
    return "", net.replace("{slash}", "/")


def _same(stored: str, text: str) -> bool:
    """A label text equals ``text`` as typed (A/B) or as KiCad's label dialog stores it (A{slash}B)."""
    return stored.replace("{slash}", "/") == text


def _wildcard(pattern: str, net: str) -> bool | None:
    """KiCad's net-class match, owned by board_rules (wildcard or anchored regex, measured against KiCad).
    None for a pattern outside board_rules' allowlist: Python's re cannot stand in for wxRegEx there."""
    if board_rules._pattern_syntax_problem(pattern) is not None:
        return None
    return board_rules._pattern_matches(pattern, net)


def _find_targets(session: Session, names: dict[str, str], prefix: str, text: str, *, count_only: bool = False) -> list[_Target]:
    """The places that carry the name ``text`` at scope ``prefix`` ('' = global). With ``count_only`` the
    scope's files are not checked for reuse and the sheet pins are left out (the existence probe of a new name)."""
    tree = session.tree
    out: list[_Target] = []
    if prefix:
        files = {file.resolve() for file, path in tree.uses if names[path] == prefix}
        if not files:
            raise SheetAuthoringError("not_found", f"no sheet is named {prefix!r} in this project; nothing was written", sheet_path=prefix)
        for file in files:
            uses = [p for f, p in tree.uses if f.resolve() == file]
            if len(uses) > 1 and not count_only:
                raise SheetAuthoringError(
                    "sheet_used_more_than_once",
                    f"{file.name} is used by {len(uses)} sheet symbols, so a local label in it names one net per use "
                    f"({', '.join(names[p] + text for p in uses)}) and one rename cannot change only one of them; nothing was written",
                    uses=[names[p] for p in uses])
            root = session.news[file]
            out += [_Target(file, n, "label", text) for n in _kids(root, "label") if _same(n.get_string(0), text)]
            hier = [n for n in _kids(root, "hierarchical_label") if _same(n.get_string(0), text)]
            out += [_Target(file, n, "hierarchical_label", text) for n in hier]
            if hier and not count_only:
                for parent in session.news:
                    for sheet in _kids(session.news[parent], "sheet"):
                        if _sheet_file(tree, parent, sheet) == file:
                            out += [_Target(parent, p, "sheet_pin", text, sheet) for p in _kids(sheet, "pin") if _same(p.get_string(0), text)]
        return out
    for file, root in session.news.items():
        out += [_Target(file, n, "global_label", text) for n in _kids(root, "global_label") if _same(n.get_string(0), text)]
        for symbol in _kids(root, "symbol"):
            value = se._property(symbol, "Value")
            if value is not None and _same(value.get_string(1), text) and _is_power(root, symbol):
                out.append(_Target(file, symbol, "power_symbol", text))
    return out


def _wire_reachable_keys(root: SExp, seeds: list[tuple[float, float]]) -> set[tuple[float, float]]:
    """Raw (x, y) grid keys reachable from ``seeds`` along wire segments on ``root``."""
    adj: dict[tuple[float, float], list[tuple[float, float]]] = {}
    for wire in _kids(root, "wire"):
        ends = se._wire_ends(wire)
        if len(ends) < 2:
            continue
        keys = [se._key(x, y) for x, y in ends]
        for a, b in zip(keys[:-1], keys[1:], strict=True):
            adj.setdefault(a, []).append(b)
            adj.setdefault(b, []).append(a)
    seen: set[tuple[float, float]] = set()
    stack = [se._key(x, y) for x, y in seeds]
    while stack:
        pt = stack.pop()
        if pt in seen:
            continue
        seen.add(pt)
        stack.extend(adj.get(pt, ()))
    return seen


def _follow_sheet_pins(session: Session, targets: list[_Target]) -> list[_Target]:
    """Find sheet pin + child hierarchical label pairs wired to local labels in ``targets``.

    Reads raw ``(at x y)`` coordinates and wire segment endpoints. Refuses when a wired sheet
    symbol points outside the tree or to a sheet file used by more than one sheet symbol.
    """
    tree = session.tree
    labels_by_file: dict[Path, list[_Target]] = {}
    for t in targets:
        if t.kind == "label":
            labels_by_file.setdefault(t.file, []).append(t)
    existing_ids = {id(t.node) for t in targets}
    extra: list[_Target] = []
    for file, label_targets in labels_by_file.items():
        root = session.news[file]
        seeds = [se._at(t.node)[:2] for t in label_targets]
        reachable = _wire_reachable_keys(root, seeds)
        for sheet in _kids(root, "sheet"):
            matched_pins = [p for p in _kids(sheet, "pin") if se._key(*se._at(p)[:2]) in reachable]
            if not matched_pins:
                continue
            child = _sheet_file(tree, file, sheet)
            if child is None:
                raise SheetAuthoringError(
                    "sheet_path_unresolved",
                    f"follow_sheet_pins: sheet symbol {se._uuid(sheet)} on {tree.rel(file)} points outside the project tree; nothing was written",
                )
            uses = [p for f, p in tree.uses if f.resolve() == child]
            if len(uses) > 1:
                raise SheetAuthoringError(
                    "sheet_used_more_than_once",
                    f"follow_sheet_pins: {child.name} is used by {len(uses)} sheet symbols, so renaming its hierarchical label "
                    "would rename it for every use; nothing was written",
                )
            child_root = session.news[child]
            for pin in matched_pins:
                pin_name = pin.get_string(0)
                if id(pin) not in existing_ids:
                    extra.append(_Target(file, pin, "sheet_pin", pin_name, sheet))
                    existing_ids.add(id(pin))
                for hier in _kids(child_root, "hierarchical_label"):
                    if _same(hier.get_string(0), pin_name) and id(hier) not in existing_ids:
                        extra.append(_Target(child, hier, "hierarchical_label", pin_name))
                        existing_ids.add(id(hier))
    return extra


def _literal_net_pattern_ok(net: str) -> bool:
    """True when ``net`` is safe to store as an exact-match KiCad netclass pattern."""
    return (
        bool(net)
        and board_rules._pattern_syntax_problem(net) is None
        and not any(ch in board_rules._SPECIAL for ch in net)
    )


def _plan_project_rule_updates(
    session: Session,
    mapping: dict[str, str],
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Plan exact-name edits to ``netclass_patterns`` and dict ``netclass_assignments`` in ``.kicad_pro``.

    Returns ``(updated_rules, remaining_orphaned)``. Only updates exact-match ``pattern == old``
    entries when ``new_net`` is a safe literal pattern, and dict ``netclass_assignments`` entries
    in a single pass (supporting swaps without overwriting un-renamed keys). Non-exact patterns
    and list-format assignments are left in ``remaining_orphaned`` so the caller refuses honestly
    unless ``allow_orphaned_net_rules`` is true.
    """
    pro = session.tree.root.resolve().with_suffix(".kicad_pro")
    if not pro.is_file():
        return [], []
    orig_bytes = pro.read_bytes()
    try:
        orig_data = board_rules._read_project(pro)
    except (OSError, ValueError) as exc:
        raise SheetAuthoringError(
            "project_file_unreadable",
            f"{pro.name} cannot be read as JSON ({exc}); the net rules cannot be updated; nothing was written",
        ) from exc
    if not isinstance(orig_data, dict):
        raise SheetAuthoringError(
            "project_file_unreadable",
            f"{pro.name} root JSON value is not an object; the net rules cannot be updated; nothing was written",
        )
    new_data = copy.deepcopy(orig_data)
    settings = new_data.get("net_settings")
    if not isinstance(settings, dict):
        return [], []

    updated: list[dict[str, Any]] = []
    remaining: list[dict[str, str]] = []
    changed = False

    # netclass_patterns: update only exact-name entries where new_net is a safe literal.
    patterns = settings.get("netclass_patterns")
    if isinstance(patterns, list):
        kept_pairs = {
            (str(e.get("netclass", "")), e.get("pattern"))
            for e in patterns
            if isinstance(e, dict)
            and isinstance(e.get("pattern"), str)
            and not (e["pattern"] in mapping and mapping[e["pattern"]] != e["pattern"])
        }
        new_patterns: list[Any] = []
        patterns_changed = False
        for entry in patterns:
            if not (isinstance(entry, dict) and isinstance(entry.get("pattern"), str)):
                new_patterns.append(entry)
                continue
            pat = entry["pattern"]
            klass = str(entry.get("netclass", ""))
            if pat in mapping and mapping[pat] != pat:
                new_net = mapping[pat]
                if not _literal_net_pattern_ok(new_net):
                    remaining.append({"rule": "netclass_pattern", "pattern": pat, "netclass": klass, "net": pat})
                    new_patterns.append(entry)
                    continue
                if (klass, new_net) in kept_pairs:
                    # Target already has this exact rule; drop the orphaned duplicate entry.
                    updated.append({"rule": "netclass_pattern", "netclass": klass, "from": pat, "to": new_net, "deduplicated": True})
                    patterns_changed = True
                    continue
                kept_pairs.add((klass, new_net))
                entry["pattern"] = new_net
                updated.append({"rule": "netclass_pattern", "netclass": klass, "from": pat, "to": new_net})
                patterns_changed = True
                new_patterns.append(entry)
            else:
                new_patterns.append(entry)
        if patterns_changed:
            settings["netclass_patterns"] = new_patterns
            changed = True

    # netclass_assignments: single-pass dict key rename (handles swaps cleanly).
    raw_assign = settings.get("netclass_assignments")
    if isinstance(raw_assign, dict):
        renamed_keys = {k: mapping[k] for k in raw_assign if k in mapping and mapping[k] != k}
        if renamed_keys:
            new_assign: dict[str, Any] = {}
            for k, v in raw_assign.items():
                if k in renamed_keys:
                    new_net = renamed_keys[k]
                    if new_net in raw_assign and new_net not in renamed_keys:
                        # Target net already has its own assignment; keep target's assignment untouched and report removal.
                        updated.append({"rule": "netclass_assignment", "from": k, "to": new_net, "deduplicated": True})
                        changed = True
                        continue
                    new_assign[new_net] = v
                    updated.append({"rule": "netclass_assignment", "from": k, "to": new_net})
                    changed = True
                else:
                    new_assign[k] = v
            settings["netclass_assignments"] = new_assign
    elif isinstance(raw_assign, list):
        for item in raw_assign:
            name = str(item.get("netname", item)) if isinstance(item, dict) else str(item)
            if name in mapping and mapping[name] != name:
                remaining.append({"rule": "netclass_assignment", "net": name})

    if changed:
        session.pro_path = pro
        session.pro_original_bytes = orig_bytes
        session.pro_original_data = orig_data
        session.pro_new_data = new_data
        session.pro_changed = True
    return updated, remaining


def _verify_project_data(orig_data: dict[str, Any], new_data: dict[str, Any], reloaded: Any) -> list[str]:
    """Self-check a written ``.kicad_pro``: reloaded JSON equals ``new_data`` and only net rules changed."""
    problems: list[str] = []
    if reloaded != new_data:
        problems.append("reloaded project file JSON does not match the intended update")
        return problems
    # Confirm nothing outside net_settings.netclass_patterns / netclass_assignments changed.
    allowed = {"/net_settings/netclass_patterns", "/net_settings/netclass_assignments"}
    diffs = board_rules._leaf_diff(orig_data, reloaded)
    for d in diffs:
        if not any(d == a or d.startswith(a + "[") or d.startswith(a + "/") for a in allowed):
            problems.append(f"unexpected project file change at {d}")
    return problems


def _check_net_text(new: str, where: str) -> None:
    if "/" in new:
        raise SheetAuthoringError("invalid_spec", f"{where} {new!r} holds a slash; give the new name without a sheet path (the scope of the net stays what it is)")
    if _BUS.search(new):
        raise SheetAuthoringError("bus_name_unsupported", f"{where} {new!r} looks like a bus name; buses are not renamed by this tool; nothing was written")


def _interface_problems(session: Session, roots: dict[Path, SExp]) -> set[str]:
    out: set[str] = set()
    for parent, root in roots.items():
        for sheet in _kids(root, "sheet"):
            child = _sheet_file(session.tree, parent, sheet)
            rel = sheet_tree.sheet_file_property(sheet)[0]
            if child is not None and rel:
                out.update(f"{session.tree.rel(parent)}: {p}" for p in sheet_authoring.interface_mismatches(root, roots[child], rel))
    return out


def _staged_files(session: Session) -> None:
    for file, uuids in session.changed.items():
        se._staged_check(session.originals[file], session.news[file], se.Outcome(changed=set(uuids)))
    for file in session.news:
        if file not in session.changed and write_layer.serialise(session.news[file], compact=True) != write_layer.serialise(session.originals[file], compact=True):
            raise SheetAuthoringError("write_not_verified", f"{session.tree.rel(file)} changed but the call did not select it; nothing was written")
    fresh = sorted(_interface_problems(session, session.news) - _interface_problems(session, session.originals))
    if fresh:
        raise SheetAuthoringError("write_not_verified", "sheet pins and hierarchical labels disagree after the change: " + "; ".join(_first(fresh)) + "; nothing was written",
                                  interface_problems=fresh[:MAX_LISTED])


def _plan_nets(
    session: Session,
    specs: list[tuple[str, str]],
    merge: bool,
    allow_orphaned: bool,
    before: dict[str, frozenset],
    *,
    follow_sheet_pins: bool = False,
    update_net_rules: bool = False,
) -> dict[str, Any]:
    names = _name_paths(session)
    olds = {o for o, _n in specs}
    assignments, patterns, dru_text = _project_rules(session.tree)
    mapping: dict[str, str] = {}
    rows: list[dict[str, Any]] = []
    orphaned: list[dict[str, str]] = []
    gained: list[dict[str, str]] = []
    uncertain: list[str] = []
    warnings: list[dict[str, Any]] = []
    seen_nodes: set[int] = set()
    for i, (old, new) in enumerate(specs):
        where = f"renames[{i}]"
        _check_net_text(new, f"{where}.new")
        if old not in before:
            near = sorted(n for n in before if n.rsplit("/", 1)[-1].lower() == old.rsplit("/", 1)[-1].lower())[:MAX_LISTED]
            raise SheetAuthoringError("not_found", f"{where}: the netlist has no net named {old!r} (nets are named as kicad-cli lists them, for example /SDA, /Sub/SDA or VCC); nothing was written",
                                      nets_named_alike=near)
        if se._is_auto(old):
            raise SheetAuthoringError("net_not_named", f"{where}: {old!r} is an automatic net name (made from a pin), not carried by a label; name it by adding a label; nothing was written")
        prefix, text = _scope(old)
        if not text:
            raise SheetAuthoringError("invalid_spec", f"{where}.old {old!r} has no name after the sheet path")
        new_net = prefix + new
        mapping[old] = new_net
        if old == new_net:
            rows.append({"old": old, "new": new_net, "unchanged": True, "targets": []})
            continue
        targets = _find_targets(session, names, prefix, text)
        if not [t for t in targets if t.kind != "sheet_pin"]:
            raise SheetAuthoringError(
                "no_label_carries_net",
                f"{where}: no label, hierarchical label, global label or power symbol with the text {text!r} carries {old!r} "
                "(a net can be named by a pin: a hidden power pin, or a pin of the same name tied by KiCad); renaming it would need the symbol changed; nothing was written")
        if follow_sheet_pins and prefix:
            targets.extend(_follow_sheet_pins(session, targets))
        renamed_away = new_net in olds
        exists_as = new_net in before and not renamed_away
        probe = _find_targets(session, names, prefix, new, count_only=True)
        merging = exists_as or (bool(probe) and not renamed_away)
        if merging and not merge:
            raise SheetAuthoringError(
                "name_exists",
                f"{where}: the net {new_net!r} already exists"
                + (f" (a label or power symbol with the text {new!r} is on the sheet)" if probe and not exists_as else "")
                + f"; renaming {old!r} to it would join the two nets, which changes connectivity. Pass merge true if the join is meant; nothing was written",
                existing=new_net, pins_on_existing=sorted(f"{r}.{p}" for r, p in before.get(new_net, ())))
        for t in targets:
            if id(t.node) in seen_nodes:
                raise SheetAuthoringError("invalid_spec", f"{where}: {t.kind} {se._uuid(t.node)} is already renamed by an earlier item")
            seen_nodes.add(id(t.node))
        for pattern, klass in patterns:
            was, will = _wildcard(pattern, old), _wildcard(pattern, new_net)
            if None in (was, will):
                uncertain.append(pattern)
            elif was and not will:
                orphaned.append({"rule": "netclass_pattern", "pattern": pattern, "netclass": klass, "net": old})
            elif will and not was:
                gained.append({"rule": "netclass_pattern", "pattern": pattern, "netclass": klass, "net": new_net})
        if old in assignments and new_net not in assignments:
            orphaned.append({"rule": "netclass_assignment", "net": old})
        if dru_text and old in dru_text:
            warnings.append({"code": "rules_file_mentions_net", "net": old, "note": f"the custom rules file ({session.tree.root.with_suffix('.kicad_dru').name}) mentions {old!r}; check it after the rename"})
        rows.append({"old": old, "new": new_net, "merge": merging, "targets": targets, "pins_joined": sorted(f"{r}.{p}" for r, p in before.get(new_net, ())) if merging else []})
    updated_rules: list[dict[str, Any]] = []
    has_renamed_assignment = any(a in mapping and mapping[a] != a for a in assignments)
    if update_net_rules and (orphaned or has_renamed_assignment):
        updated_rules, remaining = _plan_project_rule_updates(session, mapping)
        updated_pat_from = {u["from"] for u in updated_rules if u["rule"] == "netclass_pattern"}
        updated_assign_from = {u["from"] for u in updated_rules if u["rule"] == "netclass_assignment"}
        orphaned = [
            o for o in orphaned
            if not (o["rule"] == "netclass_pattern" and o["pattern"] in updated_pat_from)
            and not (o["rule"] == "netclass_assignment" and o["net"] in updated_assign_from)
        ]
        for r in remaining:
            if r not in orphaned:
                orphaned.append(r)
    if orphaned and not allow_orphaned:
        hint = (
            "update_net_rules only rewrites exact-name netclass_patterns and dict netclass_assignments entries. "
            if update_net_rules
            else "Pass update_net_rules true to rewrite exact-name rules, "
        )
        raise SheetAuthoringError(
            "net_rule_orphaned",
            f"the project file has {len(orphaned)} net-class rule(s) that name the old net and would stop matching the new name: {orphaned[0]}; "
            f"{hint}change the rule first, or repeat with allow_orphaned_net_rules true to rename anyway and leave the rule orphaned; nothing was written",
            orphaned_rules=orphaned[:MAX_LISTED])
    if orphaned:
        warnings.append({"code": "net_rule_orphaned", "rules": orphaned[:MAX_LISTED], "note": "these rules no longer match; fix them in KiCad's board setup"})
    if uncertain:
        warnings.append({"code": "net_rule_uncertain", "patterns": sorted(set(uncertain))[:MAX_LISTED],
                         "note": "these net-class patterns use regex syntax outside what this project can read as KiCad does, so whether they match the old or new name is unknown; check them in KiCad's board setup"})
    if gained:
        warnings.append({"code": "net_rule_gained", "rules": gained[:MAX_LISTED],
                         "note": "the new name matches these net-class patterns, so the net joins their class on the board; check that this is meant"})
    # apply: every target is a node of the in-memory copy, picked before any change
    for row in rows:
        listed = []
        for t in row["targets"]:
            new_text = _scope(row["new"])[1]
            node = t.node if t.kind != "power_symbol" else se._property(t.node, "Value")
            index = 1 if t.kind == "power_symbol" else 0
            try:
                write_layer.set_string(node, index, new_text)
            except write_layer.InvalidStringError as exc:
                raise SheetAuthoringError("invalid_spec", f"the name {new_text!r} cannot be written: {exc}") from exc
            session.touch(t.file, t.owner or t.node)
            listed.append({"sheet": session.tree.rel(t.file), "kind": t.kind, "uuid": se._uuid(t.node), "from": t.old, "to": new_text})
        row["targets"] = listed
    return {"rows": rows, "mapping": mapping, "warnings": warnings, "updated_net_rules": updated_rules}


def _expected_nets(before: dict[str, frozenset], mapping: dict[str, str]) -> dict[str, frozenset]:
    out: dict[str, frozenset] = {}
    for name, nodes in before.items():
        key = mapping.get(name, name)
        out[key] = out.get(key, frozenset()) | nodes
    return out


def _net_differences(expected: dict[str, frozenset], after: dict[str, frozenset]) -> list[str]:
    out = []
    for name in sorted(set(expected) | set(after)):
        if name not in after:
            out.append(f"net {name!r} should exist with {sorted(f'{r}.{p}' for r, p in expected[name])} and is gone")
        elif name not in expected:
            out.append(f"net {name!r} with {sorted(f'{r}.{p}' for r, p in after[name])} is new")
        elif expected[name] != after[name]:
            out.append(f"net {name!r} should hold {sorted(f'{r}.{p}' for r, p in expected[name])} and holds {sorted(f'{r}.{p}' for r, p in after[name])}")
    return out


def _comp_table(components: list[dict], refmap: dict[str, str] | None = None) -> list[tuple]:
    """The components as a sorted multiset: a project with duplicate references keeps every one of them (issue 183)."""
    return sorted(((refmap or {}).get(c["ref"], c["ref"]), c["value"], tuple(sorted(c["fields"].items()))) for c in components)


# --------------------------------------------------------------------------- the shared run


def _run(sch_path: str, root_sch: str | None, dry_run: Any, plan) -> dict[str, Any]:
    path = Path(sch_path)
    if not isinstance(dry_run, bool):
        raise SheetAuthoringError("invalid_spec", "dry_run must be true or false")
    if not path.is_file():
        raise SheetAuthoringError("file_not_found", f"sheet not found: {path}")
    root = sheet_authoring.find_root(path, root_sch)
    tree = sheet_authoring._require_tree(root)
    files = sorted({f.resolve() for f in tree.files})
    if path.resolve() not in files:
        raise SheetAuthoringError("parent_not_in_tree", f"{path.name} is not reached from the root sheet {root.name}", **tree.report())
    pro_candidate = tree.root.resolve().with_suffix(".kicad_pro")
    lock_files = sorted({*files, pro_candidate}) if pro_candidate.is_file() else files
    with write_layer.path_lock(lock_files):
        session = _session(tree)
        before_nets, before_components = _nets_and_components(tree, None)
        report = plan(session, before_nets, before_components)
        _staged_files(session)
        changed_files = sorted(session.changed, key=lambda f: tree.rel(f))
        pro_changed = session.pro_changed and session.pro_path is not None and session.pro_new_data is not None and session.pro_original_data is not None
        if pro_changed:
            problems = _verify_project_data(session.pro_original_data, session.pro_new_data, session.pro_new_data)
            if problems:
                raise SheetAuthoringError("write_not_verified", "project file staged check failed: " + "; ".join(_first(problems)) + "; nothing was written")
        write_targets = [*changed_files, session.pro_path] if pro_changed else changed_files
        if not dry_run and write_targets:
            write_layer.check_writable(*write_targets)
            write_layer.check_not_read_only(*write_targets)
        report["verify"](session, changed_files, before_nets, before_components)
        result: dict[str, Any] = {"status": "ok", "ok": True, "written": False, "dry_run": dry_run, **report["result"]}
        result["files_changed"] = [tree.rel(f) for f in write_targets]
        if dry_run or not write_targets:
            if not write_targets:
                result["note"] = "nothing to change; nothing was written"
            return result
        written: list[tuple[Path, bytes]] = []
        try:
            for file in changed_files:
                write_layer.save(session.news[file], file, verify=se._expected_verify(session.news[file]))
                written.append((file, session.original_bytes[file]))
            if pro_changed:
                pro_path = session.pro_path
                orig_pro = session.pro_original_data
                new_pro = session.pro_new_data

                def _check_pro(temp: Path) -> None:
                    try:
                        reloaded = json.loads(temp.read_text(encoding="utf-8"))
                    except (OSError, ValueError) as exc:
                        raise SheetAuthoringError("write_not_verified", f"{pro_path.name} did not parse back as JSON ({exc}); nothing was written") from exc
                    pro_problems = _verify_project_data(orig_pro, new_pro, reloaded)
                    if pro_problems:
                        raise SheetAuthoringError("write_not_verified", f"{pro_path.name} failed self-check: " + "; ".join(_first(pro_problems)) + "; nothing was written")

                write_layer.save_project(new_pro, pro_path, verify=_check_pro)
                written.append((pro_path, session.pro_original_bytes))
            for file in changed_files:
                if write_layer.serialise(write_layer.load(file), compact=True) != write_layer.serialise(session.news[file], compact=True):
                    raise SheetAuthoringError("write_not_verified", f"check reload_equals_serialised: {file.name} does not read back as the edited tree; the files written so far are being restored")
            if pro_changed:
                try:
                    reloaded = json.loads(session.pro_path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise SheetAuthoringError("write_not_verified", f"check reload_equals_serialised: {session.pro_path.name} did not parse back as JSON ({exc}); the files written so far are being restored") from exc
                pro_problems = _verify_project_data(session.pro_original_data, session.pro_new_data, reloaded)
                if pro_problems:
                    raise SheetAuthoringError("write_not_verified", f"{session.pro_path.name} does not read back as the edited rules; the files written so far are being restored")
        except BaseException as failure:
            not_restored: list[str] = []
            for file, data in written:
                try:
                    if pro_changed and file == session.pro_path:
                        orig_pro = session.pro_original_data

                        def _check_restored_pro(temp: Path, orig: dict[str, Any] = orig_pro, name: str = file.name) -> None:
                            restored = json.loads(temp.read_text(encoding="utf-8"))
                            if restored != orig:
                                raise SheetAuthoringError("write_not_verified", f"{name} did not restore to its original JSON")

                        write_layer.save_project(orig_pro, file, verify=_check_restored_pro)
                    else:
                        # Hard rule 1 holds: these are the bytes this call read under its path_lock, put back unchanged.
                        write_layer.save_bytes(data, file, verify=lambda temp, data=data: write_layer.same_bytes(temp, data))
                except Exception:  # noqa: BLE001 - reported below, never swallowed
                    not_restored.append(tree.rel(file))
            if not_restored:
                raise SheetAuthoringError(
                    "write_not_verified",
                    f"the write failed ({failure}) and these files could NOT be restored and now hold the new names: {', '.join(not_restored)}; "
                    "the other written files were restored (sheets byte for byte, the project file to its values)",
                    restore_failed=not_restored) from failure
            raise
        result["written"] = True
        return result


def _guarded(sch_path: str, root_sch: str | None, dry_run: Any, plan) -> dict[str, Any]:
    try:
        return _run(sch_path, root_sch, dry_run, plan)
    except SheetAuthoringError as exc:
        return sheet_authoring.refusal(exc)
    except write_layer.WriteLayerError as exc:
        if (locked := write_layer.as_lock_refusal(exc)) is not None:
            return locked
        return {"status": "incomplete", "ok": False, "code": exc.code, "reason": str(exc), **exc.details}
    except kicad_cli.KicadCliError as exc:
        return sheet_authoring.kicad_cli_refusal(exc, sch_path)


def rename_net(
    sch_path: str,
    renames: list[dict],
    root_sch: str | None = None,
    *,
    merge: bool = False,
    allow_orphaned_net_rules: bool = False,
    follow_sheet_pins: bool = False,
    update_net_rules: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Rename nets: every label, hierarchical label with its sheet pins, global label and power symbol value that names them."""

    def plan(session: Session, before: dict[str, frozenset], before_components: list[dict]) -> dict[str, Any]:
        if (
            not isinstance(merge, bool)
            or not isinstance(allow_orphaned_net_rules, bool)
            or not isinstance(follow_sheet_pins, bool)
            or not isinstance(update_net_rules, bool)
        ):
            raise SheetAuthoringError(
                "invalid_spec",
                "merge, allow_orphaned_net_rules, follow_sheet_pins and update_net_rules must be true or false",
            )
        specs = _specs(renames, "renames")
        planned = _plan_nets(
            session,
            specs,
            merge,
            allow_orphaned_net_rules,
            before,
            follow_sheet_pins=follow_sheet_pins,
            update_net_rules=update_net_rules,
        )
        mapping = {o: n for o, n in planned["mapping"].items() if o != n}

        def verify(sess: Session, changed: list[Path], b_nets: dict[str, frozenset], b_comp: list[dict]) -> None:
            if not changed:
                return
            after, after_comp = _nets_and_components(sess.tree, {f: sess.news[f] for f in changed})
            problems = _net_differences(_expected_nets(b_nets, mapping), after)
            if _comp_table(b_comp) != _comp_table(after_comp):
                problems.append("the components (reference, value, fields) of the netlist changed")
            if problems:
                raise SheetAuthoringError(
                    "write_not_verified",
                    "kicad-cli's netlist of the result is not the netlist before with the nets renamed: " + "; ".join(_first(problems))
                    + "; nothing was written (a net can also be tied by a pin of the same name, which a rename of labels does not change)",
                    differences=problems[:MAX_LISTED])

        rows = planned["rows"]
        merges = [{"from": r["old"], "into": r["new"], "pins_joined": r["pins_joined"]} for r in rows if r.get("merge")]
        count = sum(len(r["targets"]) for r in rows)
        body: dict[str, Any] = {"renamed": rows, "count": count}
        if merges:
            body["connectivity"] = {"changed": True, "merged": merges,
                                    "note": "merge: the netlist after joins these nets on purpose; every other net is unchanged"}
        else:
            body["connectivity"] = {"changed": False, "note": "the netlist after equals the netlist before with the nets renamed"}
        body["connectivity"]["nets_before"] = len(before)
        if planned["updated_net_rules"]:
            body["updated_net_rules"] = planned["updated_net_rules"]
        if planned["warnings"]:
            body["warnings"] = planned["warnings"]
        body["note"] = "the board keeps its old net names until it is updated from the schematic"
        return {"result": body, "verify": verify}

    result = _guarded(sch_path, root_sch, dry_run, plan)
    if result.get("ok") and dry_run:
        result["would_rename"] = result.pop("renamed")
        if "updated_net_rules" in result:
            result["would_update_net_rules"] = result.pop("updated_net_rules")
    return result


# --------------------------------------------------------------------------- rename_ref


def _check_ref_text(new: str, where: str) -> None:
    if "?" in new or new.startswith("#") or '"' in new or any(ch.isspace() for ch in new):
        raise SheetAuthoringError(
            "invalid_spec", f"{where}.new {new!r} is not a usable reference (no white space, quote or question mark, and no leading # which marks a power symbol)")


def _instance_entry(symbol: SExp, use_path: str) -> SExp | None:
    """The one ``(path ..)`` instance entry of ``symbol`` at the sheet use's path, compared as kicad-cli compares paths."""
    use_key = sheet_tree.path_key(use_path)
    found = [e for inst in _kids(symbol, "instances") for proj in _kids(inst, "project") for e in _kids(proj, "path")
             if use_key is not None and sheet_tree.path_key(e.get_string(0) or "") == use_key]
    return found[0] if len(found) == 1 else None


def rename_ref(sch_path: str, renames: list[dict], root_sch: str | None = None, *, dry_run: bool = False) -> dict[str, Any]:
    """Rename references: every unit of the part, on every sheet, in the instance data and the Reference property."""

    def plan(session: Session, before: dict[str, frozenset], before_components: list[dict]) -> dict[str, Any]:
        specs = _specs(renames, "renames")
        tree = session.tree
        project = tree.root.stem
        records = sheet_tree.placed_instances(tree, project)
        by_rel = {tree.rel(f): f.resolve() for f in tree.files}
        olds = {o for o, _n in specs}
        holders: dict[str, list[dict]] = {}
        for rec in records:
            holders.setdefault(rec["ref"], []).append(rec)
        news = [n for _o, n in specs]
        if len(set(news)) != len(news):
            raise SheetAuthoringError("invalid_spec", f"renames gives the same new reference to two parts: {sorted({n for n in news if news.count(n) > 1})}")
        rows: list[dict[str, Any]] = []
        mapping: dict[str, str] = {}
        for i, (old, new) in enumerate(specs):
            where = f"renames[{i}]"
            _check_ref_text(new, f"{where}")
            if old.endswith("?"):
                raise SheetAuthoringError("invalid_spec", f"{where}.old {old!r} is an unannotated reference (it ends in ?); run fix_annotation first; nothing was written")
            if old.startswith("#"):
                raise SheetAuthoringError("invalid_spec", f"{where}.old {old!r} is a power symbol or flag, not a part; nothing was written")
            mine = holders.get(old, [])
            if not mine:
                raise SheetAuthoringError("not_found", f"{where}: no placed symbol has the reference {old!r}; nothing was written",
                                          references=sorted({r['ref'] for r in records if not r['ref'].startswith('#')})[:MAX_LISTED])
            if old == new:
                rows.append({"old": old, "new": new, "unchanged": True, "units": []})
                continue
            if new in holders and new not in olds:
                raise SheetAuthoringError(
                    "reference_exists", f"{where}: {new!r} is already the reference of {sorted({r['sheet'] for r in holders[new]})[0]} (uuid {holders[new][0]['uuid']}); "
                    "two parts cannot share a reference and a rename never merges parts; nothing was written",
                    held_by=[{"sheet": r["sheet"], "uuid": r["uuid"], "unit": r["unit"]} for r in holders[new]][:MAX_LISTED])
            mapping[old] = new
            units = []
            for rec in mine:
                if rec["unproven_paths"] or rec["live_entries"] or rec["stale_only"] == "yes":
                    raise SheetAuthoringError(
                        "instance_data_unproven",
                        f"{where}: the instance data of {old!r} on {rec['sheet']} cannot be proven to be the entry KiCad reads "
                        f"({rec['unproven_paths'] or rec['live_entries'] or 'only an entry of a path no sheet use has'}); nothing was written",
                        sheet=rec["sheet"], uuid=rec["uuid"])
                file = by_rel[rec["sheet"]]
                symbol = next((s for s in _kids(session.news[file], "symbol") if se._uuid(s) == rec["uuid"]), None)
                entry = _instance_entry(symbol, rec["path"]) if symbol is not None else None
                refs = entry.find_children("reference") if entry is not None else []
                if entry is None or not refs:
                    raise SheetAuthoringError(
                        "instance_data_unproven",
                        f"{where}: {old!r} on {rec['sheet']} has no single (reference ..) instance entry at its sheet use (a KiCad 6 sheet or a bare Reference property); nothing was written",
                        sheet=rec["sheet"], uuid=rec["uuid"])
                prop = se._property(symbol, "Reference")
                write_layer.set_string(refs[0], 0, new)
                prop_text = prop.get_string(1) if prop is not None else None
                if prop is not None and prop_text == old:
                    write_layer.set_string(prop, 1, new)
                session.touch(file, symbol)
                units.append({"sheet": rec["sheet"], "uuid": rec["uuid"], "unit": rec["unit"], "lib_id": rec["lib_id"], "sheet_use": rec["path"],
                              "reference_property": "renamed" if prop is not None and prop_text == old else (f"kept ({prop_text!r})" if prop is not None else "absent")})
            rows.append({"old": old, "new": new, "units": units})

        def verify(sess: Session, changed: list[Path], b_nets: dict[str, frozenset], b_comp: list[dict]) -> None:
            if not changed:
                return
            after, after_comp = _nets_and_components(sess.tree, {f: sess.news[f] for f in changed})

            def sig(nets: dict[str, frozenset], refmap: dict[str, str]) -> set:
                return {(frozenset((refmap.get(r, r), p) for r, p in nodes), None if se._is_auto(name) else name) for name, nodes in nets.items()}

            problems = []
            if sig(b_nets, mapping) != sig(after, {}):
                problems.append("a net holds other pins than before the rename")
            if _comp_table(b_comp, mapping) != _comp_table(after_comp):
                problems.append("the components (reference, value, fields) of the netlist are not the components before with the references renamed")
            if problems:
                raise SheetAuthoringError(
                    "write_not_verified",
                    "kicad-cli's netlist of the result is not the netlist before with the references renamed: " + "; ".join(problems) + "; nothing was written",
                    differences=problems)

        body: dict[str, Any] = {"renamed": rows, "count": sum(len(r["units"]) for r in rows),
                                "connectivity": {"changed": False, "nets_before": len(before),
                                                 "note": "the netlist after equals the netlist before with the references renamed"},
                                "note": "the board keeps its old references until it is updated from the schematic"}
        return {"result": body, "verify": verify}

    result = _guarded(sch_path, root_sch, dry_run, plan)
    if result.get("ok") and dry_run:
        result["would_rename"] = result.pop("renamed")
    return result
