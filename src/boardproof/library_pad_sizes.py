"""Set the size and drill of named pads of footprints in a project library (propose/confirm; GitHub issue 696).

Only the numbers in a pad's ``(size ...)`` and ``(drill ...)`` change. The form of a drill (round or oval) and its offset, the
shape, the layers and every other property of the pad stay, as does every other node of the file. A form whose copper does
not follow from ``(size)`` alone (custom, trapezoid, padstack) keeps its size: such a request is refused.

Reported before and after:

* the annular ring, only for a plated round hole in the middle of a plain circle, oval, rect or roundrect pad;
* the smallest copper distance to a pad with another number on a common copper layer, only between plain pads. Every pad left
  out of that is listed with the reason.

Anything else is named as not computed, never estimated.

Only the library file changes, in a new project revision (``checkpoint.build_revision``). The placed copies follow with
propose_library_footprint_update. The self-check reloads each footprint, compares it node for node with the plan and compares
the pads with what KiCad itself reads from the file. Test seam ``_clock`` only.
"""

from __future__ import annotations

import copy
import hashlib
import math
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from boardproof import changed_copper, checkpoint, library_names, raw_geometry, spec_check, write_layer
from boardproof import footprint_library_diff as fld
from boardproof.courtyard_rewrite import _library_as_kicad_reads, _names_problem
from boardproof.thermal_via_pad import _pad_facts, _unread_form

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the project or a library footprint changed since the proposal was made: re-run propose_library_pad_sizes"
_KEPT = "nothing was written and the revision_token is still valid"
_STALE = "nothing was written; the proposal is stale and its revision_token is spent"
_MAX_COPY_BYTES = 512 * 1024 * 1024
_COPPER = (("F.Cu", ""), *((f"In{n}.Cu", "") for n in range(1, 31)), ("B.Cu", ""))  # a library footprint has no layer table: all KiCad knows
_REQUIRED = {"footprint", "pad"}
_OPTIONAL = {"size_mm", "drill_mm", "at_mm"}
_AT_TOL = 1e-4


class _Refuse(Exception):
    """This pad is not changed; the message says why."""


def _finite(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _measure(raw: dict, key: str) -> tuple[float, ...] | None:
    value = raw.get(key)
    if value is None:
        return None
    values = value if isinstance(value, list) else [value]
    if len(values) not in (1, 2) or not all(_finite(v) and v > 0 and abs(round(v, 6) - v) < 1e-9 for v in values):
        raise _Refuse(f"{key} must be a number of mm above 0 with at most 6 decimals, or a list of two [x, y]")
    return tuple(float(v) for v in values)


def _spec(raw: Any) -> dict:
    if not isinstance(raw, dict) or not _REQUIRED <= set(raw) or set(raw) - _REQUIRED - _OPTIONAL:
        raise _Refuse(f"each entry needs {sorted(_REQUIRED)} and takes {sorted(_OPTIONAL)}{spec_check.hint(raw, _REQUIRED | _OPTIONAL)}")
    if not isinstance(raw["footprint"], str) or not isinstance(raw["pad"], str):
        raise _Refuse("footprint and pad must be strings (a pad number is text: \"1\")")
    size, drill, at = _measure(raw, "size_mm"), _measure(raw, "drill_mm"), raw.get("at_mm")
    if size is None and drill is None:
        raise _Refuse("each entry needs size_mm, drill_mm or both")
    if at is not None and not (isinstance(at, list) and len(at) == 2 and all(_finite(v) for v in at)):
        raise _Refuse("at_mm must be a list of two numbers [x, y]: the pad's position in the footprint")
    return {"footprint": raw["footprint"], "pad": raw["pad"], "size": size, "drill": drill, "at": tuple(at) if at else None}


# --- one footprint ------------------------------------------------------------------------------


def _pads(root: Any) -> list[Any]:
    return [n for n in root.children if not n.is_atom and n.name == "pad"]


def _read(node: Any) -> raw_geometry.PadGeometry:
    return raw_geometry.read_pad(node, (0.0, 0.0), 0.0, "footprint", _COPPER)


def _where(node: Any) -> list[float]:
    return [round(v, 6) + 0.0 for v in _read(node).at_mm]


def _choose(root: Any, spec: dict) -> list[Any]:
    """The pad nodes of one request: every pad of that number when they are alike, or the one at ``at_mm``."""
    named = [n for n in _pads(root) if fld._pad_number(n) == spec["pad"]]
    if not named:
        raise _Refuse(f"the footprint has no pad {spec['pad']!r}")
    if spec["at"] is not None:
        named = [n for n in named if math.dist(_read(n).at_mm, spec["at"]) <= _AT_TOL]
        if len(named) != 1:
            raise _Refuse(f"{len(named)} pads {spec['pad']!r} lie at {list(spec['at'])}")
        return named
    kinds = {repr(sorted((k, v) for k, v in fld._pad_props(n, 0.0).items() if k != "at")) for n in named}
    if len(kinds) > 1:
        raise _Refuse(f"the footprint has {len(named)} pads {spec['pad']!r} that are not alike: name one with at_mm, one of {[_where(n) for n in named]}")
    return named


def _drill(node: Any) -> tuple[bool, tuple[float, ...]] | None:
    """``(oval, sizes)`` of a pad's hole, None without one (an SMD pad's drill can hold an offset alone)."""
    atoms = raw_geometry.drill_atoms(raw_geometry.child(node, "drill"))
    if not atoms:
        return None
    oval = str(atoms[0]) == "oval"
    sizes = tuple(raw_geometry.num(v, "drill") for v in (atoms[1:] if oval else atoms))
    if len(sizes) != (2 if oval else 1):
        raise _Refuse("its drill is not one diameter, or oval with two sizes")
    return oval, sizes


def _set(node: Any, spec: dict) -> bool:
    """Write the request into the pad node; False when the pad has these numbers already."""
    raw_geometry.refuse_repeats(node)
    pad, hole = _read(node), _drill(node)
    before = write_layer.serialise(node, compact=True)
    if spec["size"] is not None:
        size = spec["size"] if len(spec["size"]) == 2 else spec["size"] * 2
        if pad.shape not in ("circle", "oval", "rect", "roundrect") or pad.stack_mode != "normal":
            what = "padstack" if pad.stack_mode != "normal" else pad.shape
            raise _Refuse(f"it is a {what} pad: its copper does not follow from its size alone, so the size is not changed")
        if pad.shape == "circle" and size[0] != size[1]:
            raise _Refuse("it is a circle: give one size")
        for i in (0, 1):
            write_layer.set_number(raw_geometry.child(node, "size"), i, size[i])
    if spec["drill"] is not None:
        if hole is None:
            raise _Refuse(f"it is a pad of type {pad.kind} without a hole, so it takes no drill_mm")
        if hole[0] != (len(spec["drill"]) == 2):
            raise _Refuse(f"its drill is {'oval: give drill_mm as [x, y]' if hole[0] else 'round: give drill_mm as one number'} (the form of a drill is not changed)")
        drill = raw_geometry.child(node, "drill")
        places = [i for i, c in enumerate(drill.children) if c.is_atom and str(c.value) != "oval"]
        for i, value in zip(places, spec["drill"], strict=True):
            write_layer.set_number(drill, i, value)
    if (hole := _drill(node)) is not None:
        copper, limits = _read(node).size_mm, hole[1] if hole[0] else hole[1] * 2
        if any(d > c or (d == c and pad.kind == "thru_hole") for d, c in zip(limits, copper, strict=True)):
            raise _Refuse(f"a hole of {' x '.join(f'{v:g}' for v in hole[1])} mm leaves no copper of a {copper[0]:g} x {copper[1]:g} mm pad")
    return write_layer.serialise(node, compact=True) != before


def _not_plain(node: Any, pad: raw_geometry.PadGeometry) -> str | None:
    """Why this pad's copper is not proven to be its plain shape at its ``(at)``, or None."""
    if why := _unread_form(node):
        return why
    if pad.stack_mode != "normal":
        return "a padstack"
    if pad.shape not in ("circle", "oval", "rect", "roundrect") or pad.chamfered:
        return f"a {'chamfered' if pad.chamfered else pad.shape} pad"
    return None


def _ring(node: Any) -> float | dict:
    """The annular ring in mm, or why it is not computed. The hole is in the middle, so the nearest edge is the shorter side."""
    pad, hole = _read(node), _drill(node)
    why = _not_plain(node, pad)
    if hole is None or pad.kind != "thru_hole":
        why = "no plated hole"
    elif hole[0]:
        why = "an oval drill"
    if why:
        return {"not_computed": why}
    return round((min(pad.copper[0].extent_mm) - hole[1][0]) / 2, 6)


def _layers(node: Any) -> set[str]:
    return raw_geometry.node_copper_layers(node, [name for name, _ in _COPPER])


def _outline(node: Any) -> tuple[Any, float]:
    pad = _read(node)
    if why := _not_plain(node, pad):
        raise _Refuse(why)
    outline = raw_geometry.pad_outline(pad, pad.copper[0])
    if outline is None:
        raise _Refuse("its outline is not proven")
    centre, hx, hy, radius = outline
    return changed_copper._rect(centre, (2 * hx, 2 * hy), pad.angle_deg), radius


def _nearest(root: Any, index: int) -> dict:
    """The smallest copper distance from the pad at ``index`` of ``_pads`` to a pad with another number, and the pads left out."""
    pads = _pads(root)
    node = pads[index]
    out: dict[str, Any] = {"distance_mm": None, "to_pad": None, "not_computed": []}
    try:
        if not _read(node).carries_copper:
            raise _Refuse("a hole without copper")
        core, radius = _outline(node)
        layers = _layers(node)
    except (_Refuse, raw_geometry.RawGeometryError) as exc:
        return {**out, "not_computed": [{"pad": fld._pad_number(node), "at_mm": _where(node), "reason": str(exc)}]}
    for other in pads:
        if other is node or (fld._pad_number(other) == fld._pad_number(node) and fld._pad_number(node)):
            continue
        try:
            if not layers & _layers(other):
                continue
            if not _read(other).carries_copper:
                raise _Refuse("a hole without copper")
            far, r = _outline(other)
        except (_Refuse, raw_geometry.RawGeometryError) as exc:
            out["not_computed"].append({"pad": fld._pad_number(other), "at_mm": _where(other), "reason": str(exc)})
            continue
        distance = round(max(core.distance(far) - radius - r, 0.0), 4)
        if out["distance_mm"] is None or distance < out["distance_mm"]:
            out.update(distance_mm=distance, to_pad=fld._pad_number(other))
    return out


def _facts(root: Any, index: int) -> dict:
    node = _pads(root)[index]
    hole = _drill(node)
    return {
        "size_mm": list(_read(node).size_mm), "drill_mm": None if hole is None else list(hole[1]) if hole[0] else hole[1][0],
        "annular_ring_mm": _ring(node), "nearest_pad": _nearest(root, index),
    }  # fmt: skip


def _load(base: Path, name: str, project: Path) -> Any:
    file = base / f"{name}.kicad_mod"
    if not library_names.exact_case(file):
        raise _Refuse(f"{file.name} is not in {base.name}")
    if problem := library_names.own_file_problem(project, file):
        raise _Refuse(f"{file.name} is not changed: {problem}")
    root = write_layer.load(file)
    if root.name != "footprint":
        raise _Refuse("the footprint is in an old format: save it once with KiCad first")
    if _pad_facts(root) != _pad_facts(_library_as_kicad_reads(file)):
        raise _Refuse("KiCad reads its pads differently from the file's text")
    return root


def _plan_footprint(base: Path, project: Path, specs: list[dict]) -> dict:
    """The changed tree of one footprint, its rows and the refused requests."""
    name = specs[0]["footprint"]
    rows, refused, taken = [], [], {}
    try:
        old, new = _load(base, name, project), _load(base, name, project)
    except Exception as exc:  # noqa: BLE001 - what cannot be read is refused, never planned
        why = str(exc) if isinstance(exc, _Refuse) else f"the footprint cannot be read: {exc}"
        return {"name": name, "rows": [], "refused": [{"footprint": name, "pad": s["pad"], "reason": why} for s in specs]}
    for spec in specs:
        who = {"footprint": name, "pad": spec["pad"]}
        saved = {}
        try:
            nodes = _choose(new, spec)
            indexes = [next(i for i, p in enumerate(_pads(new)) if p is n) for n in nodes]
            if any(i in taken for i in indexes):
                raise _Refuse("another entry of this call already changes this pad")
            for node in nodes:
                saved[id(node)] = (node, copy.deepcopy(node.children))
            changed = [_set(node, spec) for node in nodes]
            if not any(changed):
                raise _Refuse("the pad has this size and drill already")
        except Exception as exc:  # noqa: BLE001
            for node, children in saved.values():
                node.children[:] = children
            refused.append({**who, "reason": str(exc) if isinstance(exc, _Refuse) else f"the pad cannot be read: {exc}"})
            continue
        for i in indexes:
            taken[i] = who
    for i, who in sorted(taken.items()):
        rows.append({**who, "at_mm": _where(_pads(new)[i]), "before": _facts(old, i), "after": _facts(new, i)})
    return {"name": name, "rows": rows, "refused": refused, "old": old, "new": new, "changed": sorted(taken)}


# --- the placed copies --------------------------------------------------------------------------


def _copies(
    project: Path, boards: list[tuple[str, Any]], nicks: library_names.Nicknames, one: dict,
    differs: Callable[[Any, Any], Any] = fld.compare_footprint,
) -> list[dict]:
    """Per board the copies of this footprint, by whether they equal the library file before and after the change."""
    out = []
    for board, root in boards:
        row: dict[str, Any] = {"board": board, "differ_now": [], "differed_before_too": [], "equal_after": [], "not_compared": []}
        for node in root.children:
            if node.is_atom or node.name not in ("footprint", "module"):
                continue
            nick, sep, name = str(node.get_string(0) or "").rpartition(":")
            if library_names.plain(name) != library_names.plain(one["name"]) or (sep and nicks.state(nick, project / board) == library_names.OTHER):
                continue
            who = raw_geometry.reference_of(node) or "(no reference)"
            try:
                if not sep or nicks.state(nick, project / board) != library_names.THIS:
                    raise ValueError(f"it is {node.get_string(0)!r}, and whether that is this library is not known")
                before, after = bool(differs(one["old"], node)), bool(differs(one["new"], node))
            except Exception as exc:  # noqa: BLE001 - listed, never counted as equal
                row["not_compared"].append({"reference": who, "reason": str(exc)})
                continue
            row["equal_after" if not after else "differed_before_too" if before else "differ_now"].append(who)
        if any(row[k] for k in row if k != "board"):
            out.append({k: sorted(v) if v and isinstance(v[0], str) and k != "board" else v for k, v in row.items() if v})
    return out


def _library(project: Path, library_name: str, library_dir: str) -> Path:
    return project / Path(*library_dir.replace("\\", "/").split("/")) / f"{library_name}.pretty"


def _project_boards(project: Path, base: Path) -> tuple[list[tuple[str, Any]], list[dict], library_names.Nicknames]:
    """The boards below the project folder, what of it could not be read, and what each nickname means for ``base``."""
    folder = library_names.walk(project)
    nicks = library_names.Nicknames(project, folder, "fp", base)
    boards, unread = [], list(folder.unread)
    for file in folder.files:
        if file.suffix.casefold() == ".kicad_pcb":
            try:
                boards.append((library_names.shown(file, project), write_layer.load(file)))
            except Exception as exc:  # noqa: BLE001
                unread.append({"file": library_names.shown(file, project), "reason": f"the board cannot be read: {exc}"})
    return boards, unread, nicks


def _plan(src: Path, specs: list[dict], library_name: str, library_dir: str) -> dict:
    """Read-only. ``trees`` holds the changed footprints; the rest is the report."""
    project = src.parent
    base = _library(project, library_name, library_dir)
    if not base.is_dir():
        raise _Refuse(f"{base.name} is not a folder below the board")
    if problem := library_names.own_file_problem(project, base):
        raise _Refuse(f"the library {base.name} is not changed: {problem}")
    boards, unread, nicks = _project_boards(project, base)
    trees, pads, refused, copies = {}, [], [], {}
    for name in dict.fromkeys(s["footprint"] for s in specs):
        one = _plan_footprint(base, project, [s for s in specs if s["footprint"] == name])
        refused += one["refused"]
        if one["rows"]:
            trees[name] = one
            pads += one["rows"]
            copies[name] = _copies(project, boards, nicks, one)
    return {"trees": trees, "report": {"pads": pads, "refused": refused, "placed_copies": copies, "boards_not_read": unread}}


def _digest(plan: dict) -> str:
    texts = [(n, write_layer.serialise(t["old"], compact=True), write_layer.serialise(t["new"], compact=True)) for n, t in plan["trees"].items()]
    return hashlib.sha256(repr((texts, plan["report"]["placed_copies"])).encode()).hexdigest()


# --- propose, confirm ---------------------------------------------------------------------------


def board_problem(src: Path) -> dict | None:
    """The refusal of a board path these tools cannot start from, or None."""
    if not src.is_file() or src.suffix != ".kicad_pcb":
        return {"status": "incomplete", "reason": f"{src.name} is not a readable .kicad_pcb"}
    if src.is_symlink():
        return {"status": "error", "reason": f"{src.name} is a link: name the board in its own project folder"}
    return None


def left_out_boards(src: Path) -> list[str]:
    """The other boards beside ``src``: ``checkpoint.copy_project`` does not take them into a revision."""
    return sorted(p.name for p in src.parent.glob("*.kicad_pcb") if p.name != src.name)


@checkpoint.reads_before_issue
def propose_library_pad_sizes(
    pcb_path: str | Path, pads: list[dict], library_name: str = "project_parts", library_dir: str = "lib", output_dir: str | Path | None = None,
) -> dict:
    """Dry run: per pad its size, drill, annular ring and nearest pad before and after. Writes nothing."""
    src = Path(pcb_path).absolute()
    if refusal := board_problem(src):
        return refusal
    if (problem := library_names.library_problem(library_name, library_dir)) is not None:
        return {"status": "error", "reason": problem}
    if not isinstance(pads, list) or not pads:
        return {"status": "error", "reason": "pads must be a non-empty list"}
    try:
        specs = [_spec(p) for p in pads]
    except _Refuse as exc:
        return {"status": "error", "reason": str(exc)}
    if problem := _names_problem([s["footprint"] for s in specs]):
        return {"status": "error", "reason": problem}
    resolved = src.resolve()
    out_dir = Path(output_dir).absolute() if output_dir else checkpoint.default_output_dir(resolved, "_pad_sizes")
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the pad change"):
        return {"status": "error", "reason": problem}
    try:
        plan = _plan(src, specs, library_name, library_dir)
    except _Refuse as exc:
        return {"status": "error", "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"status": "incomplete", "reason": f"could not plan the change: {exc}"}
    report = plan["report"]
    if not report["pads"]:
        return {"status": "nothing_to_do", "revision_token": None, "reason": "no requested pad can be changed", **report}
    asked = {(r["footprint"], r["pad"]) for r in report["pads"]}
    payload = {
        "out_dir": str(out_dir), "lib": library_name, "dir": library_dir, "digest": _digest(plan), "report": report,
        "specs": [s for s in specs if (s["footprint"], s["pad"]) in asked],
    }  # fmt: skip
    try:
        token = _PENDING.issue(src, payload)
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    return {
        "status": "proposed", "revision_token": token, "output_pcb": str(out_dir / src.name),
        "note": "creates a new project revision; the original is untouched. Call confirm_library_pad_sizes to apply. "
                "A distance of 0 means that the copper of two pads touches. Holes are not measured against each other or against copper.",
        **({"boards_not_in_the_revision": left} if (left := left_out_boards(src)) else {}), **report,
    }  # fmt: skip


def _write(src: Path, entry: dict, tmp: Path) -> dict:
    plan = _plan(src, entry["specs"], entry["lib"], entry["dir"])  # the source: a revision leaves out the project's other boards
    if _digest(plan) != entry["digest"]:
        raise checkpoint.Failed("error", _DRIFT, note=_STALE, stale=True)
    pcb = checkpoint.copy_project(src, tmp, max_bytes=_MAX_COPY_BYTES)
    base = _library(pcb.parent, entry["lib"], entry["dir"])
    done = []
    for name, one in plan["trees"].items():
        file = base / f"{name}.kicad_mod"
        old = [write_layer.serialise(n, compact=True) for n in one["old"].children]
        if [write_layer.serialise(n, compact=True) for n in write_layer.load(file).children] != old:
            raise checkpoint.Failed("error", _DRIFT, note=_STALE, stale=True)
        pads = _pads(one["old"])
        places = {i for i, n in enumerate(one["old"].children) if any(n is pads[k] for k in one["changed"])}
        done.append({"file": file, "old": old, "places": places, "want": {i: _planned(one["new"].children[i]) for i in places},
                     "rest": {i: _planned(one["old"].children[i])["rest"] for i in places}})  # before the write, so that it cannot shape it
        write_layer.save(one["new"], file)
    return {"done": done}


def _planned(node: Any) -> dict:
    """A pad as the self-check compares it: its numbers, and everything else as text."""
    hole = _drill(node)
    bare = copy.deepcopy(node)
    for name in ("size", "drill"):
        part = raw_geometry.child(bare, name)
        if part is not None:
            part.children[:] = [c for c in part.children if not c.is_atom or str(c.value) == "oval"]
    return {"size": tuple(_read(node).size_mm), "drill": hole, "rest": write_layer.serialise(bare, compact=True)}


def _verify(_tmp: Path, state: dict) -> dict:
    bad: list[dict] = []
    for d in state["done"]:
        file = d["file"]
        try:
            fresh = write_layer.load(file)
            texts = [write_layer.serialise(n, compact=True) for n in fresh.children]
            kicad = _pad_facts(_library_as_kicad_reads(file))
            if len(texts) != len(d["old"]):
                bad.append(checkpoint.mismatch(file.name, "nodes", len(d["old"]), len(texts)))
                continue
            for i, (old, new) in enumerate(zip(d["old"], texts, strict=True)):
                if i not in d["places"]:
                    if old != new:
                        bad.append(checkpoint.mismatch(file.name, f"node {i}", "unchanged", "changed"))
                    continue
                got = _planned(fresh.children[i])
                if got != d["want"][i] or got["rest"] != d["rest"][i]:
                    bad.append(checkpoint.mismatch(file.name, f"pad {fld._pad_number(fresh.children[i])}", "only the planned size and drill changed", "a difference"))
            if kicad != _pad_facts(fresh):
                bad.append(checkpoint.mismatch(file.name, "pads", "KiCad reads them as planned", "a difference"))
        except Exception as exc:  # noqa: BLE001
            bad.append(checkpoint.mismatch(file.name, "footprint", "a footprint that parses and reads", str(exc)))
    if bad:
        raise checkpoint.NotVerified(f"{len(bad)} difference(s) between the plan and the saved footprints (first: {bad[0]['item']}); nothing is written", bad)
    return {}


def confirm_library_pad_sizes(pcb_path: str | Path, revision_token: str) -> dict:
    """Apply a proposal onto a new project revision; verified before it is moved into place."""
    src = Path(pcb_path).absolute()
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    out_dir = Path(entry["out_dir"])
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the pad change"):
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(
        out_dir, source_pcb=src, write=lambda tmp: _write(src, entry, tmp), verify=_verify, success="written",
        before_verified="the pad change failed before a revision was verified", note=_KEPT,
    )  # fmt: skip
    if built.get("stale") or built["status"] == "written":
        _PENDING.spend(revision_token)
    if built["status"] == "written":
        report = entry["report"]
        built.update(output_pcb=str(out_dir / src.name), pads=report["pads"], placed_copies=report["placed_copies"], boards_not_read=report["boards_not_read"])
        built["note"] = (
            "Only the library footprints changed. " + ("Placed copies still have the old pads: run propose_library_footprint_update on output_pcb. "
                                                       if any(report["placed_copies"].values()) else "")
            + "This is not a routing or done claim."
        )
        if left := left_out_boards(src):
            built["boards_not_in_the_revision"] = left
    return built
