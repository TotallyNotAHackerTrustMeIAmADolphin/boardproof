"""Rewrite the courtyard of already adopted footprints, in the library and on the board (propose/confirm; issue 250).

Adoption never overwrites and ``list_adopted_courtyard_errors`` only reports (issue 228). This pair takes a
list of adopted footprint names, sets each library footprint's courtyard to the hull of its pads plus the margin
(``footprint_courtyard.fix``: the measurement, the box and the write all reuse that module) and puts the same
rectangle into every placed copy on the board (``footprint_courtyard.apply_box``), hulled with that copy's own
old courtyard. The copy's ``(at)``, pads and every other node are not touched: a pad angle in a board footprint is
board-absolute, so a copy's box comes from the library footprint, never from the copy's own pads.

A footprint is refused (listed, nothing written for it) when it is not in the library, its courtyard already
encloses every pad, it cannot be measured, or a placed copy sits on the back side (a flipped copy stores mirrored
graphics; that case is not proven, so it is refused whole), or a library pad has a form the measurement is not
proven to read (``footprint_courtyard.UnmeasuredPads``: that module holds the list of the accepted forms), or the pad box, courtyard box or uncovered
pads differ between the library file's text and KiCad's re-save of it (a repeated token elsewhere that changes none of
these is not refused; a repeated size, drill or other shape token of a pad is an unproven form). The new revision is built through
``checkpoint.build_revision``; the self-check reloads the saved files and demands that the library footprints and
the copies changed only in their courtyard items, that every other node and file is unchanged, and that each
rewritten footprint now encloses its pads (``list_adopted``'s own check) and each copy's courtyard encloses the
library box. A mismatch is ``write_not_verified`` and the source project is untouched.

A copy can be out of date with its library file, so the library box need not enclose the copy's own pads
(issue 533). After the write every copy is measured against its own pads, on KiCad's own re-save of a scratch
copy of the board (never on the file's text: KiCad takes the last of a repeated token and reads alias forms); if one is still short, or cannot be
measured, the revision is kept (only courtyards changed, verified) but the result is
``rewritten_copies_still_short`` with ``ok: false``, never ``rewritten``.

Test seam ``_clock`` only; the tool layer exposes no seam.
"""

from __future__ import annotations

import hashlib
import secrets
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from boardproof import checkpoint, drc_compare, footprint_courtyard, kicad_cli, placement_anchor, raw_geometry, sheet_tree, write_layer
from boardproof.raw_geometry import RawGeometryError

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the project changed since the proposal was made: re-run propose_courtyard_rewrite"
_KEPT = "nothing was written and the revision_token is still valid"
_MAX_COPY_BYTES = 512 * 1024 * 1024
_BOARD_FP = ("footprint", "module")

REWRITE_SENTENCE = (
    "Only the courtyard rectangle changes: the library footprint's courtyard becomes the box of its pads plus 0.25 mm "
    "(never smaller than the old one) and every placed copy on the board gets the same box in its own courtyard, "
    "without moving: position, rotation, pads and every other node stay as they are. Only copies linked as "
    "project_parts:<name> are rewritten. A footprint that is not in the library, already encloses its pads, cannot be measured, "
    "has a copy on the back side, in a group or with a courtyard that cannot be measured, or has a copy under another library prefix is refused and listed "
    "with the reason, as is one with a pad form the measurement does not prove (a padstack, an unknown or repeated token, an arc KiCad draws otherwise than written), "
    "and one whose pad box, courtyard "
    "box or uncovered pads differ between the file text and KiCad's re-save of it. "
    "The confirm reloads the written files, checks that nothing but the courtyards changed and that every rewritten "
    "library footprint now encloses its pads. It then measures each placed copy against that copy's own pads, as KiCad "
    "reads them (its re-save of a scratch copy of the board): a copy that is out of date with the library can still be "
    "short."
)


def _fp_name(node: Any) -> str:
    return str(node.get_string(0) or "")


def _reference(node: Any) -> str:
    for prop in node.find_all("property"):
        name, value, _private = sheet_tree.property_parts(prop)
        if name == "Reference":
            return value
    for text in node.find_all("fp_text"):  # the older board format
        if text.get_string(0) == "reference":
            return str(text.get_string(1) or "")
    return ""


def _uuid(node: Any) -> str | None:
    """The footprint's own ``(uuid ...)``, ``(tstamp ...)`` in the older format; never one of a pad inside it."""
    for child in node.children:
        if not child.is_atom and child.name in ("uuid", "tstamp") and child.values:
            return str(child.values[0])
    return None


def _stripped(node: Any) -> str:
    """Compact text of a footprint node without its courtyard items."""
    drop = {id(n) for n in footprint_courtyard._crtyd_items(node)}
    copy = write_layer.SExp.list(node.name, *[c for c in node.children if id(c) not in drop])
    return write_layer.serialise(copy, compact=True)


def _library_as_kicad_reads(file: Path) -> Any:
    """The footprint as KiCad re-saves it, from a scratch copy (not ``write_layer``'s parse check, which skips a
    file it has already seen and then rewrites nothing). KiCad takes the last of a repeated token and
    reads alias forms (``stroke`` for ``width``), so only its own output says what it reads."""
    with tempfile.TemporaryDirectory(prefix="boardproof_courtyard_") as tmp:
        scratch = Path(tmp) / "read.pretty"
        scratch.mkdir()
        shutil.copyfile(file, scratch / file.name)
        kicad_cli.upgrade_footprint_library(scratch)
        return write_layer.load(scratch / file.name)


def _board_as_kicad_reads(board: Any, indexes: list[int]) -> dict[int, Any]:
    """``{index in board.children: that footprint as KiCad re-saves it}``, from a scratch copy of ``board`` (which
    this call tags in memory: KiCad reorders footprints and may renumber uuids). A lost tag is simply absent."""
    tag = f"boardproof_tag_{secrets.token_hex(4)}"
    for index in indexes:
        board.children[index].append(write_layer.SExp.list(
            "property", write_layer.string(tag), write_layer.string(str(index)),
            write_layer.SExp.list("at", write_layer.number(0), write_layer.number(0), write_layer.number(0)),
            write_layer.SExp.list("layer", write_layer.string("F.Fab")), write_layer.SExp.list("hide", write_layer.symbol("yes")),
        ))  # fmt: skip
    with tempfile.TemporaryDirectory(prefix="boardproof_courtyard_") as tmp:
        scratch = Path(tmp) / "read.kicad_pcb"
        write_layer.save(board, scratch)
        kicad_cli.upgrade_board(scratch)
        out: dict[int, Any] = {}
        for node in write_layer.load(scratch).children:
            if not node.is_atom and node.name in _BOARD_FP:
                for prop in node.find_all("property"):
                    if prop.get_string(0) == tag:
                        out[int(prop.get_string(1))] = node
        return out


def _read_the_same(a: dict, b: dict) -> bool:
    """Two ``footprint_courtyard.check`` results with the same boxes and uncovered pads (KiCad rounds to 1 nm)."""
    def same(x: Any, y: Any) -> bool:
        return (x is None) == (y is None) and (x is None or all(abs(i - j) < 1e-5 for i, j in zip(x, y, strict=True)))

    return a["uncovered_pads"] == b["uncovered_pads"] and all(same(a[k], b[k]) for k in ("courtyard_box", "pads_box"))


def _names_problem(names: Any) -> str | None:
    if not isinstance(names, list) or not names or not all(isinstance(n, str) and n for n in names):
        return "footprints must be a non-empty list of footprint names"
    for n in names:
        if n in (".", "..") or any(c in n for c in "/\\:") or n != n.strip():
            return f"footprint name {n!r} must be a plain name without a path or a library prefix"
    return None


def _board_copies(board: Any, library_name: str, name: str) -> list[Any]:
    wanted = f"{library_name}:{name}"
    return [n for n in board.children if not n.is_atom and n.name in _BOARD_FP and _fp_name(n) == wanted]


def _other_prefix(board: Any, library_name: str, name: str) -> list[Any]:
    """Board footprints with this bare name under another library prefix (or none): not matched, so never silently skipped."""
    own = f"{library_name}:{name}"
    return [n for n in board.children if not n.is_atom and n.name in _BOARD_FP and _fp_name(n) != own and _fp_name(n).rsplit(":", 1)[-1] == name]


def _plan(pcb: Path, names: list[str], library_name: str, library_dir: str, margin: float = footprint_courtyard.MARGIN_MM) -> dict:
    """Read-only: per requested name either a rewrite entry or a refusal."""
    base = pcb.parent / Path(*library_dir.replace("\\", "/").split("/")) / f"{library_name}.pretty"
    board = write_layer.load(pcb)
    raw_geometry.board_copper_layers(board)  # raises where a copper layer cannot be told by its name
    rewrite: list[dict] = []
    refused: list[dict] = []
    grouped: set[str] = set()  # a group names its members by uuid
    for group in board.children:
        if not group.is_atom and group.name == "group" and group.find("members") is not None:
            grouped.update(str(v) for v in group.find("members").values)
    for name in dict.fromkeys(names):
        file = base / f"{name}.kicad_mod"
        if not file.is_file():
            refused.append({"footprint": name, "reason": f"{file.name} is not in {base.name}"})
            continue
        try:
            text_fit = footprint_courtyard.check(write_layer.load(file), margin)
            read = _library_as_kicad_reads(file)
            fit = footprint_courtyard.check(read, margin)
        except footprint_courtyard.UnmeasuredPads as exc:  # the footprint's own form, not a failed tool: no measurement_failed
            refused.append({"footprint": name, "reason": f"the footprint cannot be measured: {exc}"})
            continue
        except Exception as exc:  # noqa: BLE001 - unmeasurable is refused, never counted clean
            refused.append({"footprint": name, "reason": f"the footprint cannot be measured: {exc}", "measurement_failed": True})
            continue
        if not _read_the_same(text_fit, fit):
            refused.append({"footprint": name, "reason": "the footprint cannot be measured: KiCad reads it differently from its text: "
                                                         "the pad box, courtyard box or uncovered pads of the two differ"})
            continue
        if fit["encloses"]:
            refused.append({"footprint": name, "reason": "its courtyard already encloses every pad: nothing to rewrite"})
            continue
        strays = _other_prefix(board, library_name, name)
        if strays:
            refs = ", ".join(_reference(c) or "(no reference)" for c in strays)
            refused.append({"footprint": name, "reason": f"a placed copy {refs} has another library prefix: it is not rewritten"})
            continue
        copies = _board_copies(board, library_name, name)
        flipped = [_reference(c) or "(no reference)" for c in copies if (c.find("layer").get_string(0) if c.find("layer") else None) != "F.Cu"]
        if flipped:
            refused.append({"footprint": name, "reason": f"placed copy {', '.join(flipped)} is not on the front side (F.Cu): a flipped copy is not rewritten"})
            continue
        unread = []
        for c in copies:  # the rewrite joins the new box with each copy's own courtyard
            try:
                footprint_courtyard._courtyard(c)
            except Exception as exc:  # noqa: BLE001 - unmeasurable is refused
                unread.append(f"{_reference(c) or '(no reference)'} ({exc})")
        if unread:
            refused.append({"footprint": name, "reason": f"the courtyard of placed copy {', '.join(unread)} cannot be measured: it is not rewritten"})
            continue
        in_group = [_reference(c) or "(no reference)" for c in copies if _uuid(c) in grouped or (c.find("uuid") is not None and str(c.find("uuid").values[0]) in grouped)]
        if in_group:
            refused.append({"footprint": name, "reason": f"placed copy {', '.join(in_group)} is a member of a group: it is not rewritten"})
            continue
        rewrite.append({
            "footprint": name,
            "uncovered_pads": fit["uncovered_pads"],
            "courtyard_before": fit["courtyard_box"],
            "courtyard_after": fit["will_be_set_to"],
            "placed_copies": sorted(_reference(c) for c in copies),
        })  # fmt: skip
    return {"rewrite": rewrite, "refused": refused}


def _digest(plan: dict) -> str:
    return hashlib.sha256(repr([(e["footprint"], e["courtyard_after"], e["placed_copies"]) for e in plan["rewrite"]]).encode()).hexdigest()


def _problem(library_name: str, library_dir: str, names: Any) -> str | None:
    return footprint_courtyard._library_problem(library_name, library_dir) or _names_problem(names)


@drc_compare.names_checks_off()
@checkpoint.reads_before_issue
def propose_courtyard_rewrite(
    pcb_path: str | Path,
    footprints: list[str],
    library_name: str = "project_parts",
    library_dir: str = "lib",
    output_dir: str | Path | None = None,
) -> dict:
    """Dry run: per footprint the courtyard before and after and the placed copies that follow. Writes nothing."""
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    if (problem := _problem(library_name, library_dir, footprints)) is not None:
        return {"status": "error", "reason": problem}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, "_courtyards_rewritten")
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the courtyard rewrite"):
        return {"status": "error", "reason": problem}
    try:
        plan = _plan(src, footprints, library_name, library_dir)
    except (RawGeometryError, Exception) as exc:  # noqa: BLE001
        return {"status": "incomplete", "reason": f"could not plan the rewrite: {exc}"}
    if not plan["rewrite"]:
        return {"status": "nothing_to_do", "revision_token": None, "reason": "no listed footprint can be rewritten", **plan}
    try:
        token = _PENDING.issue(src, {"out_dir": str(out_dir), "lib": library_name, "dir": library_dir, "digest": _digest(plan), "planned": [e["footprint"] for e in plan["rewrite"]]})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    return {
        "status": "proposed",
        "revision_token": token,
        "output_pcb": str(out_dir / src.name),
        "note": "creates a new project revision; the original is untouched. Call confirm_courtyard_rewrite to apply.",
        **plan,
    }


def _write(src: Path, entry: dict, tmp: Path) -> dict:
    pcb = checkpoint.copy_project(src, tmp, outputs=(Path(entry["out_dir"]).name,), skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES)
    # Only the footprints the proposal planned (one refused then, for any reason, stays out), against the copy.
    plan = _plan(pcb, entry["planned"], entry["lib"], entry["dir"])
    # The project is the one proposed on (claim compared its hash), so a measurement that fails now is the tool's failure.
    failed = [r for r in plan["refused"] if r.get("measurement_failed")]
    if failed:
        raise checkpoint.Failed("incomplete", f"{failed[0]['footprint']}: {failed[0]['reason']} (nothing was changed; try again)")
    if _digest(plan) != entry["digest"]:
        raise checkpoint.Failed(
            "error", _DRIFT, note="nothing was written; the proposal is stale and its revision_token is spent", stale=True
        )
    base = pcb.parent / Path(*entry["dir"].replace("\\", "/").split("/")) / f"{entry['lib']}.pretty"
    board = write_layer.load(pcb)
    before_board = [write_layer.serialise(n, compact=True) for n in board.children]
    names = {f"{entry['lib']}:{i['footprint']}" for i in plan["rewrite"]}
    before_stripped = {
        i: _stripped(n) for i, n in enumerate(board.children) if not n.is_atom and n.name in _BOARD_FP and _fp_name(n) in names
    }
    done: list[dict] = []
    for item in plan["rewrite"]:
        name = item["footprint"]
        lib_root = write_layer.load(base / f"{name}.kicad_mod")
        lib_before = _stripped(lib_root)
        box = footprint_courtyard.fix(lib_root)
        if box is None:
            raise checkpoint.Failed("error", f"{name}: the courtyard changed under the plan: nothing was written")
        write_layer.save(lib_root, base / f"{name}.kicad_mod")
        for copy in _board_copies(board, entry["lib"], name):
            old = footprint_courtyard._courtyard(copy)
            footprint_courtyard.apply_box(copy, footprint_courtyard._round(footprint_courtyard._hull([tuple(box)] + ([old] if old else []))))
        done.append({"footprint": name, "box": box, "lib_before": lib_before})
    write_layer.save(board, pcb)
    return {"pcb": pcb, "base": base, "done": done, "before_board": before_board, "before_stripped": before_stripped, "library": entry["lib"]}


def _measure_copy(node: Any, read: Any, why_unread: str, short: list[dict], unmeasured: list[dict]) -> None:
    """Does this written copy's courtyard enclose its own pads, as KiCad reads it (``read``, its re-save)? Lists
    it when not, or when that cannot be told. ``node`` is the written copy, for its name and uuid."""
    row = {"reference": _reference(node), "uuid": _uuid(node), "footprint": _fp_name(node)}
    try:
        if read is None:
            reason, fit = why_unread, None
        else:
            reason, fit = None, footprint_courtyard.check(read, placed=True)
    except Exception as exc:  # noqa: BLE001 - unmeasurable is listed, never counted enclosed
        reason, fit = str(exc), None
    if fit is None:
        unmeasured.append({**row, "reason": reason})
    elif not fit["encloses"]:
        short.append({**row, **{k: fit[k] for k in ("uncovered_pads", "courtyard_box", "pads_box")}})


def _verify(tmp: Path, state: dict) -> dict:
    pcb: Path = state["pcb"]
    try:
        fresh = write_layer.load(pcb)
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(
            f"CRITICAL: file failed to re-parse: {exc}", [checkpoint.mismatch(pcb.name, "board", "a board that parses", str(exc))]
        ) from exc
    after_board = [write_layer.serialise(n, compact=True) for n in fresh.children]
    bad: list[dict] = []
    copies: list[int] = []
    if len(after_board) != len(state["before_board"]):
        bad.append(checkpoint.mismatch(pcb.name, "top-level nodes", len(state["before_board"]), len(after_board)))
    rewritten = {f"{state['library']}:{d['footprint']}": d["box"] for d in state["done"]}
    for index, (old, new) in enumerate(zip(state["before_board"], after_board, strict=False)):
        node = fresh.children[index]
        if not node.is_atom and node.name in _BOARD_FP and _fp_name(node) in rewritten:
            if state["before_stripped"].get(index) != _stripped(node):  # the same node but for its courtyard items
                bad.append(checkpoint.mismatch(pcb.name, f"{_fp_name(node)} {_reference(node)} outside its courtyard", "unchanged", "changed"))
            court = footprint_courtyard._courtyard(node)
            want = rewritten[_fp_name(node)]
            if court is None or any(a > b + 1e-6 for a, b in zip(court[:2], want[:2], strict=True)) or any(a < b - 1e-6 for a, b in zip(court[2:], want[2:], strict=True)):
                bad.append(checkpoint.mismatch(pcb.name, f"{_fp_name(node)} {_reference(node)} courtyard", f">= {want}", court))
            copies.append(index)
        elif old != new:
            bad.append(checkpoint.mismatch(pcb.name, f"top-level node {index}", "unchanged", "changed"))
    for d in state["done"]:
        file = state["base"] / f"{d['footprint']}.kicad_mod"
        try:
            lib = write_layer.load(file)
            fit = footprint_courtyard.check(lib)
        except Exception as exc:  # noqa: BLE001
            bad.append(checkpoint.mismatch(file.name, "footprint", "a footprint that parses and measures", str(exc)))
            continue
        if not fit["encloses"]:
            bad.append(checkpoint.mismatch(file.name, "courtyard", "encloses every pad", footprint_courtyard.describe(fit)))
        if _stripped(lib) != d["lib_before"]:
            bad.append(checkpoint.mismatch(file.name, "nodes outside the courtyard", "unchanged", "changed"))
    if bad:
        raise checkpoint.NotVerified(
            f"CRITICAL: {len(bad)} difference(s) between the intended rewrite and the saved files (first: {bad[0]['item']}); nothing is written", bad
        )
    short: list[dict] = []
    unmeasured: list[dict] = []
    reads, why = {}, "KiCad's re-save lost this footprint"
    if copies:
        try:
            reads = _board_as_kicad_reads(write_layer.load(pcb), copies)
        except Exception as exc:  # noqa: BLE001 - what KiCad reads is unknown: unmeasured, never enclosed
            why = f"KiCad could not re-save the board to measure it: {exc}"
    for index in copies:
        _measure_copy(fresh.children[index], reads.get(index), why, short, unmeasured)
    return {"footprints_rewritten": [d["footprint"] for d in state["done"]], "short_copies": short, "unmeasured_copies": unmeasured}


@drc_compare.names_checks_off()
def confirm_courtyard_rewrite(pcb_path: str | Path, revision_token: str) -> dict:
    """Apply a proposal onto a new project revision, reload it and verify before it is moved into place."""
    src = Path(pcb_path)
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    if "lib" not in entry:
        return {"status": "error", "reason": "this revision_token is from propose_board_courtyard_rewrite: confirm it with confirm_board_courtyard_rewrite"}
    out_dir = Path(entry["out_dir"])
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the courtyard rewrite"):
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(
        out_dir,
        source_pcb=src,
        write=lambda tmp: _write(src, entry, tmp),
        verify=_verify,
        success="rewritten",
        before_verified="courtyard rewrite failed before a revision was verified",
        note=_KEPT,
    )
    if built.get("stale") or built["status"] == "rewritten":
        _PENDING.spend(revision_token)
    if built["status"] == "rewritten":
        built["output_pcb"] = str(out_dir / src.name)
        built["verified"] = "reloaded from disk: only the courtyards changed and every rewritten library footprint and placed copy encloses its pads"
        built["note"] = "This is not a routing or done claim: only verify_board produces one."
        if built["short_copies"] or built["unmeasured_copies"]:
            built["status"], built["ok"] = "rewritten_copies_still_short", False
            short = bool(built["short_copies"])
            built["verified"] = "reloaded from disk: only the courtyards changed and every rewritten library footprint encloses its pads; " + (
                "the placed copies do not all" if short else "it is not proven that every placed copy does"
            )
            built["reason"] = (
                f"the revision in output_pcb was written, but not every placed copy is proven fixed: {len(built['short_copies'])} placed copies still have pads "
                f"outside their courtyard and {len(built['unmeasured_copies'])} could not be measured."
                + (" A short copy is out of date with its library footprint (compare_footprints_to_library shows how)." if short else "")
            )
    return built


# --- on the board only (issue 528) ------------------------------------------------------------

_BOARD_DRIFT = "the project changed since the proposal was made: re-run propose_board_courtyard_rewrite"
_SIDES = {"F.Cu": ("front", "F.CrtYd"), "B.Cu": ("back", "B.CrtYd")}
_COURTYARD_SHAPES = ("fp_line", "fp_rect", "fp_circle", "fp_arc", "fp_poly", "fp_curve")
_LIBRARY_SUFFIXES = (".kicad_mod", ".kicad_sym")

BOARD_REWRITE_SENTENCE = (
    "Only the courtyard of the named footprints on the board changes: it becomes one rectangle, the box of that copy's own "
    "pads plus 0.25 mm joined with the box of its old courtyard, on the courtyard layer of the copy's side. No library file is "
    "written, so the copy will differ from its library footprint and an update from the library replaces the courtyard again. "
    "Copies of any library, back-side copies, rotated copies, locked copies and group members are taken. Refused and listed "
    "with the reason: a reference no footprint or several footprints carry, a footprint on neither F.Cu nor B.Cu, a courtyard "
    "whose bounding box already encloses every pad (the outline itself is not checked), "
    "courtyard items on the other side's layer, a courtyard item that is not a shape or that a group lists, a pad or "
    "courtyard that cannot be measured, and a footprint that KiCad reads differently from the file text."
)


class _Refuse(Exception):
    pass


def _layer_of(node: Any) -> str:
    layer = raw_geometry.child(node, "layer")
    return str(layer.get_string(0) or "") if layer is not None else ""


def _listed_members(board: Any) -> set[str]:
    """The uuids any group of the board lists, the groups inside footprints included."""
    out: set[str] = set()
    for holder in [board, *(n for n in board.children if not n.is_atom and n.name in _BOARD_FP)]:
        for group in holder.children:
            if not group.is_atom and group.name == "group" and (members := raw_geometry.child(group, "members")) is not None:
                out.update(drc_compare._as_one(str(v)) for v in members.values)
    return out


def _board_entry(node: Any, listed: set[str], margin: float) -> dict:
    """What would be written for this placed footprint; raises ``_Refuse`` with the reason."""
    if (side := _SIDES.get(_layer_of(node))) is None:
        raise _Refuse(f"the footprint is on neither F.Cu nor B.Cu ({_layer_of(node) or 'no layer'})")
    name, layer = side
    for item in footprint_courtyard._crtyd_items(node):
        if (on := _layer_of(item)) != layer:
            raise _Refuse(f"it has a courtyard item on {on} although it is on the {name} side: not corrected")
        if item.name not in _COURTYARD_SHAPES:
            raise _Refuse(f"it has a {item.name} on {layer}, which a correction would remove: not corrected")
        if (uid := _uuid(item)) is not None and drc_compare._as_one(uid) in listed:
            raise _Refuse("a group lists one of its courtyard items, which a correction would remove: not corrected")
    try:
        fit = footprint_courtyard.check(node, margin, placed=True)
    except Exception as exc:  # noqa: BLE001 - unmeasurable is refused, never counted clean
        raise _Refuse(f"the footprint cannot be measured: {exc}") from exc
    if fit["encloses"]:
        raise _Refuse("the box round its courtyard already encloses every pad: nothing to correct (the outline itself is not checked)")
    return {
        "reference": _reference(node), "footprint": _fp_name(node), "side": name, "courtyard_layer": layer,
        "uncovered_pads": fit["uncovered_pads"], "courtyard_before": fit["courtyard_box"],
        "courtyard_after": fit["will_be_set_to"], "fit": fit,
    }  # fmt: skip


def _board_plan(pcb: Path, references: list[str], margin: float = footprint_courtyard.MARGIN_MM) -> dict:
    """Read-only: per named reference either a correction (with its ``index`` in the board) or a refusal."""
    board = write_layer.load(pcb)
    raw_geometry.board_copper_layers(board)  # the side of a footprint is read by name
    by_ref: dict[str, list[tuple[int, Any]]] = {}
    for index, node in enumerate(board.children):
        if not node.is_atom and node.name in _BOARD_FP:
            by_ref.setdefault(_reference(node), []).append((index, node))
    listed = _listed_members(board)
    found_entries: list[dict] = []
    refused: list[dict] = []
    for ref in dict.fromkeys(references):
        found = by_ref.get(ref, [])
        if not found:
            refused.append({"reference": ref, "reason": "no footprint on the board has this reference"})
        elif len(found) > 1:
            known = placement_anchor.identities(board)
            refused.append({
                "reference": ref, "code": "ambiguous_reference", "reason": f"{len(found)} footprints carry this reference",
                "which": [known[id(n)] for _i, n in found],
            })  # fmt: skip
        else:
            try:
                found_entries.append({**_board_entry(found[0][1], listed, margin), "index": found[0][0]})
            except _Refuse as exc:
                refused.append({"reference": ref, "reason": str(exc)})
    reads: dict[int, Any] = {}
    failed = "KiCad's re-save of the board lost this footprint"
    if found_entries:
        try:
            reads = _board_as_kicad_reads(write_layer.load(pcb), [e["index"] for e in found_entries])
        except Exception as exc:  # noqa: BLE001 - what KiCad reads is unknown: refused
            failed = f"KiCad could not re-save the board to measure it: {exc}"
    rewrite: list[dict] = []
    for entry in found_entries:
        fit = entry.pop("fit")
        try:
            if (read := reads.get(entry["index"])) is None:
                raise RuntimeError(failed)
            same = _read_the_same(fit, footprint_courtyard.check(read, margin, placed=True))
        except Exception as exc:  # noqa: BLE001
            refused.append({"reference": entry["reference"], "reason": f"the footprint cannot be measured: {exc}", "measurement_failed": True})
            continue
        if not same:
            refused.append({"reference": entry["reference"], "reason": "the footprint cannot be measured: KiCad reads it differently from its text"})
            continue
        rewrite.append(entry)
    return {"rewrite": rewrite, "refused": refused}


def _board_digest(plan: dict) -> str:
    return hashlib.sha256(repr([(e["index"], e["courtyard_layer"], e["courtyard_after"]) for e in plan["rewrite"]]).encode()).hexdigest()


@drc_compare.names_checks_off()
@checkpoint.reads_before_issue
def propose_board_courtyard_rewrite(pcb_path: str | Path, references: list[str], output_dir: str | Path | None = None) -> dict:
    """Dry run: per named footprint the courtyard before and after. Writes nothing."""
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    if not isinstance(references, list) or not references or not all(isinstance(r, str) and r for r in references):
        return {"status": "error", "reason": "references must be a non-empty list of reference designators"}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, "_board_courtyards")
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the courtyard correction"):
        return {"status": "error", "reason": problem}
    try:
        plan = _board_plan(src, references)
    except (RawGeometryError, Exception) as exc:  # noqa: BLE001
        return {"status": "incomplete", "reason": f"could not plan the correction: {exc}"}
    if not plan["rewrite"]:
        return {"status": "nothing_to_do", "revision_token": None, "reason": "no named footprint can be corrected", **plan}
    try:
        token = _PENDING.issue(src, {"out_dir": str(out_dir), "digest": _board_digest(plan), "planned": [e["reference"] for e in plan["rewrite"]]})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    return {
        "status": "proposed",
        "revision_token": token,
        "output_pcb": str(out_dir / src.name),
        "note": (
            "creates a new project revision; the original is untouched and no library file is written, so each corrected copy "
            "will differ from its library footprint. A larger courtyard can give new courtyard overlaps in DRC; confirm names them. "
            "Call confirm_board_courtyard_rewrite to apply."
        ),
        **plan,
    }


def _errors_of(pcb: Path, root: Any) -> dict:
    return drc_compare.judged_run(kicad_cli.run_drc(pcb), pcb, root, by_uuid=True)


def _board_write(src: Path, entry: dict, tmp: Path) -> dict:
    pcb = checkpoint.copy_project(src, tmp, outputs=(Path(entry["out_dir"]).name,), skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES)
    plan = _board_plan(pcb, entry["planned"])
    if failed := [r for r in plan["refused"] if r.get("measurement_failed")]:
        raise checkpoint.Failed("incomplete", f"{failed[0]['reference']}: {failed[0]['reason']} (nothing was changed; try again)")
    if _board_digest(plan) != entry["digest"]:
        raise checkpoint.Failed("error", _BOARD_DRIFT, note="nothing was written; the proposal is stale and its revision_token is spent", stale=True)
    before_drc = _errors_of(pcb, write_layer.load(pcb))
    board = write_layer.load(pcb)
    before_board = [write_layer.serialise(n, compact=True) for n in board.children]
    libraries = _library_files(tmp)
    before_stripped = {}
    for item in plan["rewrite"]:
        node = board.children[item["index"]]
        before_stripped[item["index"]] = _stripped(node)
        footprint_courtyard.apply_box(node, item["courtyard_after"], item["courtyard_layer"])
    write_layer.save(board, pcb)
    return {
        "pcb": pcb, "libraries": libraries, "items": plan["rewrite"], "before_board": before_board,
        "before_stripped": before_stripped, "before_drc": before_drc,
    }  # fmt: skip


def _library_files(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.suffix in _LIBRARY_SUFFIXES and p.is_file()}


def _courtyard_problem(node: Any, item: dict) -> tuple[str, Any, Any] | None:
    """(what, expected, found) when ``node``'s courtyard is not exactly the planned rectangle on the planned layer."""
    items = footprint_courtyard._crtyd_items(node)
    want = item["courtyard_after"]
    layers = sorted({_layer_of(i) for i in items})
    if layers != [item["courtyard_layer"]]:
        return "courtyard layer", [item["courtyard_layer"]], layers
    if sorted(i.name for i in items) != (["fp_line"] * 4 if node.name == "module" else ["fp_rect"]):
        return "courtyard shape", "one rectangle", sorted(i.name for i in items)
    box = footprint_courtyard._courtyard(node)
    if box is None or any(abs(a - b) > 1e-5 for a, b in zip(box, want, strict=True)):
        return "courtyard box", want, box
    return None


def _board_verify(tmp: Path, state: dict) -> dict:
    pcb: Path = state["pcb"]

    def bad_at(what: str, expected: Any, actual: Any) -> dict:
        return checkpoint.mismatch(pcb.name, what, expected, actual)

    def refuse(bad: list[dict]) -> None:
        if bad:
            raise checkpoint.NotVerified(f"CRITICAL: {len(bad)} difference(s) between the intended correction and the saved files (first: {bad[0]['item']}); nothing is written", bad)

    try:
        fresh = write_layer.load(pcb)
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(f"CRITICAL: file failed to re-parse: {exc}", [bad_at("board", "a board that parses", str(exc))]) from exc
    after = [write_layer.serialise(n, compact=True) for n in fresh.children]
    bad: list[dict] = []
    if len(after) != len(state["before_board"]):
        bad.append(bad_at("top-level nodes", len(state["before_board"]), len(after)))
    targets = {i["index"]: i for i in state["items"]}
    for index, (old, new) in enumerate(zip(state["before_board"], after, strict=False)):
        if (item := targets.get(index)) is None:
            if old != new:
                bad.append(bad_at(f"top-level node {index}", "unchanged", "changed"))
            continue
        node = fresh.children[index]
        if _stripped(node) != state["before_stripped"][index]:
            bad.append(bad_at(f"{item['reference']} outside its courtyard", "unchanged", "changed"))
        if problem := _courtyard_problem(node, item):
            bad.append(bad_at(f"{item['reference']} {problem[0]}", problem[1], problem[2]))
    now = _library_files(tmp)
    for name in sorted(state["libraries"].keys() | now.keys()):
        if state["libraries"].get(name) != now.get(name):
            bad.append(checkpoint.mismatch(name, "library file", "unchanged", "missing" if name not in now else "changed or new"))
    refuse(bad)
    try:  # what KiCad itself reads, not only the file text
        reads = _board_as_kicad_reads(write_layer.load(pcb), list(targets))
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(f"KiCad could not re-save the written board to measure it: {exc}", [bad_at("KiCad re-save", "a board", str(exc))]) from exc
    for index, item in targets.items():
        try:
            read = reads[index]
            fit = footprint_courtyard.check(read, placed=True)
            if problem := _courtyard_problem_as_read(read, item, fit):
                bad.append(bad_at(f"{item['reference']} as KiCad reads it: {problem[0]}", problem[1], problem[2]))
        except Exception as exc:  # noqa: BLE001 - unmeasured is never enclosed
            bad.append(bad_at(f"{item['reference']} as KiCad reads it", "a footprint that measures", str(exc)))
    refuse(bad)
    try:
        after_drc = _errors_of(pcb, fresh)
    except (checkpoint.NotVerified, checkpoint.Failed):
        raise
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(f"the DRC could not run on the written copy: {exc}", [bad_at("kicad-cli DRC", "a report", str(exc))]) from exc
    new = drc_compare.new_findings(state["before_drc"], after_drc, pcb.name)
    return {
        "footprints_rewritten": [i["reference"] for i in state["items"]],
        "new_drc_errors": [{k: v.get(k) for k in ("type", "severity", "description", "items")} for v in new],
    }


def _courtyard_problem_as_read(read: Any, item: dict, fit: dict) -> tuple[str, Any, Any] | None:
    """As ``_courtyard_problem``, on KiCad's re-save: the layer, the box and that no pad is left outside."""
    layers = sorted({_layer_of(i) for i in footprint_courtyard._crtyd_items(read)})
    if layers != [item["courtyard_layer"]]:
        return "courtyard layer", [item["courtyard_layer"]], layers
    want, box = item["courtyard_after"], fit["courtyard_box"]
    if box is None or any(abs(a - b) > 1e-5 for a, b in zip(box, want, strict=True)):
        return "courtyard box", want, box
    if not fit["encloses"]:
        return "pads outside the courtyard", [], fit["uncovered_pads"]
    return None


@drc_compare.names_checks_off()
def confirm_board_courtyard_rewrite(pcb_path: str | Path, revision_token: str) -> dict:
    """Apply a board-only proposal onto a new project revision, verify it and run DRC before it is moved into place."""
    src = Path(pcb_path)
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_BOARD_DRIFT)
    if refused:
        return refused
    if "planned" not in entry or "lib" in entry:
        return {"status": "error", "reason": "this revision_token is from propose_courtyard_rewrite: confirm it with confirm_courtyard_rewrite"}
    out_dir = Path(entry["out_dir"])
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the courtyard correction"):
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(
        out_dir,
        source_pcb=src,
        write=lambda tmp: _board_write(src, entry, tmp),
        verify=_board_verify,
        success="rewritten",
        before_verified="courtyard correction failed before a revision was verified",
        note=_KEPT,
    )
    if built.get("stale") or built["status"] == "rewritten":
        _PENDING.spend(revision_token)
    if built["status"] == "rewritten":
        built["output_pcb"] = str(out_dir / src.name)
        built["verified"] = (
            "reloaded from disk and re-read by KiCad: only the courtyards of the listed footprints changed, each encloses its pads, "
            "no library file changed"
        )
        new = len(built["new_drc_errors"])
        built["note"] = (
            (f"{new} error-level DRC finding(s) that the source does not have are listed in new_drc_errors. " if new else
             "No error-level DRC finding that the source does not have. ")
            + "The corrected copies differ from their library footprints. This is not a routing or done claim: only verify_board produces one."
        )
    return built
