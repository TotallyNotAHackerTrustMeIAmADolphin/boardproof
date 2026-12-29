"""The 3D model paths of footprints in the project's own libraries: check them, set or remove one (GitHub issue 719).

A path is resolved by ``model_paths`` as one of a board is; the only difference is that the folder of the footprint's
library is the folder that is read, not one a nickname has to be looked up for. What cannot be checked is named and never
counts as found.

``check_libraries`` (read-only, part of ``check_project``) reads the ``*.pretty`` libraries of the project. The
propose/confirm pair changes only the path of a ``(model ...)``, or adds or drops a whole one; offset, scale, rotation,
visibility and every other node stay. ``update_warnings`` is for ``propose_library_footprint_update``.
"""

from __future__ import annotations

import copy
import hashlib
import os
import time
from pathlib import Path
from typing import Any

from kicad_tools.sexp import SExp

from boardproof import checkpoint, gate_state, kicad_lock, library_names, library_pad_sizes, model_paths, output_detail, raw_geometry, spec_check, write_layer
from boardproof.courtyard_rewrite import _library_as_kicad_reads, _names_problem

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the project, a library footprint or a model file that a new path names changed since the proposal was made: re-run propose_library_model_paths"
_KEPT = "nothing was written and the revision_token is still valid"
_STALE = "nothing was written; the proposal is stale and its revision_token is spent"
_MAX_COPY_BYTES = 512 * 1024 * 1024
_KEYS = {"footprint", "path", "remove", "model", "index"}
_PREFIXES = ("${KIPRJMOD}/", "$(KIPRJMOD)/")
_Refuse = library_pad_sizes._Refuse


class _LibraryModels(model_paths._Models):
    """``model_paths._Models`` for the footprints of a library folder: ``library`` is that folder, not a nickname."""

    def _library_folder(self, nick: str) -> str | None:
        return nick or None


def _resolver(project: Path, board: Path) -> _LibraryModels:
    return _LibraryModels(project / board.name, set())


def _state(resolver: Any, text: str, library: str, embedded: set[str]) -> dict:
    """``resolves``: True, False, or None when it could not be checked; with the reason unless True."""
    try:
        resolver.find(text, library, embedded)
    except model_paths._Missing as exc:
        return {"resolves": False, "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001 - what cannot be told is not checked, never resolved
        return {"resolves": None, "reason": str(exc) or type(exc).__name__}
    return {"resolves": True}


def _path_of(model: Any) -> str:
    return str(model.get_string(0) or "")


def _models(root: Any) -> list[Any]:
    return root.find_children("model")


# --- check --------------------------------------------------------------------------------------


def _foreign_project(folder: Path, project: Path) -> bool:
    """Whether a folder between ``folder`` and the project folder holds a project of its own."""
    return any(any(at.glob("*.kicad_pro")) for at in (folder, *folder.parents) if at != project and at.is_relative_to(project))


def check_libraries(project: str | Path, board: str | Path, detail: bool = False) -> dict[str, Any] | None:
    """Every model path of every footprint in the project's own libraries, per library and footprint; None when the project
    has no library. The folders a new revision leaves out (version control, caches, virtualenvs, ``*-backups``) are not searched. ``board`` names the project (it need not exist). ``all_resolved`` is true only when every visible model
    of every footprint found was checked and has a file."""
    project = Path(project).absolute()
    folder = library_names.walk(project)
    gaps: list[dict] = [{"library": u["file"], "reason": u["reason"]} for u in folder.unread]
    libraries = {f.parent for f in folder.files if f.suffix == ".kicad_mod" and f.parent.name.casefold().endswith(".pretty")}
    try:
        nicks = library_names.Nicknames(project, folder, "fp", project / "none.pretty")
        gaps += [{"library": u["file"], "reason": u["reason"]} for u in nicks.unread]
        real = Path(os.path.realpath(project))
        for path in nicks.libraries:
            if not path.is_relative_to(project) and Path(os.path.realpath(path)).is_relative_to(real):
                path = project / Path(os.path.realpath(path)).relative_to(real)  # the same folder, spelled another way
            if not path.is_relative_to(project):
                gaps.append({"library": str(path), "reason": "a table of the project names it, but it is not below the project folder: not checked"})
            elif path.is_dir() and any(path.glob("*.kicad_mod")):
                libraries.add(path)
    except Exception as exc:  # noqa: BLE001
        gaps.append({"library": "fp-lib-table", "reason": f"the library tables could not be read: {exc}"})
    if not libraries and not gaps:
        return None

    resolver: _LibraryModels | None = None
    refused = ""
    try:
        resolver = _resolver(project, Path(board))
    except Exception as exc:  # noqa: BLE001
        refused = str(exc) or type(exc).__name__
    rows, totals = [], {"unresolved": 0, "not_checked": 0}
    for library in sorted(libraries):
        name = library_names.shown(library, project)
        if _foreign_project(library, project):
            gaps.append({"library": name, "reason": "it lies in a folder with a .kicad_pro of its own, so which folder KIPRJMOD is cannot be told"})
            continue
        found: dict[str, list[dict]] = {"unresolved": [], "not_checked": []}
        files = sorted(library.glob("*.kicad_mod"))
        models = hidden = 0
        for file in files:
            try:
                root = write_layer.load(file)
                if root.name not in ("footprint", "module"):
                    raise ValueError("it is not a footprint")
                embedded = model_paths._embedded(root)
                entries = [(_path_of(m), model_paths._hidden(m)) for m in _models(root)]
            except Exception as exc:  # noqa: BLE001
                found["not_checked"].append({"footprint": file.stem, "reason": f"the footprint cannot be read: {type(exc).__name__}: {exc}"})
                continue
            for text, is_hidden in entries:
                if is_hidden:
                    hidden += 1
                    continue
                models += 1
                state = {"resolves": None, "reason": refused} if resolver is None else _state(resolver, text, str(library), embedded)
                if state["resolves"] is not True:
                    kind = "unresolved" if state["resolves"] is False else "not_checked"
                    found[kind].append({"footprint": file.stem, "path": text, "reason": state["reason"]})
        row: dict[str, Any] = {"library": name, "footprints": len(files), "models": models, "hidden_models": hidden}
        for kind, entries_ in found.items():
            totals[kind] += len(entries_)
            row.update(output_detail.listing(kind, entries_, detail))
        rows.append(row)
    complete = not totals["not_checked"] and not gaps
    out: dict[str, Any] = {
        "status": "ok" if complete else "incomplete", "all_resolved": complete and not totals["unresolved"],
        "unresolved_count": totals["unresolved"], "not_checked_count": totals["not_checked"] + len(gaps), "libraries": rows,
        **(output_detail.listing("libraries_not_checked", gaps, detail) if gaps else {}), "note": model_paths.NOT_READ,
    }  # fmt: skip
    if not out["all_resolved"]:
        out["warning"] = "Not every 3D model path of the project's libraries resolves or was checked. propose_library_model_paths sets one right."
    return out


# --- warning of the footprint update ------------------------------------------------------------


def update_warnings(pcb: Path, board: Any, rows: list[dict], load_library: Any) -> list[dict]:
    """For the compared footprints: where the placed one has a model path that resolves and the library footprint has
    another that does not (or cannot be checked). ``load_library(lib_id)`` returns the library footprint."""
    placed: dict[str, list[Any]] = {}
    for node in board.find_children("footprint"):
        placed.setdefault(raw_geometry.reference_of(node) or "", []).append(node)
    out, resolver = [], None
    for row in rows:
        ref, lib_id = row.get("reference"), row.get("library_id")
        try:
            lib = load_library(lib_id)
        except Exception:  # noqa: BLE001 - the update lists such a footprint as refused and changes nothing
            continue
        for node in placed.get(ref, []):
            here, there = {_path_of(m) for m in _models(node)}, {_path_of(m) for m in _models(lib)}
            if not here - there or not there - here:
                continue
            try:
                if resolver is None:
                    resolver = model_paths._Models(pcb, model_paths._embedded(board))
                nick = str(lib_id).rpartition(":")[0]
                kept = [p for p in sorted(here - there) if _state(resolver, p, nick, model_paths._embedded(node))["resolves"]]
                new = [(p, _state(resolver, p, nick, model_paths._embedded(lib))) for p in sorted(there - here)]
            except Exception as exc:  # noqa: BLE001
                out.append({"reference": ref, "library_id": lib_id, "reason": f"the model paths could not be checked: {exc}"})
                continue
            bad = [{"path": p, **state} for p, state in new if state["resolves"] is not True]
            if kept and bad:
                out.append({"reference": ref, "library_id": lib_id, "board_paths": kept, "library_paths": bad,
                            "reason": "this tool keeps the board's model path; replacing the whole footprint with the library's (KiCad's "
                                      "Update Footprints from Library) would replace a path that resolves with one that does not or was not checked"})
    return out


# --- propose, confirm ---------------------------------------------------------------------------


def _spec(raw: Any) -> dict:
    if not isinstance(raw, dict) or "footprint" not in raw or set(raw) - _KEYS:
        raise _Refuse(f"each entry needs footprint, path or remove, and takes model and index{spec_check.hint(raw, _KEYS)}")
    path, remove, model, index = raw.get("path"), raw.get("remove"), raw.get("model"), raw.get("index")
    if not isinstance(raw["footprint"], str):
        raise _Refuse("footprint must be a string")
    if remove not in (None, False, True) or (path is None) == (remove is not True):
        raise _Refuse("each entry needs either path (a model file of the project) or remove: true")
    if path is not None and (not isinstance(path, str) or not path.strip()):
        raise _Refuse("path must be a non-empty string")
    if model is not None and not isinstance(model, str):
        raise _Refuse("model must be a string: the model path the footprint has now")
    if index is not None and (isinstance(index, bool) or not isinstance(index, int) or index < 1):
        raise _Refuse("index must be a whole number from 1: the place of the model among the footprint's models")
    return {"footprint": raw["footprint"], "path": path, "model": model, "index": index}


def _project_model(project: Path, text: str) -> str:
    """The ``${KIPRJMOD}`` path to write for the file ``text`` names, which must be a file of the project itself."""
    rest = text.replace("\\", "/")
    for prefix in _PREFIXES:
        rest = rest.removeprefix(prefix)
    if "$" in rest or "://" in rest:
        raise _Refuse("the new path must name a file of the project: relative to the project folder, with ${KIPRJMOD}/ or absolute, without another variable")
    if os.path.isabs(rest):
        flat = Path(os.path.normpath(rest))
        if not flat.is_relative_to(project):
            raise _Refuse("the new path is not below the project folder, as the board's path spells it")
        rest = flat.relative_to(project).as_posix()
    parts = [p for p in rest.split("/") if p not in ("", ".")]
    if not parts or ".." in parts or ":" in parts[0]:
        raise _Refuse("the new path must lead down from the project folder, without '..'")
    if any(gate_state._skipped_dir(p) or kicad_lock.is_lock_name(p) for p in parts):
        raise _Refuse("the new path lies in a folder or has a name that a new project revision leaves out")
    file = project.joinpath(*parts)
    if problem := library_names.own_file_problem(project, file):
        raise _Refuse(f"the new path is not taken: {problem}")
    if not all(library_names.exact_case(project.joinpath(*parts[: i + 1])) for i in range(len(parts))):
        raise _Refuse(f"the project has no file {'/'.join(parts)} (upper and lower case count)")
    written = _PREFIXES[0] + "/".join(parts)
    write_layer.check_text(written)
    return written


def _number_list(model: Any, name: str, default: float) -> tuple[float, ...]:
    node = model.find(name)
    if node is None:
        return (default,) * 3
    xyz = node.find("xyz")
    return tuple(raw_geometry.num(c.value, name) for c in xyz.children)


def _entry(model: Any) -> tuple:
    """One ``(model)`` as KiCad means it; raises for a form not read here (the old ``(at)``)."""
    other = [c for c in model.children[1:] if not (c.is_atom and str(c.value) == "hide") and (c.is_atom or c.name not in ("offset", "scale", "rotate", "hide", "opacity"))]
    if other:
        raise ValueError(f"the model {_path_of(model)!r} has settings this tool does not read")
    opacity = model.find("opacity")
    return (
        _path_of(model), _number_list(model, "offset", 0.0), _number_list(model, "scale", 1.0), _number_list(model, "rotate", 0.0),
        model_paths._hidden(model), 1.0 if opacity is None else raw_geometry.num(opacity.children[0].value, "opacity"),
    )  # fmt: skip


def _entries(root: Any) -> list[tuple]:
    return sorted(_entry(m) for m in _models(root))


def _new_model(path: str) -> SExp:
    def xyz(name: str, value: int) -> SExp:
        return SExp.list(name, SExp.list("xyz", *(write_layer.number(value) for _ in range(3))))

    return SExp.list("model", write_layer.string(path), xyz("offset", 0), xyz("scale", 1), xyz("rotate", 0))


def _choose(models: list[Any], spec: dict) -> int | None:
    """The place of the named model among ``models``; None to add the first one."""
    paths = [_path_of(m) for m in models]
    if not models:
        if spec["path"] is None or spec["model"] is not None or spec["index"] is not None:
            raise _Refuse("the footprint has no model")
        return None
    if spec["index"] is not None:
        at = spec["index"] - 1
        if at >= len(models) or spec["model"] not in (None, paths[at]):
            raise _Refuse(f"index {spec['index']} is not that model; the footprint's models are {paths}")
        return at
    if spec["model"] is not None:
        found = [i for i, p in enumerate(paths) if p == spec["model"]]
        if len(found) != 1:
            raise _Refuse(f"{len(found)} models have the path {spec['model']!r}; name one by model or index, of {paths}")
        return found[0]
    if len(models) > 1:
        raise _Refuse(f"the footprint has {len(models)} models: name one by model or index, of {paths}")
    return 0


def _facts(resolver: Any, path: str, base: Path, embedded: set[str]) -> dict:
    return {"path": path, **_state(resolver, path, str(base), embedded)}


def _plan_footprint(base: Path, project: Path, resolver: Any, specs: list[dict]) -> dict:
    name = specs[0]["footprint"]
    refused: list[dict] = []
    try:
        old = library_pad_sizes._load(base, name, project)
        new = library_pad_sizes._load(base, name, project)
        if _entries(old) != _entries(_library_as_kicad_reads(base / f"{name}.kicad_mod")):
            raise _Refuse("KiCad reads its models differently from the file's text")
        embedded = model_paths._embedded(old)
    except Exception as exc:  # noqa: BLE001 - what cannot be read is refused, never planned
        why = str(exc) if isinstance(exc, _Refuse) else f"the footprint cannot be read: {exc}"
        return {"name": name, "rows": [], "refused": [{"footprint": name, "reason": why}]}
    originals = _models(new)
    taken: dict[int | None, dict] = {}
    rows = []
    for spec in specs:
        try:
            at = _choose(originals, spec)
            if at in taken:
                raise _Refuse("another entry of this call already changes this model")
            written = None
            if spec["path"] is not None:
                written = _project_model(project, spec["path"])
                checkpoint.mark_file(project / written.removeprefix(_PREFIXES[0]))  # before it is read
                state = _state(resolver, written, str(base), embedded)
                if state["resolves"] is not True:
                    raise _Refuse(f"the new path {written} does not resolve or could not be checked: {state['reason']}")
                if at is not None and _path_of(originals[at]) == written:
                    raise _Refuse("the model has this path already")
        except Exception as exc:  # noqa: BLE001
            refused.append({"footprint": name, **({"model": spec["model"]} if spec["model"] is not None else {}),
                            "reason": str(exc) if isinstance(exc, _Refuse) else f"not changed: {exc}"})
            continue
        taken[at] = {"at": at, "path": written}
        before = None if at is None else _facts(resolver, _path_of(originals[at]), base, embedded)
        entry = _entry(originals[at]) if at is not None else _entry(_new_model(written))
        rows.append({
            "footprint": name, "action": "add" if at is None else "remove" if written is None else "set",
            **({} if at is None else {"index": at + 1}), "old": before,
            "new": None if written is None else _facts(resolver, written, base, embedded),
            "offset": list(entry[1]), "scale": list(entry[2]), "rotate": list(entry[3]), "hidden": entry[4],
        })  # fmt: skip
    gone = []
    for one in taken.values():
        if one["at"] is None:
            new.children.append(_new_model(one["path"]))
        elif one["path"] is None:
            gone.append(originals[one["at"]])
        else:
            write_layer.set_string(originals[one["at"]], 0, one["path"])
    new.children[:] = [c for c in new.children if not any(c is g for g in gone)]
    return {"name": name, "rows": rows, "refused": refused, "old": old, "new": new, "ops": list(taken.values())}


def _plan(src: Path, specs: list[dict], library_name: str, library_dir: str) -> dict:
    """Read-only. ``trees`` holds the changed footprints; the rest is the report."""
    project = src.parent
    base = library_pad_sizes._library(project, library_name, library_dir)
    if not base.is_dir():
        raise _Refuse(f"{base.name} is not a folder below the board")
    if problem := library_names.own_file_problem(project, base):
        raise _Refuse(f"the library {base.name} is not changed: {problem}")
    if _foreign_project(base, project):
        raise _Refuse(f"{base.name} lies in a folder with a .kicad_pro of its own, so which folder KIPRJMOD is cannot be told")
    boards, unread, nicks = library_pad_sizes._project_boards(project, base)
    resolver = _resolver(project, src)
    trees, changes, refused, copies = {}, [], [], {}
    for name in dict.fromkeys(s["footprint"] for s in specs):
        one = _plan_footprint(base, project, resolver, [s for s in specs if s["footprint"] == name])
        refused += one["refused"]
        if one["rows"]:
            trees[name] = one
            changes += one["rows"]
            copies[name] = library_pad_sizes._copies(project, boards, nicks, one, lambda lib, node: _entries(lib) != _entries(node))
    return {"trees": trees, "report": {"models": changes, "refused": refused, "placed_copies": copies, "boards_not_read": unread}}


def _digest(plan: dict) -> str:
    texts = [(n, write_layer.serialise(t["old"], compact=True), write_layer.serialise(t["new"], compact=True)) for n, t in plan["trees"].items()]
    return hashlib.sha256(repr((texts, plan["report"]["models"], plan["report"]["placed_copies"])).encode()).hexdigest()


@checkpoint.reads_before_issue
def propose_library_model_paths(
    pcb_path: str | Path, models: list[dict], library_name: str = "project_parts", library_dir: str = "lib", output_dir: str | Path | None = None,
) -> dict:
    """Dry run: per model the old and the new path, whether each resolves, and the placed copies. Writes nothing."""
    src = Path(pcb_path).absolute()
    if refusal := library_pad_sizes.board_problem(src):
        return refusal
    if (problem := library_names.library_problem(library_name, library_dir)) is not None:
        return {"status": "error", "reason": problem}
    if not isinstance(models, list) or not models:
        return {"status": "error", "reason": "models must be a non-empty list"}
    try:
        specs = [_spec(m) for m in models]
    except _Refuse as exc:
        return {"status": "error", "reason": str(exc)}
    if problem := _names_problem([s["footprint"] for s in specs]):
        return {"status": "error", "reason": problem}
    resolved = src.resolve()
    out_dir = Path(output_dir).absolute() if output_dir else checkpoint.default_output_dir(resolved, "_model_paths")
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the model path change"):
        return {"status": "error", "reason": problem}
    try:
        plan = _plan(src, specs, library_name, library_dir)
    except _Refuse as exc:
        return {"status": "error", "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"status": "incomplete", "reason": f"could not plan the change: {exc}"}
    report = plan["report"]
    if not report["models"]:
        return {"status": "nothing_to_do", "revision_token": None, "reason": "no requested model can be changed", **report}
    payload = {"out_dir": str(out_dir), "lib": library_name, "dir": library_dir, "digest": _digest(plan), "report": report, "specs": specs}
    # a model file is not part of the project's revision hash, so each one to be written is named to it
    used = [src.parent / row["new"]["path"].removeprefix(_PREFIXES[0]) for row in report["models"] if row["new"]]
    try:
        token = _PENDING.issue(src, payload, extra_files=used)
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    return {
        "status": "proposed", "revision_token": token, "output_pcb": str(out_dir / src.name),
        "note": "creates a new project revision; the original is untouched. Call confirm_library_model_paths to apply. " + model_paths.NOT_READ,
        **({"boards_not_in_the_revision": left} if (left := library_pad_sizes.left_out_boards(src)) else {}), **report,
    }  # fmt: skip


def _split(root: Any) -> tuple[list[str], list[tuple[str, str]]]:
    """The other nodes as text, and each model as (path, the model without its path as text)."""
    rest, models = [], []
    for node in root.children:
        if not node.is_atom and node.name == "model":
            bare = copy.deepcopy(node)
            del bare.children[0]
            models.append((_path_of(node), write_layer.serialise(bare, compact=True)))
        else:
            rest.append(write_layer.serialise(node, compact=True))
    return rest, models


def _write(src: Path, entry: dict, tmp: Path) -> dict:
    plan = _plan(src, entry["specs"], entry["lib"], entry["dir"])
    if _digest(plan) != entry["digest"]:
        raise checkpoint.Failed("error", _DRIFT, note=_STALE, stale=True)
    pcb = checkpoint.copy_project(src, tmp, max_bytes=_MAX_COPY_BYTES)
    base = library_pad_sizes._library(pcb.parent, entry["lib"], entry["dir"])
    done = []
    for name, one in plan["trees"].items():
        file = base / f"{name}.kicad_mod"
        rest, models = _split(one["old"])
        if _split(write_layer.load(file)) != (rest, models):
            raise checkpoint.Failed("error", _DRIFT, note=_STALE, stale=True)
        # what the saved file must hold, taken from the old file and the request before the write, so that it cannot shape it
        ops = {o["at"]: o["path"] for o in one["ops"]}
        want = [(ops.get(i, path), bare) for i, (path, bare) in enumerate(models) if i not in ops or ops[i] is not None]
        added = [_entry(_new_model(ops[None]))] if None in ops else []
        done.append({"file": file, "rest": rest, "want": want, "added": added, "new_paths": [p for p in ops.values() if p is not None]})
        write_layer.save(one["new"], file)
    return {"done": done, "pcb": pcb}


def _verify(_tmp: Path, state: dict) -> dict:
    bad: list[dict] = []
    resolver = None
    for d in state["done"]:
        file = d["file"]
        try:
            fresh = write_layer.load(file)
            rest, models = _split(fresh)
            if rest != d["rest"]:
                bad.append(checkpoint.mismatch(file.name, "other nodes", "unchanged", "changed"))
            kept = len(d["want"])
            if models[:kept] != d["want"] or [_entry(m) for m in _models(fresh)[kept:]] != d["added"]:
                bad.append(checkpoint.mismatch(file.name, "models", "only the planned paths changed", "a difference"))
            if _entries(_library_as_kicad_reads(file)) != _entries(fresh):
                bad.append(checkpoint.mismatch(file.name, "models", "KiCad reads them as planned", "a difference"))
            resolver = resolver or _resolver(state["pcb"].parent, state["pcb"])
            for path in d["new_paths"]:
                if (got := _state(resolver, path, str(file.parent), model_paths._embedded(fresh)))["resolves"] is not True:
                    bad.append(checkpoint.mismatch(file.name, path, "resolves in the revision", got["reason"]))
        except Exception as exc:  # noqa: BLE001
            bad.append(checkpoint.mismatch(file.name, "footprint", "a footprint that parses and reads", str(exc)))
    if bad:
        raise checkpoint.NotVerified(f"{len(bad)} difference(s) between the plan and the saved footprints (first: {bad[0]['item']}); nothing is written", bad)
    return {}


def confirm_library_model_paths(pcb_path: str | Path, revision_token: str) -> dict:
    """Apply a proposal onto a new project revision; verified before it is moved into place."""
    src = Path(pcb_path).absolute()
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    out_dir = Path(entry["out_dir"])
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the model path change"):
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(
        out_dir, source_pcb=src, write=lambda tmp: _write(src, entry, tmp), verify=_verify, success="written",
        before_verified="the model path change failed before a revision was verified", note=_KEPT,
    )  # fmt: skip
    if built.get("stale") or built["status"] == "written":
        _PENDING.spend(revision_token)
    if built["status"] == "written":
        report = entry["report"]
        built.update(output_pcb=str(out_dir / src.name), **{k: report[k] for k in ("models", "refused", "placed_copies", "boards_not_read")})
        built["note"] = "Only the model entries of the library footprints changed; no board was changed. This is not a routing or done claim."
        if left := library_pad_sizes.left_out_boards(src):
            built["boards_not_in_the_revision"] = left
    return built
