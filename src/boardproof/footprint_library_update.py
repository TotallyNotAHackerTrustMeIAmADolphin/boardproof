"""Apply the differences of placed footprints from their library files (GitHub issue 292; part 2 of issue 274), propose/confirm.

``compare_footprints_to_library`` (``footprint_library_diff``) names how a placed footprint differs from its library
``.kicad_mod``. This pair makes the board copy match the library in the chosen classes (``apply``: ``pads``,
``graphics``, ``attributes``) for every footprint whose reference matches ``references``, and nothing else:
position, orientation, layer, reference and value and every other field, uuid, locked state, component classes and the
library-level settings (``descr``, ``tags``, ``model``, margins ...) stay. Settings are listed as not applied.

Everything is read from raw S-expressions and written through the write layer (hard rules 1 and 2). The footprint-frame
rules are the diff module's: a pad's and a text's angle is board-absolute on the board (the footprint's own angle is
added to the library's angle), a ``point`` is stored board-absolute (rotated about the footprint's position); pad ``at``
x y and graphic coordinates are footprint-relative on both sides.

What a class does:
- ``pads``: identical pairs (matched by number, identical first, then nearest position, as the diff does) are left
  alone; a changed pad is replaced by the library pad and keeps its net, pinfunction, pintype and uuid; a library pad
  with no board counterpart is added with a new uuid; a board pad the library does not have is removed.
- ``graphics``: the items the library has and the board lacks are added (new uuid), the items only the board has are
  removed; identical items are untouched. The reference and value texts are fields and stay.
- ``attributes``: the library's ``attr`` flags, plus the board's own per-instance flags (dnp, exclude_from_bom,
  exclude_from_pos_files), which are a board fact.

Net rule (decided, P9): a pad's net follows its pad NUMBER, as KiCad's own "update footprint from library" does. A new
pad takes the net of the board pad that has the same number. A new copper pad whose number no board pad has gets no
proven net: the ``pads`` class of that footprint is refused (a net comes from the schematic, not from the library). A
pad with no number or a non-plated hole needs no net. A pad to be removed that carries a net no remaining pad of that
number keeps is refused too.

A footprint the diff reports unresolved or incomplete (library not found, unreadable file, back side, unknown token),
or that holds ``tstamp`` items (old format), or whose library footprint has a zone, dimension, image or an item kind
not on ``_LIB_KNOWN`` (issue 375: a board stores those board-absolute), is refused whole, listed with the reason, never applied.

The new revision is built through ``checkpoint.build_revision`` (temporary sibling plus rename, source untouched). The
self-check reloads the saved board and demands: every other top-level node unchanged; per edited footprint the other
children unchanged, the diff module finds no remaining difference in the applied classes, every pad number has the
nets it had, no repeated pad or graphic uuid; and a fresh ``kicad-cli pcb drc`` shows no unconnected item that
opened (``net_groups``; one that closed does not make up for it). Test seams ``_clock``, ``drc`` and ``footprint_dirs`` are for tests; the tool layer exposes none.
"""

from __future__ import annotations

import copy
import hashlib
import math
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

from boardproof import checkpoint, drc_compare, drc_limits, kicad_cli, net_groups, raw_geometry, write_layer
from boardproof import footprint_library_diff as fld
from boardproof.dangling_copper import net_of_uuids
from boardproof.schematic_import import Resolver

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the project or a library changed since the proposal was made: re-run propose_library_footprint_update"
_KEPT = "nothing was written and the revision_token is still valid"
_MAX_COPY_BYTES = 512 * 1024 * 1024
_CLASSES = ("pads", "graphics", "attributes")
_NET_TOKENS = ("net", "pinfunction", "pintype")
# Library item kinds an update may read (issue 375, the known-list idea of issue 348's swap): a board stores zones,
# dimensions and images board-absolute, and _to_board moves only pads, texts and points, so those refuse the footprint.
# Kinds the diff module does not know (barcode, table, fp_ellipse, group, ...) never reach this check: compare_board
# already reports them incomplete (unknown token). Any other kind not listed here refuses too (fail-closed backstop).
_LIB_KNOWN = (fld._GRAPHICS - {"zone", "dimension", "image"}) | fld._SETTINGS | fld._IGNORED

UPDATE_SENTENCE = (
    "Only the chosen classes change (apply: pads, graphics, attributes): pads and graphic items the library has are added, "
    "changed pads are replaced, items only the board has are removed. Position, orientation, layer, nets, fields, uuids, locked "
    "state and library-level settings stay. A pad keeps its net by pad NUMBER (as KiCad's update from library does); a new "
    "copper pad whose number no board pad has gets no net and its footprint's pads are refused. A footprint that is unresolved, "
    "incomplete (library not found, unreadable, back side, unknown token), in the old tstamp format, or whose library "
    "footprint has a zone, dimension, image or an item kind not on a known list (a board stores those board-absolute) is "
    "refused and listed. "
    "The confirm reloads the new board, re-compares each edited footprint with its library file, checks nets by pad number, "
    "that nothing else changed, and runs kicad-cli DRC on it: no unconnected item may have opened (" + net_groups.OPENED_CLAUSE + ")."
)


class _Refuse(Exception):
    """One class of one footprint cannot be applied; the message is the reason."""


def _is_graphic(node: Any) -> bool:
    if node.is_atom or node.name not in fld._GRAPHICS:
        return False
    return not (node.name == "fp_text" and node.values and str(node.values[0]) in ("reference", "value"))


def _rotate_at(node: Any, frame: float) -> None:
    """Library angle -> board-absolute angle (the footprint's own angle added) in the node's ``(at x y [angle])``."""
    at = node.find("at")
    if at is None or not frame:
        return
    old = float(at.values[2]) if len(at.values) > 2 and isinstance(at.values[2], (int, float)) else 0.0
    new = round((old + frame) % 360.0, 4) % 360.0
    write_layer.set_number(at, 2, new)


def _to_board(node: Any, frame: float, pos: tuple[float, float]) -> None:
    """A library item copy, in place, into the board's storage form (the inverse of the diff module's reading)."""
    if node.name == "point":
        at = node.find("at")
        lx, ly, rad = float(at.values[0]), float(at.values[1]), math.radians(frame)
        write_layer.set_number(at, 0, round(pos[0] + lx * math.cos(rad) + ly * math.sin(rad), 6))
        write_layer.set_number(at, 1, round(pos[1] - lx * math.sin(rad) + ly * math.cos(rad), 6))
        return
    if node.name in ("pad", "fp_text", "fp_text_box"):
        _rotate_at(node, frame)
    if node.name == "fp_text_box" and node.find("angle") is not None and frame:
        ang = node.find("angle")
        write_layer.set_number(ang, 0, round((float(ang.values[0]) + frame) % 360.0, 4) % 360.0)


def _fresh_uuid(node: Any) -> None:
    value = str(uuid.uuid4())
    old = node.find("uuid")
    if old is None:
        node.append(write_layer.SExp.list("uuid", write_layer.string(value)))
    else:
        write_layer.set_string(old, 0, value)


def _drop(node: Any, names: tuple[str, ...]) -> None:
    node.children[:] = [c for c in node.children if c.is_atom or c.name not in names]


def _insert_index(fp: Any) -> int:
    pads = [i for i, c in enumerate(fp.children) if not c.is_atom and c.name == "pad"]
    return pads[-1] + 1 if pads else len(fp.children)


def board_pad(lib_pad: Any, frame: float, pos: tuple[float, float]) -> Any:
    """A copy of a library pad in the board's storage form, without uuid, net, pinfunction and pintype
    (shared with the schematic import's footprint swap, issue 348)."""
    new = copy.deepcopy(lib_pad)
    _to_board(new, frame, pos)
    _drop(new, ("uuid", *_NET_TOKENS))
    return new


# --- the three classes ------------------------------------------------------------------------


def _edit_pads(fp: Any, lib: Any, frame: float) -> dict:
    board_pads, lib_pads = fld._children(fp, "pad"), fld._children(lib, "pad")
    lib_numbers = {fld._pad_number(p) for p in lib_pads}
    by_board: dict[str, list[tuple[Any, dict]]] = {}
    by_lib: dict[str, list[tuple[Any, dict]]] = {}
    for pads, bucket, ang in ((board_pads, by_board, frame), (lib_pads, by_lib, 0.0)):
        for p in pads:
            bucket.setdefault(fld._pad_number(p), []).append((p, fld._pad_props(p, ang)))
    replace: list[tuple[Any, Any]] = []
    add: list[Any] = []
    remove: list[Any] = []
    for number in sorted(set(by_board) | set(by_lib)):
        left, right = list(by_lib.get(number, [])), list(by_board.get(number, []))
        for item in list(left):
            match = next((r for r in right if r[1] == item[1]), None)
            if match is not None:
                right.remove(match)
                left.remove(item)
        while left and right:
            _, i, j = min(((fld._distance(a[1], b[1]), i, j) for i, a in enumerate(left) for j, b in enumerate(right)), key=lambda t: t[0])
            replace.append((right.pop(j)[0], left.pop(i)[0]))
        add += [p for p, _ in left]
        remove += [p for p, _ in right]
    for pad in remove:
        number = fld._pad_number(pad)
        if number not in lib_numbers and any(c.name == "net" for c in pad.children if not c.is_atom):
            raise _Refuse(f"pad {number} carries a net and the library has no pad {number}: removing it would drop that connection")
    nets_by_number: dict[str, list[Any]] = {}
    ambiguous: set[str] = set()  # board pads of one number on different nets: no net is proven for a new pad of it
    for pad in board_pads:
        number = fld._pad_number(pad)
        found = [c for c in pad.children if not c.is_atom and c.name in _NET_TOKENS]
        if number in nets_by_number and [write_layer.serialise(c, compact=True) for c in found] != [write_layer.serialise(c, compact=True) for c in nets_by_number[number]]:
            ambiguous.add(number)
        nets_by_number.setdefault(number, found)
    for pad in add:
        number = fld._pad_number(pad)
        if number in ambiguous:
            raise _Refuse(f"the new pad {number} would need a net, but the board pads numbered {number} are on different nets: no net is proven")
        kind = str(pad.children[1].value) if len(pad.children) > 1 else ""
        if number not in nets_by_number and number != "" and kind != "np_thru_hole":
            raise _Refuse(f"the new pad {number} has no board pad of that number to take a net from: a net comes from the schematic, not the library")
    pos = fld._position(fp)
    for old, new_lib in replace:
        new = board_pad(new_lib, frame, pos)
        new.children.extend(copy.deepcopy(c) for c in old.children if not c.is_atom and c.name in (*_NET_TOKENS, "uuid"))
        fp.children[fp.children.index(old)] = new
    for pad in remove:
        fp.children.remove(pad)
    at = _insert_index(fp)
    for pad in add:
        new = board_pad(pad, frame, pos)
        new.children.extend(copy.deepcopy(c) for c in nets_by_number.get(fld._pad_number(pad), []))
        _fresh_uuid(new)
        fp.children.insert(at, new)
        at += 1

    def label(p: Any, ang: float) -> dict:
        return fld._pad_label(fld._pad_props(p, ang), fld._pad_number(p))

    return {
        "replaced": [label(n, 0.0) for _, n in replace],
        "added": [label(p, 0.0) for p in add],
        "removed": [label(p, frame) for p in remove],
    }


def _graphic_key(node: Any, frame: float, board_pos: tuple[float, float] | None) -> Any:
    if node.name == "point" and board_pos is not None:
        return fld._point_local(node, board_pos, frame)
    return fld._canon(node, frame, top=node.name in fld._TEXT_ANGLE_ITEMS)


def _edit_graphics(fp: Any, lib: Any, frame: float) -> dict:
    pos = fld._position(fp)
    board = [(n, _graphic_key(n, frame, pos)) for n in fp.children if _is_graphic(n)]
    wanted = [(n, _graphic_key(n, 0.0, None)) for n in lib.children if _is_graphic(n)]
    missing = list(wanted)
    extra = []
    for node, key in board:
        match = next((w for w in missing if w[1] == key), None)
        if match is None:
            extra.append(node)
        else:
            missing.remove(match)
    for node in extra:
        fp.children.remove(node)
    first_pad = [i for i, c in enumerate(fp.children) if not c.is_atom and c.name == "pad"]
    at = first_pad[0] if first_pad else len(fp.children)
    for node, _ in missing:
        new = copy.deepcopy(node)
        _to_board(new, frame, pos)
        _fresh_uuid(new)
        fp.children.insert(at, new)
        at += 1
    return {"added": [fld._fmt(k) for _, k in missing], "removed": [fld._fmt(_graphic_key(n, frame, pos)) for n in extra]}


def _edit_attributes(fp: Any, lib: Any, frame: float) -> dict:
    keep = [str(c.value) for a in fld._children(fp, "attr") for c in a.children if c.is_atom and str(c.value) in fld._INSTANCE_FLAGS]
    flags = [str(c.value) for a in fld._children(lib, "attr") for c in a.children if c.is_atom and str(c.value) not in fld._INSTANCE_FLAGS]
    before = sorted(fld._attrs(fp))
    if before == sorted([*flags, *keep]):
        return None  # only the board's own per-instance flags differ: nothing to apply
    for a in fld._children(fp, "attr"):
        fp.children.remove(a)
    final = [*flags, *keep]
    if final:
        first_pad = [i for i, c in enumerate(fp.children) if not c.is_atom and c.name == "pad"]
        fp.children.insert(first_pad[0] if first_pad else len(fp.children), write_layer.SExp.list("attr", *[write_layer.symbol(f) for f in final]))
    return {"before": before, "after": sorted(final)}


_EDITS = {"pads": _edit_pads, "graphics": _edit_graphics, "attributes": _edit_attributes}


def _edit_footprint(fp: Any, lib: Any, classes: list[str]) -> tuple[dict, dict]:
    """Apply each class in place; a refused class leaves the node as it was. Returns (done, refused)."""
    frame = fld._angle_of(fp)
    done: dict = {}
    refused: dict = {}
    for cls in classes:
        snapshot = copy.deepcopy(fp.children)
        try:
            result = _EDITS[cls](fp, lib, frame)
            if result is not None:
                done[cls] = result
        except _Refuse as exc:
            fp.children[:] = snapshot
            refused[cls] = str(exc)
    return done, refused


# --- plan, propose ----------------------------------------------------------------------------


def _load_library(resolver: Resolver, cache: dict, lib_id: str) -> Any:
    if lib_id not in cache:
        path, _, _ = resolver.resolve(lib_id)
        cache[lib_id] = write_layer.load(path)  # a row the diff called different resolved and parsed
    return cache[lib_id]


def _plan(pcb: Path, references: str, classes: list[str], dirs: list[str] | None) -> dict:
    """Read-only: the diff's rows, then each differing footprint edited in memory on a fresh parse."""
    report = fld.compare_board(pcb, references, dirs)
    if report["status"] == "incomplete" and "footprints" not in report:
        raise ValueError(report.get("reason", "the comparison could not run"))
    board = write_layer.load(pcb)
    index = {}
    for i, node in enumerate(board.children):
        if not node.is_atom and node.name == "footprint":
            index.setdefault(fld._reference(node), []).append(i)
    resolver, cache = Resolver(pcb.parent, dirs), {}
    updates: list[dict] = []
    refused: list[dict] = []
    for row in report["footprints"]:
        ref = row["reference"]
        if row["status"] != "different":
            refused.append({"reference": ref, "class": "all", "reason": f"{row['status']}: {row.get('reason', '')}"})
            continue
        slots = index.get(ref, [])
        if len(slots) != 1:
            refused.append({"reference": ref, "class": "all", "reason": f"the reference is held by {len(slots)} footprints: not unique"})
            continue
        fp = board.children[slots[0]]
        if any(c.find("tstamp") is not None for c in fp.children if not c.is_atom and (c.name == "pad" or _is_graphic(c))):
            refused.append({"reference": ref, "class": "all", "reason": "the footprint is in the old tstamp format: not applied"})
            continue
        lib = _load_library(resolver, cache, row["library_id"])
        bad = sorted({c.name for c in lib.children if not c.is_atom} - _LIB_KNOWN)
        if bad:
            refused.append({"reference": ref, "class": "all", "reason": f"the library footprint has {', '.join(bad)}: a board stores these board-absolute, not supported"})
            continue
        wanted = [c for c in classes if c in row["differences"]]
        done, no = _edit_footprint(fp, lib, wanted)
        refused += [{"reference": ref, "class": c, "reason": r} for c, r in no.items()]
        if done:
            updates.append({"reference": ref, "index": slots[0], "library_id": row["library_id"], "classes": sorted(done), "changes": done})
    from boardproof import library_model_paths  # here: model_paths reaches toolsets.library, which reaches this module

    warnings = library_model_paths.update_warnings(pcb, board, report["footprints"], lambda lib_id: _load_library(resolver, cache, lib_id))
    return {"updates": updates, "refused": refused, "identical": report["identical_count"],
            **({"model_path_warnings": warnings} if warnings else {})}


def _digest(plan: dict) -> str:
    return hashlib.sha256(repr([(u["reference"], u["index"], u["library_id"], u["changes"]) for u in plan["updates"]]).encode()).hexdigest()


def _classes_problem(apply: Any) -> str | None:
    if not isinstance(apply, list) or not apply or not all(a in _CLASSES for a in apply):
        return f"apply must be a non-empty list of {list(_CLASSES)}"
    return None


@checkpoint.reads_before_issue
def propose_library_footprint_update(
    pcb_path: str | Path,
    references: str = "*",
    apply: list[str] | None = None,
    output_dir: str | Path | None = None,
    *,
    footprint_dirs: list[str | Path] | None = None,
) -> dict:
    """Dry run: per differing footprint what would be added, replaced and removed, and what is refused. Writes nothing."""
    src = Path(pcb_path)
    classes = list(dict.fromkeys(apply)) if isinstance(apply, list) else list(_CLASSES)
    if (problem := _classes_problem(classes)) is not None:
        return {"status": "error", "reason": problem}
    if not src.is_file() or src.suffix != ".kicad_pcb":
        return {"status": "incomplete", "reason": f"{src.name} is not a readable .kicad_pcb"}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, "_library_updated")
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the library update"):
        return {"status": "error", "reason": problem}
    dirs = [str(d) for d in footprint_dirs] if footprint_dirs else None
    try:
        plan = _plan(src, references, classes, dirs)
    except Exception as exc:  # noqa: BLE001 - an unreadable board is incomplete, never "nothing to do"
        return {"status": "incomplete", "reason": f"could not plan the update: {exc}"}
    if not plan["updates"]:
        return {"status": "nothing_to_do", "revision_token": None, "reason": "no footprint can be updated", **plan}
    payload = {"out_dir": str(out_dir), "references": references, "classes": classes, "dirs": dirs, "digest": _digest(plan)}
    try:
        token = _PENDING.issue(src, payload)
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    return {
        "status": "proposed",
        "revision_token": token,
        "output_pcb": str(out_dir / src.name),
        "note": "creates a new project revision; the original is untouched. Library-level settings are never applied. Call confirm_library_footprint_update to apply.",
        **plan,
    }


# --- confirm ----------------------------------------------------------------------------------


def _open_links(report: dict, pcb: Path, root: Any) -> dict[str, net_groups.NetGroups]:
    if not isinstance(report.get("unconnected_items"), list):
        raise checkpoint.NotVerified("CRITICAL: the unconnected list of the DRC report is unreadable; refused",
                                     [_bad(pcb, "unconnected_items", "a list", type(report.get("unconnected_items")).__name__)])
    drc_compare.refuse_cut_lists(report, pcb, kinds=("unconnected_items",))
    known = net_of_uuids(root, raw_geometry.net_table(root))
    return net_groups.groups_of(root, net_groups.links_per_net(report, root, known, pcb.name))


def _other_children(fp: Any, classes: list[str]) -> list[str]:
    drop = ("pad",) if "pads" in classes else ()
    out = []
    for c in fp.children:
        if c.is_atom or c.name in drop or (c.name == "attr" and "attributes" in classes) or ("graphics" in classes and _is_graphic(c)):
            continue
        out.append(write_layer.serialise(c, compact=True))
    return out


def _net_set(pad: Any) -> set[str]:
    return {write_layer.serialise(c, compact=True) for c in pad.children if not c.is_atom and c.name == "net"}


def _pad_nets(fp: Any) -> dict[tuple, set[str]]:
    """Each pad's own nets, keyed by its uuid (a pad without one: by number and place among that number's uuid-less pads)."""
    out: dict[tuple, set[str]] = {}
    seen: Counter = Counter()
    for pad in fld._children(fp, "pad"):
        number = fld._pad_number(pad)
        uid = pad.find("uuid")
        if uid is not None and uid.values:
            key: tuple = ("uuid", str(uid.values[0]), seen[str(uid.values[0])])  # a repeated uuid is caught by its own check
            seen[str(uid.values[0])] += 1
        else:
            key = ("plain", number, seen[number])
            seen[number] += 1
        out[key] = _net_set(pad)
    return out


def _numbers_nets(fp: Any) -> dict[str, list[set[str]]]:
    out: dict[str, list[set[str]]] = {}
    for pad in fld._children(fp, "pad"):
        out.setdefault(fld._pad_number(pad), []).append(_net_set(pad))
    return out


def _write(src: Path, entry: dict, tmp: Path, drc: Any) -> dict:
    pcb = checkpoint.copy_project(src, tmp, outputs=(Path(entry["out_dir"]).name,), skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES)
    plan = _plan(pcb, entry["references"], entry["classes"], entry["dirs"])  # against the copy: one consistent snapshot
    if _digest(plan) != entry["digest"]:
        raise checkpoint.Failed("error", _DRIFT, note="nothing was written; the proposal is stale and its revision_token is spent", stale=True)
    before_drc = (drc or kicad_cli.run_drc)(pcb, refill_zones=False)
    board = write_layer.load(pcb)
    before_root = write_layer.load(pcb)  # ``board`` is edited below
    before_board = [write_layer.serialise(n, compact=True) for n in board.children]
    resolver, cache = Resolver(pcb.parent, entry["dirs"]), {}
    items = []
    for upd in plan["updates"]:
        fp = board.children[upd["index"]]
        lib = _load_library(resolver, cache, upd["library_id"])
        item = {
            "reference": upd["reference"], "index": upd["index"], "classes": upd["classes"], "lib": lib,
            "other": _other_children(fp, upd["classes"]), "nets": _pad_nets(fp), "numbers": _numbers_nets(fp),
        }  # fmt: skip
        done, no = _edit_footprint(fp, lib, upd["classes"])
        if no or sorted(done) != upd["classes"]:
            raise checkpoint.Failed("error", _DRIFT, note="nothing was written; the proposal is stale and its revision_token is spent", stale=True)
        items.append(item)
    write_layer.save(board, pcb)
    return {"pcb": pcb, "items": items, "before_board": before_board, "before_drc": before_drc, "before_root": before_root, "drc": drc}


def _bad(pcb: Path, what: str, expected: Any, actual: Any) -> dict:
    return checkpoint.mismatch(pcb.name, what, expected, actual)


def _verify(tmp: Path, state: dict) -> dict:
    pcb: Path = state["pcb"]
    try:
        fresh = write_layer.load(pcb)
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(f"CRITICAL: file failed to re-parse: {exc}", [_bad(pcb, "board", "a board that parses", str(exc))]) from exc
    bad: list[dict] = []
    after = [write_layer.serialise(n, compact=True) for n in fresh.children]
    if len(after) != len(state["before_board"]):
        bad.append(_bad(pcb, "top-level nodes", len(state["before_board"]), len(after)))
    planned = {i["index"] for i in state["items"]}
    for index, (old, new) in enumerate(zip(state["before_board"], after, strict=False)):
        if index not in planned and old != new:
            bad.append(_bad(pcb, f"top-level node {index}", "unchanged", "changed"))
    for item in state["items"]:
        if item["index"] >= len(fresh.children) or fresh.children[item["index"]].is_atom:
            bad.append(_bad(pcb, f"{item['reference']}", "a footprint", "missing"))
            continue
        fp = fresh.children[item["index"]]
        who = f"{item['reference']}"
        classes = item["classes"]
        if _other_children(fp, classes) != item["other"]:
            bad.append(_bad(pcb, f"{who} nodes outside {classes}", "unchanged", "changed"))
        try:
            left = fld.compare_footprint(item["lib"], fp)
        except fld.DiffError as exc:
            bad.append(_bad(pcb, f"{who} comparison", "comparable", str(exc)))
            left = {}
        for cls in classes:
            rest = left.get(cls)
            if cls == "attributes" and rest:
                rest = {k: [x for x in v if x not in fld._INSTANCE_FLAGS] for k, v in rest.items() if k != "per_instance_flags"}
                rest = {k: v for k, v in rest.items() if v}
            if rest:
                bad.append(_bad(pcb, f"{who} {cls} against the library", "no difference", str(rest)[:200]))
        # a kept or replaced pad keeps its own nets (a lost pad is caught by the library comparison); a new pad gets those of its number
        after_nets = _pad_nets(fp)
        for (key, have), pad_node in zip(after_nets.items(), fld._children(fp, "pad"), strict=True):
            number = fld._pad_number(pad_node)
            if key in item["nets"]:
                want = item["nets"][key]
            else:
                known = item["numbers"].get(number, [])
                want = known[0] if known else set()
            if have != want:
                bad.append(_bad(pcb, f"{who} pad {number} net", sorted(want), sorted(have)))
        uuids = [u.values[0] for c in fp.children if not c.is_atom and (c.name == "pad" or _is_graphic(c)) for u in [c.find("uuid")] if u is not None and u.values]
        if len(uuids) != len(set(uuids)):
            bad.append(_bad(pcb, f"{who} item uuids", "unique", "repeated"))
    if bad:
        raise checkpoint.NotVerified(f"CRITICAL: {len(bad)} difference(s) between the intended update and the saved file (first: {bad[0]['item']}); nothing is written", bad)
    try:
        report = (state["drc"] or kicad_cli.run_drc)(pcb, refill_zones=False)
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(f"the connectivity check could not run on the written copy: {exc}", [_bad(pcb, "kicad-cli DRC", "a report", str(exc))]) from exc
    before_n, after_n = _open_links(state["before_drc"], pcb, state["before_root"]), _open_links(report, pcb, fresh)
    net_groups.refuse_opened(before_n, after_n, pcb.name)
    return {
        "footprints_updated": sorted(i["reference"] for i in state["items"]),
        "drc_unconnected_before": sum(g.links for g in before_n.values()),
        "drc_unconnected_after": sum(g.links for g in after_n.values()),
        "drc_violations_before": len(state["before_drc"].get("violations", [])),
        "drc_violations_after": len(report.get("violations", [])),
        **({"drc_lists_cut_by_kicad": cut} if (cut := sorted({*drc_limits.truncated_codes(state["before_drc"]), *drc_limits.truncated_codes(report)})) else {}),
    }


def confirm_library_footprint_update(pcb_path: str | Path, revision_token: str, *, drc: Any = None) -> dict:
    """Apply a proposal onto a new project revision, reload it, verify it and run DRC before it is moved into place."""
    src = Path(pcb_path)
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    out_dir = Path(entry["out_dir"])
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the library update"):
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(
        out_dir,
        source_pcb=src,
        write=lambda tmp: _write(src, entry, tmp, drc),
        verify=_verify,
        success="updated",
        before_verified="library footprint update failed before a revision was verified",
        note=_KEPT,
    )
    if built.get("stale") or built["status"] == "updated":
        _PENDING.spend(revision_token)
    if built["status"] == "updated":
        built["output_pcb"] = str(out_dir / src.name)
        built["verified"] = "reloaded from disk: each edited footprint matches its library file in the applied classes, nets by pad number unchanged, nothing else changed, no new DRC unconnected item"
        built["note"] = "This is not a routing or done claim: only verify_board produces one. New pads or vias can add DRC violations (see drc_violations_after): run verify_board."
    return built
