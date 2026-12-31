"""The copilot/autopilot **mode adapter seam**.

docs/ARCHITECTURE.md, "Two operating modes": *"Both modes share the same tool
implementations wherever possible ... The IPC-vs-file distinction lives in
an adapter layer, not scattered through every tool."* This module is that
adapter layer, and it is the load-bearing piece of Phase 6 -- more so than
any individual tool.

The seam in one sentence: **a tool asks for a backend and reads normalized
state from it; it never asks which mode it is in.**

    backend = resolve_backend(mode="auto", pcb_path=...)   # returns a
    state = backend.board_state()                          # BackendChoice
    # -> {"status": "ok", "mode": "copilot", "source": "ipc", ...}
    # -> identical key shape whether it came from a live GUI or a file

Two backends implement one protocol:

* :class:`IpcBackend` -- reads the *running* KiCad GUI over the IPC API
  (``kipy``). This is copilot mode. There is deliberately **no file-drift
  detection** on this path: the human's own GUI edits simply *are* the
  current state, so there is nothing to diff against (docs/ARCHITECTURE.md's
  drift-hashing requirement applies to autopilot only).
* :class:`FileBackend` -- reads ``.kicad_pcb``/``.kicad_sch`` through
  ``kicad_tools``. This is autopilot mode, and it is exactly what the ten
  existing toolsets already do inline today.

Capabilities, not mode strings
------------------------------
Tools that need something mode-specific (the GUI selection, say) ask
``CAP_SELECTION in backend.capabilities`` rather than testing
``mode == "copilot"``. A backend that cannot do something returns an
honest ``{"status": "unsupported", "reason": ...}`` rather than raising or
pretending. This is what keeps ``if mode == ...`` out of tool bodies.

Fallback policy
---------------
``mode="auto"`` prefers the live instance and may fall back to the file
backend for **reads** when the transport is unreachable -- but it always
reports ``source`` and ``fell_back_reason``, so a caller can never mistake
a file read for a live one. ``for_mutation=True`` disables fallback
entirely: a write must be either provably live or explicitly file-based,
because silently editing a file behind a live GUI's back is the data-loss
scenario copilot mode exists to prevent (Konnect's ``attempt_ipc_write``
reaches the same conclusion; docs/ARCHITECTURE.md records it).
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol, Sequence, runtime_checkable

from boardproof import raw_geometry, write_layer
from boardproof.ipc import connection as ipc_connection
from boardproof.ipc.connection import IpcConnection, IpcUnavailableError

MODE_COPILOT = "copilot"
MODE_AUTOPILOT = "autopilot"
MODE_AUTO = "auto"

CAP_BOARD_READ = "board_read"
CAP_SCHEMATIC_READ = "schematic_read"
CAP_SELECTION = "selection"
CAP_LIVE_MUTATE = "live_mutate"

NM_PER_MM = 1_000_000.0

#: Guide-recommended output ceiling (docs/ARCHITECTURE.md, "Adopted from the
#: mcp-builder skill guide"). Lists are paginated before this bites, but it
#: remains the backstop for pathologically large boards.
CHARACTER_LIMIT = 25_000

DEFAULT_LIMIT = 200


# ---------------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------------


def _nm_to_mm(value: int | float | None) -> float | None:
    return None if value is None else round(value / NM_PER_MM, 6)


def _layer_name(layer_value: Any) -> str:
    """Turn a ``BoardLayer`` enum value into KiCad's own layer name."""
    try:
        from kipy.proto.board.board_types_pb2 import BoardLayer

        raw = BoardLayer.Name(layer_value)
    except Exception:  # noqa: BLE001 - naming is cosmetic, never fatal
        return str(layer_value)
    if raw.startswith("BL_"):
        raw = raw[3:]
    return raw.replace("_", ".", 1)


def _kiid(value: Any) -> str | None:
    if value is None:
        return None
    inner = getattr(value, "value", None)
    return str(inner) if inner else (str(value).strip() or None)


def _field_text(field: Any) -> str | None:
    text = getattr(field, "text", None)
    value = getattr(text, "value", None)
    if value is None:
        value = getattr(field, "value", None)
    return str(value) if value is not None else None


def paginate(items: Sequence[Any], limit: int | None, offset: int) -> dict:
    """House-convention pagination envelope.

    docs/ARCHITECTURE.md: list-returning tools return
    ``{total_count, count, items, has_more, next_offset}`` and never
    silently load everything.
    """
    total = len(items)
    offset = max(0, offset)
    effective = DEFAULT_LIMIT if limit is None else max(0, limit)
    window = list(items[offset : offset + effective])
    next_offset = offset + len(window)
    return {
        "total_count": total,
        "count": len(window),
        "items": window,
        "has_more": next_offset < total,
        "next_offset": next_offset if next_offset < total else None,
    }


def _unsupported(reason: str, *, remedy: str | None = None) -> dict:
    result = {"status": "unsupported", "reason": reason}
    if remedy:
        result["remedy"] = remedy
    return result


# ---------------------------------------------------------------------------
# The protocol every backend implements
# ---------------------------------------------------------------------------


@runtime_checkable
class DesignBackend(Protocol):
    """One uniform view of a KiCad design, live or on disk.

    Every method returns a JSON-shaped dict with a ``status`` key and never
    raises -- the evidence-gated-return contract this project applies to
    tools applies one layer down, here, so a tool can pass a backend result
    straight through without inventing error wording.
    """

    mode: str
    source: str
    capabilities: frozenset[str]

    def describe(self) -> dict: ...

    def board_state(
        self, *, include: Sequence[str] | None = ..., limit: int | None = ..., offset: int = ...
    ) -> dict: ...

    def schematic_state(
        self, *, include: Sequence[str] | None = ..., limit: int | None = ..., offset: int = ...
    ) -> dict: ...

    def selection(self, *, document: str = ...) -> dict: ...


# ---------------------------------------------------------------------------
# Copilot: live IPC backend
# ---------------------------------------------------------------------------


BOARD_SECTIONS = ("counts", "footprints", "nets", "stackup")
SCHEMATIC_SECTIONS = ("counts", "symbols", "labels", "sheets")



def _commit(target: Any, stage: Callable[[], Any], message: str) -> dict | None:
    """Run ``stage`` inside one commit; None when committed, else the error dict.

    "Rolled back" is claimed only when nothing was staged or KiCad answered the
    drop; a failed drop leaves the edit state unknown and reports incomplete.
    """
    try:
        commit = target.begin_commit()
    except Exception as exc:  # noqa: BLE001 - evidence-gated return
        return {"status": "error", "reason": f"KiCad refused to open a commit; nothing was sent: {exc}", "applied": False}
    try:
        stage()
        target.push_commit(commit, message)
    except Exception as exc:  # noqa: BLE001 - evidence-gated return
        try:
            target.drop_commit(commit)
        except Exception as drop_exc:  # noqa: BLE001 - reported, never swallowed
            return {
                "status": "incomplete",
                "reason": (
                    f"KiCad rejected the live edit ({exc}) and the rollback failed ({drop_exc}); "
                    "the staged changes may still be live in the editor with the commit open: check the editor"
                ),
                "applied": None,
            }
        return {"status": "error", "reason": f"KiCad rejected the live edit and it was rolled back: {exc}", "applied": False}
    return None

def _send_board_items(board: Any, create: bool, items: Sequence[Any]) -> None:
    """Send ``items`` as one CreateItems/UpdateItems and raise unless KiCad took every one.

    kicad-python 0.8.0's Board.create_items/update_items discard the request and
    item statuses, so a refused item would still be committed (issue 444).
    """
    from kipy.proto.common.commands import editor_commands_pb2 as ec
    from kipy.util import pack_any

    from boardproof.ipc.sch_wire import check_item_reply

    # shortcut: reads kicad-python's private board._doc and board._kicad (pinned 0.8.0); drop when kicad-python checks item statuses
    command = ec.CreateItems() if create else ec.UpdateItems()
    command.header.document.CopyFrom(board._doc)
    command.items.extend(pack_any(i.proto) for i in items)
    reply = board._kicad.send(command, ec.CreateItemsResponse if create else ec.UpdateItemsResponse)
    check_item_reply(reply, reply.created_items if create else reply.updated_items, len(items),
                     "create" if create else "update")


class IpcBackend:
    """Reads a **running** KiCad instance. Copilot mode."""

    mode = MODE_COPILOT
    source = "ipc"
    capabilities = frozenset({CAP_BOARD_READ, CAP_SCHEMATIC_READ, CAP_SELECTION, CAP_LIVE_MUTATE})

    def __init__(self, conn: IpcConnection) -> None:
        self._conn = conn

    # -- description ---------------------------------------------------

    def describe(self) -> dict:
        return {
            "status": "ok",
            "mode": self.mode,
            "source": self.source,
            "capabilities": sorted(self.capabilities),
            "drift_detection": "not applicable",
            "drift_detection_reason": (
                "state is read live from the running KiCad instance, so the human's own GUI "
                "edits are simply the current state -- there is no on-disk snapshot to diff "
                "against (docs/ARCHITECTURE.md: file-drift hashing is an autopilot-mode concern)"
            ),
            "connection": self._conn.status(),
        }

    # -- board ---------------------------------------------------------

    def board_state(
        self,
        *,
        include: Sequence[str] | None = None,
        limit: int | None = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> dict:
        sections = _normalize_sections(include, BOARD_SECTIONS, default=("counts", "footprints"))
        try:
            board = self._conn.board()
        except IpcUnavailableError as exc:
            return exc.to_dict()

        result: dict[str, Any] = {
            "status": "ok",
            "mode": self.mode,
            "source": self.source,
            "sections": sorted(sections),
            "board": {"name": getattr(board, "name", None), "path": None},
        }
        if "footprints" in sections:
            result.update(frame="page", origin_mm=None, origin_problem="the outline origin is not read from a live board")
        try:
            footprints = list(board.get_footprints())
            if "counts" in sections:
                result["counts"] = {
                    "footprints": len(footprints),
                    "tracks": len(list(board.get_tracks())),
                    "vias": len(list(board.get_vias())),
                    "zones": len(list(board.get_zones())),
                    "nets": len(list(board.get_nets())),
                }
            if "footprints" in sections:
                rows = [_ipc_footprint_row(fp) for fp in footprints]
                rows.sort(key=lambda r: (r.get("reference") or "~", r.get("uuid") or ""))
                result["footprints"] = paginate(rows, limit, offset)
            if "nets" in sections:
                nets = [
                    {"name": getattr(n, "name", None), "net_code": getattr(n, "code", None)}
                    for n in board.get_nets()
                ]
                nets.sort(key=lambda r: str(r.get("name") or ""))
                result["nets"] = paginate(nets, limit, offset)
            if "stackup" in sections:
                result["stackup"] = _ipc_stackup(board)
        except IpcUnavailableError as exc:
            return exc.to_dict()
        except Exception as exc:  # noqa: BLE001 - evidence-gated return
            return {
                "status": "partial",
                "mode": self.mode,
                "source": self.source,
                "reason": f"live board read failed part-way through: {exc}",
                "partial_result": result,
            }
        return result

    # -- schematic -----------------------------------------------------

    def schematic_state(
        self,
        *,
        include: Sequence[str] | None = None,
        limit: int | None = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> dict:
        sections = _normalize_sections(include, SCHEMATIC_SECTIONS, default=("counts", "symbols"))
        try:
            schematic = self._conn.schematic()
        except IpcUnavailableError as exc:
            return exc.to_dict()

        result: dict[str, Any] = {
            "status": "ok",
            "mode": self.mode,
            "source": self.source,
            "sections": sorted(sections),
            "schematic": {"name": getattr(schematic, "name", None), "path": None},
        }
        unsupported = set(getattr(schematic, "unsupported_sections", ()))
        refused = sorted(unsupported & set(sections))
        if refused:
            return {
                "status": "incomplete",
                "mode": self.mode,
                "source": self.source,
                "reason": (
                    f"the live reader cannot read {refused} yet: the installed kicad-python "
                    "cannot load its schematic module (boardproof.ipc.sch_wire)"
                ),
            }
        try:
            symbols = list(schematic.get_symbols())
            if unsupported:
                labels = sheets = None
                result["note"] = (
                    "labels and sheet_symbols counts are unknown (null), not zero: the live "
                    "reader decodes symbols only (boardproof.ipc.sch_wire)"
                )
            else:
                if getattr(schematic, "labels_scope", None):
                    result["labels_scope"] = schematic.labels_scope
                wanted = "counts" in sections
                labels = list(schematic.get_labels()) if wanted or "labels" in sections else []
                sheets = list(schematic.get_sheet_symbols()) if wanted or "sheets" in sections else []
            if "counts" in sections:
                result["counts"] = {
                    "symbols": len(symbols),
                    "labels": None if labels is None else len(labels),
                    "sheet_symbols": None if sheets is None else len(sheets),
                }
            if "symbols" in sections:
                rows = [_ipc_symbol_row(sym) for sym in symbols]
                rows.sort(key=lambda r: (r.get("reference") or "~", r.get("uuid") or ""))
                result["symbols"] = paginate(rows, limit, offset)
            if "labels" in sections:
                rows = [
                    {
                        "text": _field_text(lbl) or getattr(lbl, "text", None),
                        "uuid": _kiid(getattr(lbl, "id", None)),
                        **_ipc_position(getattr(lbl, "position", None)),
                    }
                    for lbl in labels
                ]
                result["labels"] = paginate(rows, limit, offset)
            if "sheets" in sections:
                rows = [
                    {
                        "uuid": _kiid(getattr(sheet, "id", None)),
                        "name": _field_text(getattr(sheet, "name_field", None)),
                        "filename": _field_text(getattr(sheet, "filename_field", None)),
                    }
                    for sheet in sheets
                ]
                result["sheets"] = paginate(rows, limit, offset)
        except IpcUnavailableError as exc:
            return exc.to_dict()
        except Exception as exc:  # noqa: BLE001 - evidence-gated return
            return {
                "status": "partial",
                "mode": self.mode,
                "source": self.source,
                "reason": f"live schematic read failed part-way through: {exc}",
                "partial_result": result,
            }
        return result

    # -- selection (the copilot-only signal) ---------------------------

    def selection(self, *, document: str = "both") -> dict:
        """What the human currently has selected in the GUI.

        This is the highest-value copilot signal there is: it is how the
        agent knows what "this component" means when the human says it.
        """
        wanted = ("pcb", "schematic") if document == "both" else (document,)
        result: dict[str, Any] = {
            "status": "ok",
            "mode": self.mode,
            "source": self.source,
            "documents": {},
        }
        any_ok = False
        for kind in wanted:
            try:
                doc = self._conn.board() if kind == "pcb" else self._conn.schematic()
                items = [_ipc_selected_item(i, kind) for i in doc.get_selection()]
                result["documents"][kind] = {"count": len(items), "items": items}
                any_ok = True
            except IpcUnavailableError as exc:
                result["documents"][kind] = {
                    "status": "unavailable",
                    "reason": exc.reason,
                    "reason_code": exc.reason_code,
                }
            except Exception as exc:  # noqa: BLE001 - evidence-gated return
                result["documents"][kind] = {"status": "unavailable", "reason": str(exc)}
        if not any_ok:
            result["status"] = "incomplete"
            result["reason"] = (
                "no open document could be queried for its selection; see per-document reasons"
            )
        else:
            total = sum(
                d.get("count", 0) for d in result["documents"].values() if isinstance(d, dict)
            )
            result["selected_item_count"] = total
            if total == 0:
                result["note"] = (
                    "nothing is selected in KiCad right now -- ask the human to select the "
                    "item(s) they mean, or address items by reference designator instead"
                )
        return result

    # -- mutation ------------------------------------------------------

    def apply_footprint_moves(self, moves: Sequence[dict], *, message: str) -> dict:
        """Apply a batch of absolute footprint placements as one undo step.

        Wrapped in a single KiCad commit so the human gets exactly one entry
        in their undo history for the whole batch -- important when someone
        is watching live and may want to take it straight back out.
        """
        if not moves:
            return {"status": "error", "reason": "empty batch: give at least one move"}
        try:
            board = self._conn.board()
        except IpcUnavailableError as exc:
            return exc.to_dict()

        from kipy.geometry import Angle, Vector2

        by_reference = {}
        footprints = list(board.get_footprints())
        for fp in footprints:
            ref = _field_text(getattr(fp, "reference_field", None))
            if ref:
                by_reference[ref] = fp

        missing = [m["reference"] for m in moves if m["reference"] not in by_reference]
        if missing:
            return {
                "status": "error",
                "reason": f"no footprint on the live board with reference(s): {sorted(missing)}",
                "known_references": sorted(by_reference),
            }
        if ambiguous := ambiguous_targets([m["reference"] for m in moves], [_ipc_footprint_row(fp) for fp in footprints]):
            return ambiguous

        def _stage() -> None:
            changed = []
            for move in moves:
                fp = by_reference[move["reference"]]
                if move.get("x_mm") is not None and move.get("y_mm") is not None:
                    fp.position = Vector2.from_xy_mm(float(move["x_mm"]), float(move["y_mm"]))
                if move.get("rotation_degrees") is not None:
                    fp.orientation = Angle.from_degrees(float(move["rotation_degrees"]))
                changed.append(fp)
            _send_board_items(board, False, changed)

        if (failed := _commit(board, _stage, message)) is not None:
            return failed
        return {
            "status": "applied",
            "mode": self.mode,
            "source": self.source,
            "applied_count": len(moves),
            "undo_step_message": message,
            "note": (
                "applied as a single KiCad commit -- the human can undo the whole batch with "
                "one Ctrl+Z. Changes are in KiCad's editor, not yet saved to disk; the human "
                "decides when to save."
            ),
        }

    def add_tracks(self, tracks: Sequence[dict], *, message: str) -> dict:
        """Add a batch of track segments to the live board as one undo step.

        Each track: ``start_mm`` and ``end_mm`` ([x, y]), ``width_mm``, ``layer``
        (KiCad's name, e.g. ``F.Cu``) and an optional ``net`` name. Every
        layer and net is checked before the commit opens, so a bad entry
        writes nothing.
        """
        try:
            board = self._conn.board()
        except IpcUnavailableError as exc:
            return exc.to_dict()

        from kipy.board_types import Track
        from kipy.geometry import Vector2
        from kipy.proto.board.board_types_pb2 import BoardLayer

        nets = {getattr(n, "name", None): n for n in board.get_nets()}
        built = []
        for spec in tracks:
            layer_key = "BL_" + str(spec.get("layer", "")).replace(".", "_")
            if layer_key not in BoardLayer.keys():
                return {"status": "error", "reason": f"unknown layer {spec.get('layer')!r}"}
            if not layer_key.endswith("_Cu"):  # F_Cu, B_Cu, In<n>_Cu are KiCad's only copper layers
                return {"status": "error", "reason": f"layer {spec.get('layer')!r} is not a copper layer"}
            net_name = spec.get("net")
            if net_name is not None and net_name not in nets:
                return {"status": "error", "reason": f"no net {net_name!r} on the live board"}
            def _num(v: Any) -> float:
                # float() would take True as 1 and "0.2" as 0.2: refuse both
                if isinstance(v, (bool, str, bytes)):
                    raise TypeError(f"{v!r} is not a number")
                return float(v)

            def _seq(v: Any) -> Any:
                if isinstance(v, (str, bytes)):
                    raise TypeError(f"{v!r} is not an [x, y] point")
                return v

            try:
                start, end = (
                    tuple(_num(v) for v in _seq(spec[k])) for k in ("start_mm", "end_mm")
                )
                width = _num(spec["width_mm"])
            except (KeyError, TypeError, ValueError) as exc:
                return {"status": "error", "reason": f"malformed track {spec!r}: {exc!r}"}
            numbers = (*start, *end, width)
            if len(start) != 2 or len(end) != 2 or not all(math.isfinite(v) for v in numbers) or width <= 0:
                return {
                    "status": "error",
                    "reason": f"track {spec!r} needs [x, y] points and a finite width above 0",
                }
            track = Track()
            track.start = Vector2.from_xy_mm(*start)
            track.end = Vector2.from_xy_mm(*end)
            track.width = round(width * NM_PER_MM)
            track.layer = BoardLayer.Value(layer_key)
            if net_name is not None:
                track.net = nets[net_name]
            built.append(track)

        if (failed := _commit(board, lambda: _send_board_items(board, True, built), message)) is not None:
            return failed
        return {
            "status": "applied",
            "mode": self.mode,
            "source": self.source,
            "applied_count": len(built),
            "undo_step_message": message,
            "note": (
                "applied as a single KiCad commit (one Ctrl+Z undoes the batch); in KiCad's "
                "editor only, not saved to disk. Adding tracks is not routing: only a "
                "verify_board PASS on the saved file says anything about the board."
            ),
        }

    def move_symbols(self, moves: Sequence[dict], *, message: str) -> dict:
        """Move a batch of schematic symbols in the running eeschema as one undo step.

        Each move: exactly one of ``reference`` or ``uuid`` (a unit's uuid for a
        multi-unit part), plus ``x_mm`` and ``y_mm``, and optionally the final
        ``rotation_deg`` (integer 0/90/180/270) and ``mirror`` ("none"/"x"/"y"); a
        missing one keeps the current value, and fields stay fixed relative to the
        body as in KiCad's own rotate (sch_wire.position_update). Only symbols of the sheet
        open in eeschema move: a reference is looked up as annotated on that
        sheet instance, and a reference several of its symbols share (units)
        needs the uuid. UpdateItems is sent with the same explicit sheet path
        the reads used. A symbol on another sheet, or of a sheet used more than
        once (one screen, so the move would land in every instance), refuses the
        batch. The symbols are read twice (whole hierarchy, then the open sheet)
        and a moved symbol whose bytes differ between the reads is refused, so a
        human edit made between them is never overwritten; an edit between the
        second read and UpdateItems is still overwritten (no compare-and-set in
        the API). Everything is checked before the commit opens; a bad entry
        writes nothing.
        Never falls back to the file.
        """
        from boardproof.ipc.sch_wire import RawSchematic, decode_symbol, orientation, position_update

        if not moves:
            return {"status": "error", "reason": "empty batch: give at least one move"}
        try:
            schematic = self._conn.schematic()
        except IpcUnavailableError as exc:
            return exc.to_dict()
        if not isinstance(schematic, RawSchematic):
            return _unsupported("live symbol moves are built on the raw schematic reader (boardproof.ipc.sch_wire) only")
        if not schematic.has_open_sheet:
            # without a sheet_path the "open sheet" read would cover the whole hierarchy
            return {"status": "error", "reason": "eeschema reports no open sheet (no sheet_path); open a sheet and retry"}
        try:
            raw_all = schematic.symbol_items()
            decoded = [decode_symbol(b) for b in raw_all]
            everywhere = [s.id.value for s in decoded]
            first_read = dict(zip(everywhere, raw_all, strict=True))
            all_refs = [s.reference_field.value for s in decoded]
            open_raw = schematic.symbol_items(root_only=True)
            open_decoded = [decode_symbol(b) for b in open_raw]
            on_sheet = {s.id.value: b for s, b in zip(open_decoded, open_raw, strict=True)}
            sheet = schematic.open_sheet
        except Exception as exc:  # noqa: BLE001 - a failed read writes nothing
            return {"status": "error", "reason": f"could not read the live schematic: {exc}"}

        def _num(v: Any) -> float:
            if isinstance(v, (bool, str, bytes)) or not isinstance(v, (int, float)):
                raise TypeError(f"{v!r} is not a number")
            if not math.isfinite(v) or abs(v) > 10_000:
                raise ValueError(f"{v!r} is not a finite coordinate within 10 m")
            return float(v)

        updates: dict[str, bytes] = {}
        for move in moves:
            if not isinstance(move, dict) or set(move) - {"reference", "uuid", "x_mm", "y_mm", "rotation_deg", "mirror"}:
                return {
                    "status": "error",
                    "reason": f"malformed move {move!r}: keys reference|uuid, x_mm, y_mm, optional rotation_deg, mirror",
                }
            rot, mirror = move.get("rotation_deg"), move.get("mirror")
            if "rotation_deg" in move and (type(rot) is not int or rot not in (0, 90, 180, 270)):
                return {"status": "error", "reason": f"move {move!r}: rotation_deg must be the integer 0, 90, 180 or 270"}
            if "mirror" in move and mirror not in ("none", "x", "y"):
                return {"status": "error", "reason": f"move {move!r}: mirror must be \"none\", \"x\" or \"y\""}
            keys = [k for k in ("reference", "uuid") if k in move]
            if len(keys) != 1 or not isinstance(move[keys[0]], str):
                return {"status": "error", "reason": f"move {move!r} needs exactly one text reference or uuid"}
            try:
                x, y = _num(move["x_mm"]), _num(move["y_mm"])
            except (KeyError, TypeError, ValueError) as exc:
                return {"status": "error", "reason": f"malformed move {move!r}: {exc!r}"}
            if keys == ["reference"]:
                matches = [s.id.value for s in open_decoded if s.reference_field.value == move["reference"]]
                if len(matches) != 1:
                    why = (
                        f"is shared by {len(matches)} symbols (units); give the uuid of one: {matches}" if matches
                        else f"is not on the open sheet {sheet!r}" if move["reference"] in all_refs
                        else "is not in the live schematic"
                    )
                    return {"status": "error", "reason": f"reference {move['reference']!r} {why}"}
                uuid = matches[0]
            else:
                uuid = move["uuid"]
                if uuid not in everywhere:
                    return {"status": "error", "reason": f"uuid {uuid!r} is not in the live schematic"}
            if uuid not in on_sheet:
                return {"status": "error", "reason": f"symbol {uuid!r} is not on the open sheet {sheet!r}; only its symbols move"}
            if everywhere.count(uuid) != 1:
                return {
                    "status": "error",
                    "reason": (
                        f"symbol {uuid!r} is listed for {everywhere.count(uuid)} sheet instances (a sheet used more "
                        "than once shares one screen, so a move would land in every instance); refused"
                    ),
                }
            if on_sheet[uuid] != first_read[uuid]:
                return {"status": "error", "reason": f"symbol {uuid!r} changed between two reads (a live edit?); retry"}
            if uuid in updates:
                return {"status": "error", "reason": f"symbol {uuid!r} is moved twice in one batch"}
            orient = None
            if "rotation_deg" in move or "mirror" in move:
                try:
                    angle, mx, my = orientation(on_sheet[uuid])
                except Exception as exc:  # noqa: BLE001 - an unreadable orientation writes nothing
                    return {"status": "error", "reason": f"symbol {uuid!r}: {exc}"}
                if mx and my and "mirror" not in move:
                    return {"status": "error", "reason": f"symbol {uuid!r} is mirrored on both axes; give mirror"}
                # a missing key keeps the current value
                orient = (rot if "rotation_deg" in move else angle, mirror if "mirror" in move else "x" if mx else "y" if my else "none")
            updates[uuid] = position_update(on_sheet[uuid], round(x * NM_PER_MM), round(y * NM_PER_MM), orient)

        if (failed := _commit(schematic, lambda: schematic.update_items(list(updates.values())), message)) is not None:
            return failed
        return {
            "status": "applied",
            "mode": self.mode,
            "source": self.source,
            "applied_count": len(updates),
            "undo_step_message": message,
            "note": "applied as a single KiCad commit (one Ctrl+Z undoes the batch); in eeschema only, not saved to disk.",
        }

    def set_selection(self, references: Iterable[str], *, document: str = "pcb") -> dict:
        """Point the human's eyes at specific components by selecting them."""
        refs = list(references)
        try:
            doc = self._conn.board() if document == "pcb" else self._conn.schematic()
        except IpcUnavailableError as exc:
            return exc.to_dict()
        try:
            items: dict[str | None, list[Any]] = {}
            if document == "pcb":
                for fp in doc.get_footprints():  # every one that carries the reference (issue 612)
                    items.setdefault(_field_text(getattr(fp, "reference_field", None)), []).append(fp)
            else:
                items = {
                    _field_text(getattr(sym, "reference_field", None)): [sym]
                    for sym in doc.get_symbols()
                }
            matched = [item for r in refs for item in items.get(r, [])]
            missing = [r for r in refs if r not in items]
            doc.clear_selection()
            if matched:
                doc.add_to_selection(matched)
        except Exception as exc:  # noqa: BLE001 - evidence-gated return
            return {"status": "error", "reason": f"could not change the GUI selection: {exc}"}
        return {
            "status": "ok",
            "document": document,
            "selected_count": len(matched),
            "selected": [r for r in refs if r not in missing],
            "not_found": missing,
        }


def _ipc_position(position: Any) -> dict:
    if position is None:
        return {"x_mm": None, "y_mm": None}
    return {
        "x_mm": _nm_to_mm(getattr(position, "x", None)),
        "y_mm": _nm_to_mm(getattr(position, "y", None)),
    }


def ambiguous_targets(references: Iterable[str], rows: Sequence[dict]) -> dict | None:
    """The refusal of a move when a reference in ``references`` does not name one footprint of the live board (``rows``:
    ``_ipc_footprint_row`` of each): several carry it, or another one has the uuid KiCad finds it by (issue 612). ``which``
    lists them; it has no ``copy``, because KiCad does not say that it lists its footprints in the order of the file."""
    wanted = set(references)
    refs = Counter(r["reference"] for r in rows)
    uuids = Counter(r["uuid"] for r in rows if r["uuid"])
    shared = {ref for ref in wanted if refs[ref] > 1}
    twice = {r["uuid"] for r in rows if r["reference"] in wanted and uuids[r["uuid"]] > 1}
    if not shared and not twice:
        return None
    why = [f"several footprints on the live board carry the reference(s) {sorted(shared)}"] if shared else []
    why += [f"several footprints on the live board have the uuid(s) {sorted(twice)}"] if twice else []
    return {
        "status": "error",
        "code": "ambiguous_reference",
        "reason": "; ".join(why) + ": nothing was moved",
        "which": [
            {"reference": r["reference"], "copies": refs[r["reference"]], "uuid": r["uuid"], "at_page_mm": r["at_page_mm"]}
            for r in rows if r["reference"] in shared or r["uuid"] in twice
        ],
    }


def _ipc_footprint_row(fp: Any) -> dict:
    definition = getattr(fp, "definition", None)
    fp_id = getattr(definition, "id", None)
    # LibraryIdentifier's own __str__ already renders "nickname:entry" (and
    # correctly handles a blank nickname for a board-embedded/orphaned
    # footprint, e.g. ":C_0402_1005Metric") -- confirmed against a real
    # live board rather than guessing at the wrapper's field names.
    return {
        "reference": _field_text(getattr(fp, "reference_field", None)),
        "value": _field_text(getattr(fp, "value_field", None)),
        **_row_positions(tuple(_ipc_position(getattr(fp, "position", None)).values()), None),
        "rotation_degrees": getattr(getattr(fp, "orientation", None), "degrees", None),
        "layer": _layer_name(getattr(fp, "layer", None)),
        "locked": getattr(fp, "locked", None),
        "uuid": _kiid(getattr(fp, "id", None)),
        "library_id": str(fp_id) if fp_id is not None else None,
    }


def _ipc_symbol_row(sym: Any) -> dict:
    return {
        "reference": _field_text(getattr(sym, "reference_field", None)),
        "value": _field_text(getattr(sym, "value_field", None)),
        "footprint": _field_text(getattr(sym, "footprint_field", None)),
        **_ipc_position(getattr(sym, "position", None)),
        "uuid": _kiid(getattr(sym, "id", None)),
    }


def _ipc_selected_item(item: Any, document: str) -> dict:
    row: dict[str, Any] = {
        "item_type": type(item).__name__,
        "document": document,
        "uuid": _kiid(getattr(item, "id", None)),
    }
    reference = _field_text(getattr(item, "reference_field", None))
    if reference:
        row["reference"] = reference
    value = _field_text(getattr(item, "value_field", None))
    if value:
        row["value"] = value
    position = getattr(item, "position", None)
    if position is not None:
        row.update(_ipc_position(position))
    layer = getattr(item, "layer", None)
    if layer is not None:
        row["layer"] = _layer_name(layer)
    net = getattr(item, "net", None)
    if net is not None:
        row["net"] = getattr(net, "name", None) or str(net)
    return row


def _ipc_stackup(board: Any) -> dict:
    try:
        return {
            "copper_layer_count": board.get_copper_layer_count(),
            "enabled_layers": [_layer_name(v) for v in board.get_enabled_layers()],
        }
    except Exception as exc:  # noqa: BLE001 - advisory section
        return {"status": "unavailable", "reason": str(exc)}


# ---------------------------------------------------------------------------
# Autopilot: file backend
# ---------------------------------------------------------------------------


class FileBackend:
    """Reads ``.kicad_pcb``/``.kicad_sch`` from disk via ``kicad_tools``.

    Deliberately thin: it exists so a tool written against the seam works
    unchanged in autopilot mode, and so the "same shape from both sides"
    claim is testable without a running KiCad. The existing ten toolsets
    still call ``kicad_tools`` directly -- see this module's docstring and
    the Phase 6 report for the (small, mechanical) retrofit that would
    route them through here.
    """

    mode = MODE_AUTOPILOT
    source = "file"
    capabilities = frozenset({CAP_BOARD_READ, CAP_SCHEMATIC_READ})

    def __init__(self, pcb_path: str | Path | None = None, sch_path: str | Path | None = None) -> None:
        self.pcb_path = Path(pcb_path) if pcb_path else None
        self.sch_path = Path(sch_path) if sch_path else None

    def describe(self) -> dict:
        return {
            "status": "ok",
            "mode": self.mode,
            "source": self.source,
            "capabilities": sorted(self.capabilities),
            "pcb_path": str(self.pcb_path) if self.pcb_path else None,
            "sch_path": str(self.sch_path) if self.sch_path else None,
            "drift_detection": "required (not yet implemented)",
            "drift_detection_reason": (
                "on-disk files can change underneath us between calls -- docs/ARCHITECTURE.md's "
                "hash/diff-before-mutate requirement applies to this backend only "
                "(archived backlog P1-19)"
            ),
        }

    def board_state(
        self,
        *,
        include: Sequence[str] | None = None,
        limit: int | None = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> dict:
        sections = _normalize_sections(include, BOARD_SECTIONS, default=("counts", "footprints"))
        if self.pcb_path is None:
            return _unsupported(
                "no pcb_path was given, and the file backend has no live instance to ask",
                remedy="pass pcb_path, or connect to a running KiCad for copilot mode",
            )
        if not self.pcb_path.is_file():
            return {"status": "error", "reason": f"file not found: {self.pcb_path}"}
        try:

            board = write_layer.load_pcb(self.pcb_path)
        except Exception as exc:  # noqa: BLE001 - evidence-gated return
            return {"status": "error", "reason": f"could not read {self.pcb_path}: {exc}"}

        result: dict[str, Any] = {
            "status": "ok",
            "mode": self.mode,
            "source": self.source,
            "sections": sorted(sections),
            "board": {"name": self.pcb_path.stem, "path": str(self.pcb_path)},
        }
        try:
            if "counts" in sections:
                result["counts"] = {
                    "footprints": board.footprint_count,
                    "tracks": board.segment_count,
                    "vias": board.via_count,
                    "zones": board.zone_count,
                    "nets": board.net_count,
                }
            if "footprints" in sections:
                origin, origin_problem = _origin(board._sexp)
                result.update(frame="page", origin_mm=origin)
                if origin_problem:
                    result["origin_problem"] = origin_problem
                rows, unread = _file_footprint_rows(board, origin)
                if unread:
                    result["status"] = "incomplete"
                    result["reason"] = f"{len(unread)} footprint position(s) are not known: " + "; ".join(unread[:5])
                rows.sort(key=lambda r: (r.get("reference") or "~", r.get("uuid") or ""))
                result["footprints"] = paginate(rows, limit, offset)
            if "nets" in sections:
                nets = [
                    {
                        "name": getattr(n, "name", None),
                        "net_code": getattr(n, "number", getattr(n, "code", None)),
                    }
                    for n in board.nets
                ]
                nets.sort(key=lambda r: str(r.get("name") or ""))
                result["nets"] = paginate(nets, limit, offset)
            if "stackup" in sections:
                try:
                    count = len(raw_geometry.copper_stack(board._sexp))
                    unknown = None if count else "the board has no layer table"
                except raw_geometry.RawGeometryError as exc:
                    count, unknown = 0, str(exc)
                result["stackup"] = {
                    "copper_layer_count": count or None,
                    "enabled_layers": [str(layer) for layer in board.layers],
                }
                if unknown:
                    result["status"] = "incomplete"
                    why = f"the number of copper layers is not known: {unknown}"
                    result["reason"] = f"{result['reason']}; {why}" if "reason" in result else why
        except Exception as exc:  # noqa: BLE001 - evidence-gated return
            return {
                "status": "partial",
                "mode": self.mode,
                "source": self.source,
                "reason": f"file board read failed part-way through: {exc}",
                "partial_result": result,
            }
        return result

    def schematic_state(
        self,
        *,
        include: Sequence[str] | None = None,
        limit: int | None = DEFAULT_LIMIT,
        offset: int = 0,
    ) -> dict:
        sections = _normalize_sections(include, SCHEMATIC_SECTIONS, default=("counts", "symbols"))
        if self.sch_path is None:
            return _unsupported(
                "no sch_path was given, and the file backend has no live instance to ask",
                remedy="pass sch_path, or connect to a running KiCad for copilot mode",
            )
        if not self.sch_path.is_file():
            return {"status": "error", "reason": f"file not found: {self.sch_path}"}
        try:
            from kicad_tools.schema import Schematic

            schematic = write_layer.load_model(Schematic, self.sch_path)
        except Exception as exc:  # noqa: BLE001 - evidence-gated return
            return {"status": "error", "reason": f"could not read {self.sch_path}: {exc}"}

        result: dict[str, Any] = {
            "status": "ok",
            "mode": self.mode,
            "source": self.source,
            "sections": sorted(sections),
            "schematic": {"name": self.sch_path.stem, "path": str(self.sch_path)},
        }
        try:
            symbols = list(schematic.symbols)
            labels = list(schematic.labels)
            sheets = list(schematic.sheets)
            if "counts" in sections:
                result["counts"] = {
                    "symbols": len(symbols),
                    "labels": len(labels),
                    "sheet_symbols": len(sheets),
                }
            if "symbols" in sections:
                rows = [_file_symbol_row(sym) for sym in symbols]
                rows.sort(key=lambda r: (r.get("reference") or "~", r.get("uuid") or ""))
                result["symbols"] = paginate(rows, limit, offset)
            if "labels" in sections:
                rows = [
                    {
                        "text": getattr(lbl, "text", None),
                        "uuid": str(getattr(lbl, "uuid", "")) or None,
                        "x_mm": _xy(getattr(lbl, "position", None))[0],
                        "y_mm": _xy(getattr(lbl, "position", None))[1],
                    }
                    for lbl in labels
                ]
                result["labels"] = paginate(rows, limit, offset)
            if "sheets" in sections:
                # Name and file from the raw node, both spellings (KiCad 6 wrote "Sheet file";
                # kicad_tools reads only "Sheetfile" and left the KiCad 6 file empty, ticket 26).
                from boardproof import sheet_tree

                raw = {}
                for node in schematic.sexp.find_children("sheet"):
                    uuid_nodes = node.find_children("uuid")
                    uuid = (uuid_nodes[0].get_string(0) or "") if uuid_nodes else ""
                    raw[uuid] = (sheet_tree.sheet_name_property(node), sheet_tree.sheet_file_property(node)[0])
                rows = []
                for sheet in sheets:
                    uuid = str(getattr(sheet, "uuid", "")) or ""
                    raw_name, raw_file = raw.get(uuid, (None, None))
                    rows.append(
                        {
                            "uuid": uuid or None,
                            "name": getattr(sheet, "name", None) or raw_name,
                            "filename": getattr(sheet, "filename", None) or raw_file,
                        }
                    )
                result["sheets"] = paginate(rows, limit, offset)
        except Exception as exc:  # noqa: BLE001 - evidence-gated return
            return {
                "status": "partial",
                "mode": self.mode,
                "source": self.source,
                "reason": f"file schematic read failed part-way through: {exc}",
                "partial_result": result,
            }
        return result

    def selection(self, *, document: str = "both") -> dict:
        return _unsupported(
            "'what is selected' is a live-GUI concept and has no meaning for a file on disk",
            remedy=(
                "connect to a running KiCad (copilot mode) to read the human's selection, or "
                "address items by reference designator, which works in both modes"
            ),
        )


def _xy(position: Any) -> tuple[float | None, float | None]:
    if position is None:
        return None, None
    if isinstance(position, (tuple, list)) and len(position) >= 2:
        return float(position[0]), float(position[1])
    x = getattr(position, "x", None)
    y = getattr(position, "y", None)
    return (float(x) if x is not None else None, float(y) if y is not None else None)


def _origin(root: Any) -> tuple[list[float] | None, str | None]:
    """``(origin_mm, problem)``: the page point the board-local tools count from, or None and why it is not known."""
    from boardproof.toolsets import placement

    try:
        fields, problem = placement._outline_frame(root)
    except Exception as exc:  # noqa: BLE001 - unknown is None, never a guessed origin
        return None, str(exc)
    return (None, problem) if problem else (fields["origin_mm"], None)


def _row_positions(at_page: Any, origin: list[float] | None) -> dict:
    """The two positions of a footprint row: ``at_page_mm`` as in the file, ``at_local_mm`` what place_footprints takes as
    x, y. None where it is not known."""
    if at_page is None or None in at_page:
        return {"at_page_mm": None, "at_local_mm": None}
    local = None if origin is None else [round(at_page[0] - origin[0], 6) + 0.0, round(at_page[1] - origin[1], 6) + 0.0]
    return {"at_page_mm": [at_page[0], at_page[1]], "at_local_mm": local}


def _file_footprint_rows(board: Any, origin: list[float] | None) -> tuple[list[dict], list[str]]:
    """``(rows, problems)``: one row per footprint, its position the page position of the raw ``(at)`` (the model's own is
    relative to the outline's origin); a position that cannot be read is null and named."""
    nodes = [c for c in board._sexp.children if not c.is_atom and c.name == "footprint"]
    rows, problems = [], []
    for fp, node in zip(board.footprints, nodes, strict=True):
        try:
            at: tuple = raw_geometry.at_of(node, f"footprint {raw_geometry.reference_of(node) or '?'}")[:2]
        except raw_geometry.RawGeometryError as exc:
            at = (None, None)
            problems.append(str(exc))
        rows.append(_file_footprint_row(fp, at, origin))
    return rows, problems


def _file_footprint_row(fp: Any, at: tuple, origin: list[float] | None) -> dict:
    return {
        "reference": getattr(fp, "reference", None),
        "value": getattr(fp, "value", None),
        **_row_positions(at, origin),
        "rotation_degrees": getattr(fp, "rotation", None),
        "layer": getattr(fp, "layer", None),
        "locked": getattr(fp, "locked", None),
        "uuid": str(getattr(fp, "uuid", "")) or None,
        "library_id": getattr(fp, "name", None),
    }


def _file_symbol_row(sym: Any) -> dict:
    x_mm, y_mm = _xy(getattr(sym, "position", None))
    return {
        "reference": getattr(sym, "reference", None),
        "value": getattr(sym, "value", None),
        "footprint": getattr(sym, "footprint", None) or None,
        "x_mm": x_mm,
        "y_mm": y_mm,
        "uuid": str(getattr(sym, "uuid", "")) or None,
    }


def _normalize_sections(
    include: Sequence[str] | None, allowed: Sequence[str], *, default: Sequence[str]
) -> set[str]:
    if not include:
        return set(default)
    if any(str(s).lower() == "all" for s in include):
        return set(allowed)
    return {str(s).lower() for s in include if str(s).lower() in allowed} or set(default)


# ---------------------------------------------------------------------------
# Resolution: the single entry point every mode-aware tool calls
# ---------------------------------------------------------------------------


@dataclass
class BackendChoice:
    """Either a usable backend, or an actionable explanation of why not."""

    backend: Any | None
    requested_mode: str
    error: dict | None = None
    fell_back: bool = False
    fell_back_reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.backend is not None

    def annotate(self, result: dict) -> dict:
        """Stamp provenance onto a backend result so it can never be mistaken.

        A caller reading ``source: "file"`` on a result they asked for in
        ``auto`` mode learns immediately that they are *not* looking at the
        live GUI -- which is the whole point of refusing a silent fallback.
        """
        if not isinstance(result, dict):
            return result
        result.setdefault("mode", getattr(self.backend, "mode", None))
        result.setdefault("source", getattr(self.backend, "source", None))
        result["requested_mode"] = self.requested_mode
        if self.fell_back:
            result["fell_back_to_file"] = True
            result["fell_back_reason"] = self.fell_back_reason
        return result


def resolve_backend(
    mode: str = MODE_AUTO,
    *,
    pcb_path: str | Path | None = None,
    sch_path: str | Path | None = None,
    socket_url: str | None = None,
    timeout_ms: int | None = None,
    for_mutation: bool = False,
) -> BackendChoice:
    """Pick the backend for this call. **The whole seam is this function.**

    ``mode``:
      * ``"copilot"``  -- live KiCad only. Fails closed if unreachable.
      * ``"autopilot"`` -- files only.
      * ``"auto"`` (default) -- prefer live; for *reads*, fall back to files
        when the transport is unreachable **and** paths were supplied,
        always reporting that it happened. For mutations
        (``for_mutation=True``) there is no fallback at all.
    """
    mode = (mode or MODE_AUTO).lower()
    if mode not in (MODE_COPILOT, MODE_AUTOPILOT, MODE_AUTO):
        return BackendChoice(
            backend=None,
            requested_mode=mode,
            error={
                "status": "error",
                "reason": f"unknown mode {mode!r}",
                "valid_modes": [MODE_COPILOT, MODE_AUTOPILOT, MODE_AUTO],
            },
        )

    if mode == MODE_AUTOPILOT:
        return BackendChoice(FileBackend(pcb_path, sch_path), requested_mode=mode)

    conn = ipc_connection.get_connection(socket_url, timeout_ms=timeout_ms)
    try:
        conn.kicad()
    except IpcUnavailableError as exc:
        if mode == MODE_COPILOT:
            error = exc.to_dict()
            error["mode_requested"] = MODE_COPILOT
            error["fail_closed"] = True
            error["note"] = (
                "copilot mode never silently falls back to editing files: a live KiCad may "
                "have the design open with unsaved changes, and writing the file behind it "
                "would lose the human's work. Either start/enable KiCad, or call again with "
                "mode='autopilot' to work on the files deliberately."
            )
            return BackendChoice(backend=None, requested_mode=mode, error=error)
        # mode == auto
        if for_mutation:
            error = exc.to_dict()
            error["mode_requested"] = MODE_AUTO
            error["fail_closed"] = True
            error["note"] = (
                "mode='auto' will fall back to files for reads, but never for a mutation -- "
                "choose mode='autopilot' explicitly to write to files."
            )
            return BackendChoice(backend=None, requested_mode=mode, error=error)
        if pcb_path is None and sch_path is None:
            error = exc.to_dict()
            error["mode_requested"] = MODE_AUTO
            error["note"] = (
                "no live KiCad, and no file path to fall back to -- supply pcb_path/sch_path "
                "or start KiCad with the API enabled."
            )
            return BackendChoice(backend=None, requested_mode=mode, error=error)
        return BackendChoice(
            FileBackend(pcb_path, sch_path),
            requested_mode=mode,
            fell_back=True,
            fell_back_reason=exc.reason,
        )
    return BackendChoice(IpcBackend(conn), requested_mode=mode)
