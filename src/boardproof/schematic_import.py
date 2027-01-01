"""Import footprints and nets from a schematic into a board (propose/confirm).

Contract: build ticket 17.
Ticket 10 measured what ``kicad_tools.PCB.from_schematic`` gets wrong on the
rung-1 project: it searches only the installed KiCad libraries (so J1, a part
of a project-local library such as rung 1's Rung1_USBC, is silently dropped), and without ``kicad-cli``
on PATH it falls back to a pure-Python netlist extractor that mislabels
PWR_FLAG and no-connect pins. This module is "Update PCB from Schematic" done
under the checkpoint discipline:

* ``kicad-cli`` is put on PATH first and is the only netlist source (no
  fallback extractor: a failed export is a failed import).
* Every footprint is resolved strictly through the project ``fp-lib-table``,
  then the installed KiCad libraries, then the user's global table. There is no
  "search every library" fallback. One unresolved footprint blocks the whole
  proposal and fails the whole confirm, naming the part; nothing is written.
* New footprints are staged on a deterministic grid (see ``_stage``): to the
  right of the Edge.Cuts bounding box by default, or from a declared origin,
  clear of each other and of the parts on the board by their courtyards and pads.
  Placement itself is a separate step.
* The result is a NEW revision directory built beside the source, reloaded
  fresh from disk and verified against the kicad-cli netlist before it is
  renamed into place (the shared checkpoint helper, ``boardproof.checkpoint``).
  The source project is never touched.

Mutations go through ``kicad_tools`` (``add_footprint_from_file``,
``assign_net_to_footprint_pad``), never raw text. Every position or net fact
used for verification is read from the raw S-expression (``parse_file``),
never from ``Footprint.position`` / ``Pad`` convenience properties (CLAUDE.md
hard rule 2).

Test seams (``footprint_dirs``, ``netlist_exporter``, module ``_clock``) are
keyword parameters of the Python functions only; the tool layer must not
expose them.
"""

from __future__ import annotations

import copy
import contextvars
import hashlib
import os
import re
import json
import math
import shutil
import subprocess
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from boardproof import (
    board_rules,
    checkpoint,
    copper_edge,
    courtyard_area,
    drc_compare,
    footprint_courtyard,
    footprint_page_form,
    kicad_cli,
    net_groups,
    output_detail,
    placement_anchor,
    raw_geometry,
    whole_sheets,
    write_layer,
)
from boardproof.board_view import OUTLINE_SHAPES as OUTLINE_SHAPES  # one list of shapes, pinned by test_board_view
from boardproof.board_view import read_board_view
from boardproof import verify_board as gate
from boardproof.ipc import discovery
from boardproof.raw_geometry import RawGeometryError, net_name, net_node_name, net_table
from boardproof.report_nets import uuids_on_several_nets
from boardproof.sheet_editing import pin_nodes
from boardproof.kicad_cli import SheetsNotWholeError, require_whole_sheets
from boardproof.sheet_tree import netlist_disagreement, parsed_sheet, path_key, placed_instances, property_parts
from boardproof.sheet_tree import walk as walk_sheet_tree

if not hasattr(gate, "_annotation_problems"):  # the sheet-hierarchy walk is reused, not copied
    raise ImportError("schematic_import reuses boardproof.verify_board._annotation_problems, which no longer exists")

_MAX_COPY_BYTES = 512 * 1024 * 1024

_clock = time.time  # replaced in tests
# token -> {"sch", "out_dir", "plan_hash", "staging_origin", "columns", "spacing"}
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board or schematic changed since the proposal was made: re-run propose_schematic_import"
_KEPT = "nothing was written and the revision_token is still valid"

_EXPORT_TIMEOUT = 120.0  # seconds for the kicad-cli netlist export (replaced in tests)
_JOIN_GRACE = 2.0  # the watcher waits this much longer than the subprocess timeout, so the child dies first

_STAGING_MARGIN = 10.0  # mm between the outline's right edge and the first staged column
_DEFAULT_COLUMNS = 5
_SYNCED_FLAGS = ("dnp", "exclude_from_bom", "exclude_from_pos_files")  # footprint attributes the schematic decides
_DEFAULT_SPACING = 15.0

NetlistExporter = Callable[[Path, Path], Any]

_OUTLINE_SAG_MM = 0.001  # how far a zone outline's arc may lie from the polyline the island check reads

# Tool text (GitHub issue 69); tests/test_import_stale_nets.py pins it in both tool descriptions.
DRC_SENTENCE = (
    "The confirm also writes pinfunction and pintype on every pad from the netlist, and runs kicad-cli DRC "
    "with --refill-zones (in memory; the revision keeps the stored fill, which the pour step refills) on the source "
    "and on the revision: a new error-level violation (by type and items), a net with "
    "more unconnected items or one that opened while another closed (" + net_groups.OPENED_CLAUSE + ") refuses it and no revision is written. The unconnected items are counted on "
    "copies of both boards (stored fill, not refilled) whose added-footprint and renetted pads have no net and whose "
    "swapped-footprint pads are removed, so an open item at such a pad does not refuse, and a break between "
    "the other pads cannot hide behind an edge to it; drc_excluded lists the revision's "
    "unconnected items that include such a pad. needs_routing (always present) lists the revision's unconnected items, with "
    "net, the two ends and the added, swapped or renetted pads among them, on the nets of such a pad: work that is left to route "
    "(the note of the result then begins by saying so). Where the import swaps or renets a pad, the real boards are "
    "compared too: two other pads that were joined and are not any more refuse it, naming them, and so does a net on which "
    "that cannot be told (what only the copper of remove_conflicting_copper joined is no such loss: it is compared with "
    "the source without that copper); accept_broken_by of the proposal takes such a loss where added, swapped or renetted pads "
    "were joined with them and all are of named parts, and needs_routing lists it (no_longer_joined, was_joined_through). A track, arc or via touching, or not proven clear of, a swapped footprint's "
    "pads that KiCad loads on another net than the file says (a foreign track under a new pad) refuses it too; "
    "this fails closed, so it also refuses when a swapped pad is renetted and a track touches only that pad, "
    "and when the source already had that file-versus-KiCad net difference."
)
# Issue 346: the propose tool text names the field sync and its two flags.
FIELDS_SENTENCE = (
    "New footprints always get the symbol's fields and its flags dnp, exclude_from_bom and exclude_from_pos_files (set and cleared); update_fields=true also "
    "writes them to footprints already on the board (values only: position, layer and visibility stay) and also overwrites their Value from the netlist, "
    "and remove_extra_fields=true (only with update_fields) removes their other non-mandatory fields. "
    "A new field is hidden on the Fab layer; a field named like a mandatory one blocks the proposal. "
    "flag_differences lists every footprint flag that differs from the schematic (board: the footprint's, for a new footprint "
    "the library's; written: whether the confirm writes it); schematic null means KiCad's netlist does not exclude the part from the position files, but a placed unit of it has no "
    "in_pos_files token (for example in a sheet older than KiCad 10), or its units contradict each other, and so gives no statement: the footprint keeps its exclude_from_pos_files. To "
    "state it, call set_symbol_flags with in_pos_files true or false (it refuses a part with units on several sheets: set that one in KiCad; a sheet below file version 20260101 first needs "
    "kicad-cli sch upgrade <sheet>, which writes yes for every symbol without it; KiCad 9 cannot open the sheet afterwards), then propose again. With update_fields=true field_changes lists the "
    "fields that change on footprints already on the board (null: absent before or removed; the first 20 without detail). "
    "variant_refs lists the parts with design variants: their board (variant ...) nodes are kept and their "
    "variant overrides are not applied (confirm_assembly_variants writes them); one whose board footprint "
    "is the base footprint gets the base fields, and one with another footprint (variant_held) gets no "
    "fields and is not replaced (its pad nets and pin data are still updated)."
)
# Issues 700 and 711: written on every import, as KiCad's update does.
SHEETS_SENTENCE = (
    "The confirm also sets the sheet name (the sheet path, / for the root; /<top sheet's file>/... where the project has several top-level sheets), sheet file and path (the link to the symbol: the uuids "
    "of its sheets and of the symbol) of every footprint that has a symbol, matched by reference, "
    "without an option, as KiCad's Update PCB from Schematic does: sheet_changes_count says how many values differ on footprints "
    "already on the board (above 0: the board is not up to date), sheet_changes gives each field, old value (board) and new value "
    "(schematic) with the count of footprints (the first 20 rows, all path values in one row with their count only; detail=true "
    "gives every row and the references), "
    "sheet_values_cleared always names reference, field and old value where the netlist has none, which the confirm removes, and "
    "sheet_values_kept the values that differ on a further footprint of the same reference, which KiCad does not update and the "
    "confirm does not write."
)
STALE_NETS_SENTENCE = (
    "Orphaned nets (declared on the board, used by no pad, track, arc, via or zone, and absent from "
    "the netlist) are listed in stale_nets_removed and removed by the confirm, as KiCad's Update PCB "
    "from Schematic does; a net that still has a pad or copper, or whose use cannot be read, is never "
    "removed and keeps the refusal, which names it."
)
SWAP_SENTENCE = (
    "replace_footprints=true (default false: mismatches are only listed) swaps each footprint_mismatches entry for the "
    "schematic's library footprint, listed in footprints_replaced: same raw position, orientation, side, reference, uuid "
    "and fields (the path follows the netlist, as on every footprint); pads, fp_ graphics and texts, attributes, settings and 3D models from the library; pad nets from "
    "the kicad-cli netlist. copper_under_new_pads lists every top-level track, arc and via on another net than the new pad it touches or may touch, "
    "with both nets. touches true: KiCad would give the copper the pad's net or report a short, so the confirm refuses the swap "
    "unless that copper is moved first or remove_conflicting_copper=true removes it. touches null: the distance to the pad is not measured; "
    "KiCad's net and DRC check at the confirm decides, which may import it, and remove_conflicting_copper=true blocks on such an item, "
    "unless it also touches an old or new pad of a swapped footprint: then it is listed in conflicting_copper and removed. The proposal is blocked, naming each, for a library id that does not resolve, a reference "
    "held by several footprints, a footprint on the back side, a locked footprint (unless replace_locked=true), a library "
    "footprint with zones, dimensions, images or an unknown item (swap not supported), a copper pad with no netlist node, "
    "a netlist pin with no pad or a board pad with a net whose number the library footprint lacks; the confirm "
    "refuses when kicad-cli DRC with --schematic-parity shows a new error or a new unconnected item."
)
# Issue 822: staging and the one refusal the caller may take.
STAGING_SENTENCE = (
    "New footprints are staged on a grid (columns, spacing in mm) on which a cell is skipped where the new part's courtyard "
    "or pads would meet those of another part or, without staging_origin, the outline's box; a footprint whose size cannot "
    "be read blocks the proposal. accept_broken_by (references of swapped footprints) lets the confirm take a connection "
    "lost between other pads where added, swapped or renetted pads were joined with them and all are of named parts; "
    "otherwise it refuses."
)
# Issue 433: a new library footprint whose origin sits elsewhere than the old one's would move the part.
ALIGN_SENTENCE = (
    "align (only with replace_footprints) picks what stays put: origin (default) keeps the raw (at ...); pad1 moves the "
    "footprint so the new pad 1 lands where the old pad 1 was; courtyard so the centre of the new F.CrtYd box lands where "
    "the old one was (raw footprint-local geometry turned by the footprint's angle). With pad1 or courtyard each "
    "footprints_replaced entry gives align and offset [dx, dy] in mm, the move of the (at ...); a footprint with no "
    "single copper pad 1, or with no readable courtyard, blocks the proposal, naming it. The conflicting_copper list and the "
    "net check use the aligned position."
)
# Issue 729: copper of a pure rename that is not shown linked to a pad.
RENAME_SENTENCE = (
    "A net whose pads all move to one new net takes its top-level tracks, arcs, vias and zones with it. Copper of it that "
    "is not shown linked to a pad blocks the import, except in a pure rename (the board does not have the new name, no "
    "other old net moves to it, the netlist does not have the old name, and no other board item that is read, such as a "
    "footprint's zone, a copper graphic or a tuning pattern, names the old net): "
    "there it takes the new name too and is listed in renamed_copper_not_shown_linked with kind, uuid, layers, place and "
    "why. In any rename it also lists copper linked only through removed copper or a swapped footprint's pad. The list is "
    "judged without the conflicting_copper and without the pads of swapped footprints, and says nothing about what an item joins."
)
# Issue 897: what differs between the schematic and the board and is not repaired by the import.
DIFFERENCES_SENTENCE = (
    "A renamed net that would not keep its net class (net_class_changes: both names, classes and clearances) blocks the "
    "proposal unless allow_orphaned_net_rules=true. pads_not_in_netlist names the pads that keep a net the netlist does not "
    "give them (not cleared). Without update_fields, field_differences lists up to 10 values and fields that differ and are "
    "not written, with their count. With replace_footprints, swap_settings_lost names local clearance, mask, paste and "
    "thermal settings and user texts of an old footprint that the library footprint is not shown to bring (a pad override counts "
    "as brought only when every library pad of its number has it). A library table entry "
    "that cannot be resolved blocks, naming its path variable."
)
# Issue 928: a split whose net goes on, and which schematic the confirm reads.
SPLIT_SENTENCE = (
    "A pad that leaves a net which another pad on the board keeps gets its new net, and that net keeps its name and copper. "
    "Only such a pad keeps its old net where a track, arc or via on another net than its new one touches it or is not proven "
    "clear of it, where its geometry is not read, or where something besides pads, tracks, vias and zones names the old net: "
    "pads_held lists it with why and the items; delete them (propose_track_window_clear, propose_via_edits, "
    "confirm_track_edit; an arc or a track with a solder mask opening in KiCad) and propose again. Refused for a net with copper: a split in which no pad stays, a merge, a swap. "
    "The import keeps the stored zone fill: where a pad changes its net and no copper moves with it, zones_to_refill lists "
    "every copper zone (propose_zone_refill, confirm_zone_refill). The confirm reads the schematic the proposal named and "
    "refuses a changed or missing one; replace_footprints needs the board's own."
)
# Issue 431: the opt-in removal of the copper a swap would leave across the pads.
COPPER_SENTENCE = (
    "remove_conflicting_copper=true (only with replace_footprints; default false) lists in conflicting_copper every "
    "top-level track, arc and via whose copper touches an old or a new pad of a swapped footprint (raw pad and track "
    "geometry, a blind or buried via on the layers it spans) and the confirm removes them; locked copper, a group member "
    "or copper near a pad whose shape is not measured blocks the proposal, naming each. A row carries drawing_contact where a copper "
    "drawing, text or zone of a footprint touches or may touch it. On the nets that lost copper more unconnected items are "
    "allowed: the confirm lists the revision's unconnected items on those nets in unconnected_after_removal, and "
    "verify_board still counts every one of them. KiCad's own update never removes copper."
)
COPPER_CONFIRM_SENTENCE = (
    "With remove_conflicting_copper the confirm removes the listed conflicting_copper, lets the nets that lost it have "
    "more unconnected items (listed in unconnected_after_removal; verify_board still counts every one), and then "
    "compares the net KiCad gives each copper item of the revision with the net in the file: a difference, or a check "
    "that could not run, makes the status incomplete with net_differences; the revision stays as written."
)


# --- small helpers ------------------------------------------------------------


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _norm(path: str | Path) -> str:
    return os.path.normcase(str(Path(path).resolve()))


def _parse(path: str | Path) -> Any:

    return write_layer.load(path)


def _natural_key(ref: str) -> list:
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", ref)]


# --- netlist ------------------------------------------------------------------


class _Blocked(Exception):
    """The import cannot be proposed; the message is the reason (no token is issued)."""


# the sheets the running import call has read, for the question ``_kicad_cli_export`` asks (issue 821)
_CALL_SHEETS: contextvars.ContextVar[dict | None] = contextvars.ContextVar("boardproof_import_sheets", default=None)


def _kicad_cli_export(sch_path: Path, out_path: Path) -> None:
    """Write the kicadsexpr netlist with kicad-cli only, under a timeout. No Python fallback
    extractor: it mislabels PWR_FLAG and no-connect pins."""
    from boardproof.kicad_cli import ensure_kicad_cli_on_path

    cli = ensure_kicad_cli_on_path()
    require_whole_sheets(sch_path, _CALL_SHEETS.get())  # this call does not pass kicad_cli._run
    # the real folder: kicad-cli sees the real current directory, and a path through a link gave (sheetfile "../link/x.kicad_sch")
    sch_path, out_path = Path(os.path.realpath(Path(sch_path).parent)) / Path(sch_path).name, Path(os.path.abspath(out_path))
    cmd = [str(cli), "sch", "export", "netlist", "--format", "kicadsexpr", "--output", str(out_path), str(sch_path)]
    try:
        # cwd (issue 700, measured with kicad-cli 10.0.9): without a .kicad_pro beside the sheet the Sheetfile of the root's
        # parts is the path from the current directory, which the import would write to the board
        proc = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", check=False, timeout=_EXPORT_TIMEOUT,
                              cwd=sch_path.parent)
    except subprocess.TimeoutExpired as exc:
        raise _Blocked(f"kicad-cli netlist export timed out after {_EXPORT_TIMEOUT:g}s") from exc
    if proc.returncode != 0 or not out_path.is_file():
        raise RuntimeError(f"kicad-cli netlist export failed (exit {proc.returncode}): {proc.stderr.strip()}")


def _kicad_cli_netlist(sch_path: Path, out_path: Path) -> Any:
    """The kicad-cli netlist, parsed (``_load_netlist`` parses the file once itself)."""
    from kicad_tools.operations.netlist import Netlist

    _kicad_cli_export(sch_path, out_path)
    return Netlist.load(out_path)


def _call_with_timeout(fn: Callable[[], Any]) -> Any:
    """Run ``fn`` and give up after ``_EXPORT_TIMEOUT`` seconds (covers any exporter, not only the
    subprocess one). A hung exporter thread is a daemon: it cannot keep the server alive."""
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised on the caller's thread
            box["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(_EXPORT_TIMEOUT + _JOIN_GRACE)
    if thread.is_alive():
        raise _Blocked(f"netlist export did not finish within {_EXPORT_TIMEOUT:g}s")
    if "error" in box:
        raise box["error"]
    return box["value"]


def _variant_footprints(comp: Any) -> list[str]:
    """The Footprint field of each design variant of a netlist component that has one, by the variant's name without case, the
    order in which KiCad goes through them."""
    def name(node: Any) -> str:
        return next((str(n.values[0]) for n in node.find_children("name") if n.values), "")

    variants = [v for vs in comp.find_children("variants") for v in vs.find_children("variant")]
    fields = [f for v in sorted(variants, key=lambda v: name(v).lower())
              for block in v.find_children("fields") for f in block.find_children("field") if name(f) == "Footprint"]
    return [str(a.value) for f in fields for a in f.children if a.is_atom and str(a.value)]


def _netlist_components(tree: Any) -> list[dict]:
    """Raw component records of an exported kicadsexpr netlist (symbol uuid, sheet path, sheet properties)."""
    comps = tree.find("components")
    out: list[dict] = []
    for comp in comps.find_all("comp") if comps is not None else []:
        def first(node: Any, key: str) -> str:
            # direct children only: find() descends, and sheetpath also holds a tstamps node
            n = next((c for c in node.children if c.name == key), None)
            return str(n.values[0]) if n is not None and n.values else ""

        props: dict[str, str] = {}
        flags: set[str] = set()
        # direct children only: find_all would also read a (variants (variant (property (name "dnp"))))
        # override as the base DNP (issue 428, seen in a kicad-cli 10.0.7 netlist)
        for prop in (c for c in comp.children if c.name == "property"):
            name = first(prop, "name")
            # the flag has no (value ..); a custom field named dnp has one and is no flag (issue 273)
            if name in _SYNCED_FLAGS and prop.find("value") is None:
                flags.add(name)
            props[name] = first(prop, "value")
        sheetpath = comp.find("sheetpath")
        # (fields (field (name "MPN") "value") ...): the symbol's fields as KiCad's update reads them
        fields: dict[str, str] = {}
        for block in (c for c in comp.children if c.name == "fields"):
            for field in (c for c in block.children if c.name == "field"):
                atoms = [str(a.value) for a in field.children if a.is_atom]
                fields[first(field, "name")] = atoms[0] if atoms else ""
        libsource = next((c for c in comp.children if c.name == "libsource"), None)
        out.append(
            {
                "part": first(libsource, "part") if libsource is not None else "",
                "reference": first(comp, "ref"),
                "value": first(comp, "value"),
                "tstamps": first(comp, "tstamps"),
                # every symbol uuid of the part: kicad-cli lists all units of a multi-unit part here
                "uuids": [str(v) for c in comp.children if c.name == "tstamps" for v in c.values],
                "sheet_names": first(sheetpath, "names") if sheetpath is not None else "",
                "sheet_tstamps": first(sheetpath, "tstamps") if sheetpath is not None else "",
                "sheetname": props.get("Sheetname", ""),
                "sheetfile": props.get("Sheetfile", ""),
                "footprints": [first(comp, "footprint"), *_variant_footprints(comp)],
                **{flag: flag in flags for flag in _SYNCED_FLAGS},
                "fields": fields,
                # KiCad 10 overlays a variant's fields (firstAssociatedVariant); not modelled here
                "variants": any(c.name in ("variant", "variants") for c in comp.children),
            }
        )
    return out


def _netlist_nodes(tree: Any) -> set[tuple[str, str]]:
    """``(reference, pin)`` of every ``(nets (net ... (node (ref R) (pin P) ...)))`` of an exported
    kicadsexpr netlist, read from the raw S-expression. kicad-cli gives every pin of a placed
    unit a node, an unconnected pin on a net of its own (``unconnected-(U30A-GPIO12-Pad40)``)."""
    out: set[tuple[str, str]] = set()
    for nets in tree.find_children("nets"):
        for net in nets.find_children("net"):
            for node in net.find_children("node"):
                ref, pin = node.find_children("ref"), node.find_children("pin")
                if ref and pin:
                    out.add((ref[0].get_string(0) or "", pin[0].get_string(0) or ""))
    return out


def _load_netlist(
    sch_path: Path, exporter: NetlistExporter | None, parsed: dict | None = None
) -> tuple[Any, list[dict], set[tuple[str, str]]]:
    """``(Netlist, raw component records, raw net nodes)``; the raw records and nodes are empty
    when the exporter wrote no file."""
    td = Path(tempfile.mkdtemp(prefix="kmcp-net-"))
    try:
        out = td / "import.kicad_net"
        if exporter is None:
            # the default exporter: one parse of the file serves the Netlist and both raw readers
            # (it was three: Netlist.load, then one parse each for the components and the nodes)
            def export_and_parse() -> tuple[Any, list[dict], set[tuple[str, str]]]:
                # export, parse and build the Netlist all inside the timeout, as Netlist.load was
                from kicad_tools.operations.netlist import Netlist

                token = _CALL_SHEETS.set(parsed)  # set here: the thread of _call_with_timeout takes no context with it
                try:
                    _kicad_cli_export(sch_path, out)
                finally:
                    _CALL_SHEETS.reset(token)
                if not out.is_file():
                    return Netlist.load(out), [], set()  # raises as the exporter always did
                tree = _parse(out)
                return Netlist.from_sexp(tree), _netlist_components(tree), _netlist_nodes(tree)

            try:
                return _call_with_timeout(export_and_parse)
            except SheetsNotWholeError as exc:  # blocked, by the sheet's name, as the import's own checks say it
                raise _Blocked(str(exc)) from exc
        netlist = _call_with_timeout(lambda: exporter(sch_path, out))
        if not out.is_file():
            return netlist, [], set()
        tree = _parse(out)  # one parse for both raw readers
        return netlist, _netlist_components(tree), _netlist_nodes(tree)
    finally:
        for _ in range(10):  # a just-killed child can hold the directory for a moment on Windows
            shutil.rmtree(td, ignore_errors=True)
            if not td.exists():
                break
            time.sleep(0.1)


def _netlist_digest(netlist: Any) -> str:
    comps = sorted((c.reference, c.value, c.footprint) for c in netlist.components)
    nets = sorted((n.name, sorted((x.reference, str(x.pin)) for x in n.nodes)) for n in netlist.nets if n.name)
    return hashlib.sha256(json.dumps([comps, nets]).encode()).hexdigest()


# --- footprint resolution -----------------------------------------------------


def _tables_class() -> type:
    """The reader of KiCad's library tables. Built on first use: ``footprint_proof`` imports this module."""
    from boardproof import footprint_proof

    class _Tables(footprint_proof.ProvenResolver):
        """KiCad's library tables and path variables as ``footprint_proof`` reads them, for every KiCad version the import
        runs with (issue 897): nested tables, the variables of KiCad's settings, the global table of every system."""

        def __init__(self, project_dir: Path) -> None:
            self.project_dirs, self.project_dir = [project_dir], project_dir
            # the answer asked once per process: verify_board reads the tables too (issue 939), and it adds no run of its own
            version = re.match(r"(\d+)\.(\d+)", kicad_cli._version_of(kicad_cli.find_kicad_cli()))  # noqa: SLF001
            if not version:
                raise footprint_proof.Unproven("the version of kicad-cli cannot be read, so KiCad's configuration folder cannot be located")
            self.major = version[1]
            home = os.environ.get("KICAD_CONFIG_HOME")
            root = Path(home) if home else discovery._config_root()
            # no folder to locate (Windows without APPDATA): there are no settings and no global table to read
            self.config = root.absolute() / f"{version[1]}.{version[2]}" if root is not None else project_dir / "no-kicad-config"

        def rows(self, table: Path) -> list[tuple[str, tuple[str, str, bool]]]:
            """``(nickname, (type, uri, disabled))`` of every library of ``table`` and the tables it nests; [] without one."""
            self.text_variables = self._text_variables()
            return self._read(table, ()) if os.path.lexists(table) else []

        def _variable(self, name: str) -> str:
            # KiCad does not overwrite a variable of the environment with its settings (common/pgm_base.cpp, 10.0.0)
            if os.environ.get(name) and name != "KIPRJMOD" and name not in self.text_variables:
                return os.environ[name]
            current = f"KICAD{self.major}_FOOTPRINT_DIR"
            configured = self._configured()
            # KiCad's KIwxExpandEnvVars (common/common.cpp, 10.0.0): a KICADn_FOOTPRINT_DIR that is not set is the current one
            if re.fullmatch(r"KICAD\d+_FOOTPRINT_DIR", name) and name not in self.text_variables \
                    and name not in os.environ and name not in configured:
                name = current
            if name == current and name not in self.text_variables and name not in os.environ and name not in configured:
                stock = kicad_cli.stock_dir("footprints")
                if stock is not None:
                    return str(stock)
            return super()._variable(name)

    return _Tables


def _installed_footprint_dirs() -> list[Path]:
    dirs: list[Path] = []
    env = os.environ.get("KICAD_FOOTPRINT_DIR")
    if env:
        dirs.append(Path(env))
    try:
        from boardproof.kicad_cli import stock_dir

        if stock := stock_dir("footprints"):
            dirs.append(stock)
    except Exception:  # noqa: BLE001
        pass
    return [d for d in dirs if d.is_dir()]


class Resolver:
    """The ``.kicad_mod`` of a library id: the project's fp-lib-table, then the global one, then the installed libraries.
    A nickname a table declares, or a table that cannot be read, never falls through to another source (issue 897)."""

    def __init__(self, project_dir: Path, footprint_dirs: Sequence[str | Path] | None) -> None:
        self.project_dir = project_dir.resolve()
        dirs = [Path(d) for d in footprint_dirs] if footprint_dirs is not None else _installed_footprint_dirs()
        self.installed = dirs
        # The global table is only consulted for the real installed-library mode.
        self._global = footprint_dirs is None
        self._reader: Any = None
        self._tables: dict[str, list | str] = {}  # source -> rows, or why the table cannot be read

    def _read(self, source: str) -> list | str:
        from boardproof import footprint_proof

        if source not in self._tables:
            try:
                reader = self._reader = self._reader or _tables_class()(self.project_dir)
                folder = self.project_dir if source == "project" else reader.config
                self._tables[source] = reader.rows(folder / "fp-lib-table")
            except (footprint_proof.Unproven, kicad_cli.KicadCliError, OSError) as exc:
                self._tables[source] = str(exc)
        return self._tables[source]

    def entries(self) -> list[tuple[str, str, str, str, bool]]:
        """Every entry of the tables read so far, for the plan's hash."""
        return sorted((source, nick, *entry) for source, rows in self._tables.items() if isinstance(rows, list)
                      for nick, entry in rows)

    def resolve(self, library_id: str) -> tuple[Path | None, str, str]:
        """``(file, source, reason)``; ``file`` is None when unresolved."""
        if not library_id:
            return None, "", "the symbol has an empty Footprint field"
        if ":" not in library_id:
            return None, "", f"footprint {library_id!r} has no library nickname"
        from boardproof import footprint_proof

        nick, name = library_id.split(":", 1)
        for source in ("project", "global") if self._global else ("project",):
            rows = self._read(source)
            if isinstance(rows, str):
                return None, "", f"the {source} fp-lib-table cannot be read, so which library {nick!r} is cannot be told: {rows}"
            found = [entry for n, entry in rows if n == nick]
            if not found:
                continue
            where = f"library {nick!r} ({source} fp-lib-table)"
            if len(found) > 1:
                return None, "", f"{where} is declared {len(found)} times"
            kind, uri, disabled = found[0]
            if disabled or kind != "KiCad":
                return None, "", f"{where} is disabled or of type {kind!r}, not an enabled KiCad library"
            try:
                directory = self._reader._path(uri, f"the uri of {where}")
            except (footprint_proof.Unproven, kicad_cli.KicadCliError, OSError) as exc:
                return None, "", f"{where} cannot be resolved: {exc}"
            f = directory / f"{name}.kicad_mod"
            if not f.is_file():
                return None, "", f"{where}, {directory}, has no {name}.kicad_mod"
            stock = source == "global" and any(directory.parent == d for d in self.installed)
            return f, "installed" if stock else source, ""
        for d in self.installed:
            f = d / f"{nick}.pretty" / f"{name}.kicad_mod"
            if f.is_file():
                return f, "installed", ""
        return None, "", f"library {nick!r} not in the project fp-lib-table, the installed libraries or the global table, or it lacks {name}.kicad_mod"


# --- board facts (raw S-expression) -----------------------------------------------


def _reference_of(fp: Any) -> str:
    for child in fp.children:
        if child.name == "property" and property_parts(child)[0] == "Reference":
            return property_parts(child)[1]
    for child in fp.children:  # KiCad 7 fp_text form
        if child.name == "fp_text" and len(child.values) > 1 and str(child.values[0]) == "reference":
            return str(child.values[1])
    return ""


def _board_refs(root: Any) -> set[str]:
    return {_reference_of(n) for n in root.children if n.name == "footprint"} - {""}


def _outline_bbox(root: Any) -> tuple[float, float, float, float] | None:
    """The box of ``_read_outline``."""
    return _read_outline(root)[0]


def _read_outline(root: Any) -> tuple[tuple[float, float, float, float] | None, list[str]]:
    """``(box, problems)`` of the board's outline as the shared reader reads it (``raw_geometry.outline_of``): Edge.Cuts
    shapes of the board and of its footprints."""
    outline = raw_geometry.outline_of(root)
    return _rounded(outline.bbox_mm), list(outline.problems)


def _rounded(box: tuple[float, float, float, float] | None) -> tuple[float, float, float, float] | None:
    """Without the float noise of a fitted arc: KiCad's numbers end at 1 nm."""
    return None if box is None else (round(box[0], 9), round(box[1], 9), round(box[2], 9), round(box[3], 9))


def _staging_outline(view: Any) -> tuple[tuple[float, float, float, float] | None, list[str]]:
    """``(box, problems)``: the outline box the staging goes beside, and what keeps it from being proven."""
    return _read_outline(SimpleNamespace(children=[*view.children, *view.edge_extras]))


def _is_board_only(fp: Any) -> bool:
    """``(attr ... board_only)``: KiCad's "Not in schematic" flag (FP_BOARD_ONLY)."""
    return any(c.name == "attr" and "board_only" in map(str, c.values) for c in fp.children)


def _footprint_facts(root: Any) -> dict[str, dict]:
    """ref -> {name, at} of every footprint, from the raw nodes."""
    out: dict[str, dict] = {}
    for n in root.children:
        if n.name != "footprint":
            continue
        at = n.find("at")
        out[_reference_of(n)] = {
            "name": str(n.values[0]) if n.values else "",
            "at": [float(v) for v in at.values[:2]] if at is not None and len(at.values) >= 2 else None,
        }
    return out


_Box = tuple[float, float, float, float]
_STAGING_GAP = 0.5  # mm between the boxes of two parts, and between a part and the outline's box
_BODY_LAYERS = ("F.SilkS", "B.SilkS", "F.Fab", "B.Fab")  # where a footprint without a courtyard shows its size


def _extent(fp: Any, at: tuple[float, float] = (0.0, 0.0), angle: float = 0.0, *, placed: bool = False) -> _Box | None:
    """The box round a footprint's courtyards and pad copper, without a courtyard round its silk and fab shapes too, with the
    footprint at ``at`` turned by ``angle``; None when it has none of them. ``placed``: a footprint on a board, not a library
    file. Raises ``RawGeometryError`` when a part of it cannot be read."""
    points = placement_anchor._courtyard_points(fp, at, angle)
    courtyard = bool(points)
    if not courtyard:
        points = placement_anchor._courtyard_points(fp, at, angle, _BODY_LAYERS)
    try:
        boxes = [box for _, box in footprint_courtyard._pads(fp, placed)]
    except (footprint_courtyard.UnmeasuredPads, RawGeometryError):
        if not courtyard:
            raise
        boxes = []  # the courtyard is what KiCad checks for overlap; the confirm's DRC judges the pads
    for x0, y0, x1, y1 in boxes:
        points += [raw_geometry.place(at, angle, p) for p in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
    # A new part's keepout reaches as far as its outline does (issue 939). Not that of a placed one: one that an earlier
    # import left in library coordinates would stretch the part's box across the board.
    if points and not placed:
        points += [raw_geometry.place(at, angle, p) for p in footprint_page_form.zone_points(fp)]
    if not points:
        return None
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def _board_extents(root: Any) -> list[_Box]:
    """The box of every footprint on the board that can be read; the others keep the half-pitch rule of ``_stage``, and the
    confirm's DRC refuses an overlap."""
    out: list[_Box] = []
    for fp in root.children:
        if fp.name != "footprint":
            continue
        try:
            x, y, angle = raw_geometry.at_of(fp, f"footprint {_reference_of(fp)}")
            box = _extent(fp, (x, y), angle, placed=True)
        except (ValueError, footprint_courtyard.UnmeasuredPads):
            continue
        if box is not None:
            out.append(box)
    return out


def _meets(a: _Box, b: _Box) -> bool:
    return a[0] < b[2] + _STAGING_GAP and b[0] < a[2] + _STAGING_GAP and a[1] < b[3] + _STAGING_GAP and b[1] < a[3] + _STAGING_GAP


def _stage(
    refs: Sequence[str],
    outline: tuple[float, float, float, float] | None,
    origin: tuple[float, float] | None,
    columns: int,
    spacing: float,
    occupied: Sequence[Sequence[float]] = (),
    boxes: dict[str, _Box] | None = None,
    obstacles: Sequence[_Box] = (),
) -> tuple[dict[str, list[float]], dict]:
    """Deterministic grid, board-absolute coordinates, natural reference order.

    Default origin: ``(outline max x + 10 mm, outline min y)``, i.e. entirely
    to the right of the board, further right when a part reaches more than that
    to the left of its own origin; with no outline, ``(0, 0)``. A declared origin
    is used as given. Row-major, ``columns`` per row, ``spacing`` mm pitch.
    A grid cell is skipped when an existing footprint raw ``(at)`` lies within
    half a pitch of it (so a later import never lands on an earlier one), when
    the part's box (``boxes``, relative to its origin) would come within
    ``_STAGING_GAP`` of an ``obstacles`` box or of a part staged before it, and,
    for the default origin, when the cell or that box meets the outline's box.
    """
    boxes = boxes or {}
    declared = origin is not None
    if origin is not None:
        ox, oy = float(origin[0]), float(origin[1])
    elif outline is not None:
        reach = max((-b[0] for r, b in boxes.items() if r in refs), default=0.0)
        ox, oy = outline[2] + max(_STAGING_MARGIN, math.ceil(reach + _STAGING_GAP)), outline[1]
    else:
        ox, oy = 0.0, 0.0
    # kicad_tools serialises 6 significant digits; staged coordinates are kept on a 1 um grid so
    # the position that is planned is the position that survives a save and reload.
    ox, oy = round(ox, 3), round(oy, 3)
    spacing = round(spacing, 3)
    half = spacing / 2.0
    held = list(obstacles)

    def taken(x: float, y: float, box: _Box | None) -> bool:
        if any(abs(x - px) < half and abs(y - py) < half for px, py in occupied):
            return True
        if not declared and outline is not None:
            if outline[0] <= x <= outline[2] and outline[1] <= y <= outline[3]:
                return True
            if box is not None and _meets(box, outline):
                return True
        return box is not None and any(_meets(box, other) for other in held)

    positions: dict[str, list[float]] = {}
    cell = 0
    skipped = 0
    for ref in sorted(refs, key=_natural_key):
        own = boxes.get(ref)
        while True:
            x, y = ox + (cell % columns) * spacing, oy + (cell // columns) * spacing
            box = None if own is None else (x + own[0], y + own[1], x + own[2], y + own[3])
            cell += 1
            if not taken(x, y, box):
                break
            skipped += 1
            if cell > 100000:
                raise _Blocked("no free staging cell found")
        positions[ref] = [round(x, 3), round(y, 3)]
        if box is not None:
            held.append(box)
    info = {
        "origin": [ox, oy],
        "declared": declared,
        "columns": columns,
        "spacing_mm": spacing,
        "order": "natural reference order, row-major; a cell is skipped where the part would meet another part"
        + ("" if declared else " or the outline's box"),
        "cells_skipped": skipped,
    }
    return positions, info


# --- plan -------------------------------------------------------------------------


def _placed_symbols(root_sheet: Path) -> list[dict]:
    """Every placed (non-power) symbol unit of the sheet hierarchy: ``_schematic_records``
    without the power symbols (``#``)."""
    return [r for r in _schematic_records(walk_sheet_tree(root_sheet), None) if not r["reference"].startswith("#")]


def _schematic_records(tree: Any, project: str | None = None, *, placed: list[dict[str, str]] | None = None) -> list[dict]:
    """Every placed symbol unit of the sheet tree, power symbols included, read from the raw
    schematics. ``_check_schematic`` walks the tree and reads these once for all its checks.

    kicad-cli silently keeps ONE symbol when two share a reference, so duplicates must be
    found here. The records come from ``sheet_tree.placed_instances`` (build ticket 68): one
    per symbol unit per sheet use reachable from the root, with KiCad's reference for that
    use (a sheet used twice has different references). An instance entry whose path no sheet
    use has (a stale one, left by a deleted or copied sheet) is not counted when the symbol has
    an entry at a reachable path; without one, the record falls back to the symbol's Reference
    property, while kicad-cli may use the stale entry instead. ``_check_schematic`` therefore
    also refuses such a symbol (``_stale_only_entries``) and compares each symbol's reference
    with kicad-cli's netlist (``_netlist_mismatches``). ``unit_count`` is the number of units
    of the symbol's embedded lib symbol (``None`` when the sheet embeds none); ``instance_paths``
    are all the paths of the symbol's ``(instances ...)`` entries, reachable or not;
    ``on_board`` is false for a symbol marked ``(on_board no)``, which kicad-cli's netlist
    leaves out. ``pins`` are the pin numbers of the record's unit in that embedded lib symbol,
    its own and the shared unit 0's (``_symbol_facts``), or ``None`` when no pin of the unit's
    own can be read (no embedded lib symbol, no body for the unit, or a body without pins).
    """
    facts = _symbol_facts(tree)
    out = []
    for rec in placed if placed is not None else placed_instances(tree, project):
        unit_count, instance_paths, on_board, pins_of = facts.get((rec["sheet"], rec["uuid"]), (None, [], True, {}))
        own = pins_of.get(rec["unit"], set())
        out.append(
            {
                "reference": rec["ref"],
                "unit": rec["unit"],
                "lib_id": rec["lib_id"],
                "uuid": rec["uuid"],
                "value": rec["value"],
                "footprint": rec["footprint"],
                "unit_count": unit_count,
                "instance_paths": instance_paths,
                "on_board": on_board,
                "pins": sorted(own | pins_of.get("0", set()), key=_natural_key) if own else None,
                "sheet": rec["sheet"],
                "path": rec["path"],
            }
        )
    return out


_LIB_UNIT = re.compile(r"_(\d+)_(\d+)$")  # a lib symbol's unit body: <name>_<unit>_<body style>


_SymbolFacts = tuple[int | None, list[str], bool, dict[str, set[str]]]


def _symbol_facts(tree: Any) -> dict[tuple[str, str], _SymbolFacts]:
    """``(sheet, symbol uuid) -> (unit count, instance paths, on board, pins by unit)`` of each
    symbol of the tree's sheets, read from the raw S-expression. The unit count is that of the
    symbol's embedded lib symbol, the ``(lib_symbols (symbol <lib_name or lib_id> (symbol
    "<name>_<unit>_<style>" ...)))`` entry of its own sheet (unit 0 holds what all units share;
    one unit when there is no other; ``None`` without the entry). Pins by unit maps each unit
    (``"0"`` for the shared one) to the ``(number ...)`` of the ``(pin ...)`` nodes in that
    entry's bodies of the unit, of every body style (a De Morgan body adds its numbers too, so
    a pin only it has is still demanded); empty without the entry. The instance paths are those of every
    ``(instances (project P (path ...)))`` entry, whatever the project. On board is false for
    ``(on_board no)``, the rule of ``placed_instances``' ``on_board_only``."""
    out: dict[tuple[str, str], _SymbolFacts] = {}
    for sheet in tree.files:
        root = parsed_sheet(tree, sheet)  # the walk's parse: each sheet is parsed once per call
        counts: dict[str, int] = {}
        bodies: dict[str, list[tuple[str, set[str]]]] = {}  # lib -> [(unit, pins)], one per body
        for table in root.find_children("lib_symbols"):
            for lib in table.find_children("symbol"):
                name = lib.get_string(0) or ""
                bodies[name] = [
                    (
                        m.group(1),
                        {
                            number[0].get_string(0) or ""
                            for pin in body.find_children("pin")
                            if (number := pin.find_children("number"))
                        },
                    )
                    for body in lib.find_children("symbol")
                    if (m := _LIB_UNIT.search(body.get_string(0) or ""))
                ]
                counts[name] = max({int(unit) for unit, _ in bodies[name]} - {0}, default=1)
        rel = tree.rel(sheet)
        for symbol in root.find_children("symbol"):
            names = symbol.find_children("lib_name") or symbol.find_children("lib_id")
            uuids = symbol.find_children("uuid")
            if uuids:
                key = (names[0].get_string(0) if names else "") or ""
                paths = [
                    entry.get_string(0) or ""
                    for instances in symbol.find_children("instances")
                    for proj in instances.find_children("project")
                    for entry in proj.find_children("path")
                ]
                on_board = not any(n.get_string(0) == "no" for n in symbol.find_children("on_board"))
                pins_of: dict[str, set[str]] = {}
                for unit, pins in bodies.get(key, []):
                    pins_of.setdefault(unit, set()).update(pins)
                out[(rel, uuids[0].get_string(0) or "")] = (counts.get(key), paths, on_board, pins_of)
    return out


_STALE_ONLY = "instance data does not match the sheet hierarchy; annotate in KiCad"


def _stale_only_entries(records: list[dict]) -> list[str]:
    """Each placed symbol (power symbols too) that has ``(instances ...)`` entries but none at
    the sheet use's path (build ticket 68, fix round 2). Its reference is then not defined by
    this hierarchy: ``placed_instances`` falls back to the Reference property, kicad-cli reads
    the stale or foreign entry, and the two can name different parts while the reference sets
    still agree (sonde xilinx: U1's unit 2 whose only entry says R5 became a second R5, its
    plan shorting R5.1 to VCC). KiCad 6 sheets keep no such entries (``symbol_instances``).
    Paths are compared by ``sheet_tree.path_key`` (build ticket 73), as kicad-cli reads them,
    not as strings; a path ``path_key`` rejects matches no use."""
    out = []
    for r in records:
        if not r["instance_paths"]:
            continue
        use_key = path_key(r["path"])
        if use_key is not None and use_key in {path_key(p) for p in r["instance_paths"]}:
            continue
        out.append(
            f"{r['reference']} uuid {r['uuid']} in {r['sheet']} (sheet use {r['path']}; "
            f"instance paths {', '.join(r['instance_paths'])})"
        )
    return out


def _netlist_mismatches(
    records: list[dict], raw: list[dict], nodes: set[tuple[str, str]], several_tops: bool = False
) -> list[str]:
    """Each placed on-board symbol whose reference is not the one kicad-cli's netlist gives the
    component that lists its uuid (build ticket 68, fix round 2). The netlist gives a component
    one sheet path (``/`` for the root, ``/<sheet>/`` below it) and lists in ``(tstamps ...)``
    the symbol uuids of the part's units on that sheet use only: a unit on another sheet (the
    jetson-agx-thor-baseboard demo's U30 and J1, vme-wren's IC14 over nine sheet uses) is not
    listed anywhere. Such a unit, unlisted while kicad-cli's component of its reference sits on
    another sheet use, is checked through the netlist's net nodes instead (build ticket 83):
    each of its pins (``pins``, unconnected ones included) must appear as a node (reference,
    pin). This proves that the netlist has a node for each of the unit's pin numbers under its
    reference, not which placed symbol gave it. No readable pin of the unit's own, or a node
    missing, refuses. Compared symbol by symbol, not as reference sets: a stale entry can
    rename one part to another existing one and leave both sets equal."""
    named: dict[tuple[str, str], str] = {}
    sheets_of: dict[str, set[str]] = {}
    for comp in raw:
        sheet = comp["sheet_tstamps"] or "/"
        sheet = sheet if sheet.endswith("/") else sheet + "/"
        sheets_of.setdefault(comp["reference"], set()).add(sheet)
        for uuid in comp["uuids"]:
            named[(sheet, uuid)] = comp["reference"]
    problems = []
    for rec in records:
        if rec["reference"].startswith("#") or not rec["on_board"]:
            continue
        ref = rec["reference"]
        sheet = "/".join(["", *rec["path"].split("/")[2:], ""])  # without the top-level sheet's uuid, as the netlist has it
        listed = named.get((sheet, rec["uuid"]))
        # several_tops: every top-level sheet is "/" in the netlist, so a unit on another one cannot be told by its sheet
        if listed is None and ref in sheets_of and (several_tops or sheets_of[ref] - {sheet}):
            # a unit on another sheet use than kicad-cli's component of its part
            where = (
                f"{ref} unit {rec['unit']} uuid {rec['uuid']} in {rec['sheet']}: "
                f"a unit on another sheet than kicad-cli's {ref}, and "
            )
            if rec["pins"] is None:
                problems.append(where + f"no pin of unit {rec['unit']} can be read from the sheet's embedded lib symbol")
                continue
            missing = [pin for pin in rec["pins"] if not pin_nodes(ref, pin) <= nodes]  # a stack [1-3] is listed number by number
            if missing:
                problems.append(where + f"kicad-cli's netlist has no node {ref} pin {', '.join(missing)}")
            continue
        if listed != ref:
            said = "does not list it" if listed is None else f"names it {listed}"
            problems.append(f"{ref} uuid {rec['uuid']} in {rec['sheet']}: kicad-cli's netlist {said}")
    return problems


def _duplicate_problems(records: list[dict]) -> list[str]:
    """A reference that names more than one part, with the rule that found it. The unit rule
    (build ticket 68): the units of one multi-unit symbol share a reference and are one part,
    whatever their lib ids (sonde xilinx's U1 units 1-4 carry four rescued lib ids). Two parts
    are: the same unit twice under one reference, or units whose Value, Footprint or embedded
    lib symbol's unit count differ (KiCad keeps those equal across the units of one part; a
    resistor annotated as a free unit of a 74LS125 repeats no unit, and kicad-cli's netlist
    then keeps the resistor and drops the gate package without an error). A unit count that
    cannot be read (no embedded lib symbol) fails closed: "unit count unreadable" (fix round 2).
    Power symbols (``#``) are not parts and are skipped."""
    by_ref: dict[str, list[dict]] = {}
    for rec in records:
        if not rec["reference"].startswith("#"):
            by_ref.setdefault(rec["reference"], []).append(rec)
    problems = []
    for ref in sorted(by_ref, key=_natural_key):
        recs = by_ref[ref]
        units = Counter(r["unit"] for r in recs)
        rules = [f"unit {u} placed {n} times" for u, n in sorted(units.items()) if n > 1]
        if len({r["value"] for r in recs}) > 1:
            rules.append("different values")
        if len({r["footprint"] for r in recs}) > 1:
            rules.append("different footprints")
        if len({r["unit_count"] for r in recs if r["unit_count"] is not None}) > 1:
            rules.append("different unit counts")
        if len(recs) > 1 and any(r["unit_count"] is None for r in recs):
            rules.append("unit count unreadable")
        if rules:
            where = " and ".join(
                f"{r['reference']} unit {r['unit']} value {r['value']!r} footprint {r['footprint']!r} "
                f"{r['lib_id']} ({_units_text(r['unit_count'])}) in {r['sheet']} uuid {r['uuid']}"
                for r in recs
            )
            problems.append(f"{ref} ({', '.join(rules)}): {where}")
    return problems


def _units_text(count: int | None) -> str:
    if count is None:
        return "unit count unknown"
    return "1 unit" if count == 1 else f"{count} units"


def _silent_position_flag(tree: Any) -> set[str]:
    """The references with a placed unit that does not state ``(in_pos_files yes|no)`` (issue 493), or whose units contradict
    each other (issue 672). KiCad's netlist reads an absent token as ``yes`` and follows one unit; files older than KiCad 10
    lack the token, so without an ``exclude_from_pos_files`` in the netlist (which the caller asks first) neither is a
    statement that the part belongs into the position files."""
    stated: dict[tuple[str, str], str] = {}
    for sheet in tree.files:
        for symbol in parsed_sheet(tree, sheet).find_children("symbol"):
            values = [n.get_string(0) for n in symbol.find_children("in_pos_files")]
            if values in (["yes"], ["no"]):
                stated |= {(tree.rel(sheet), u.get_string(0) or ""): values[0] for u in symbol.find_children("uuid")}
    by_ref: dict[str, set[str | None]] = {}
    for rec in placed_instances(tree):
        by_ref.setdefault(rec["ref"], set()).add(stated.get((rec["sheet"], rec["uuid"])))
    return {ref for ref, values in by_ref.items() if None in values or len(values) > 1}


def _shared_paths(raw: list[dict]) -> list[str]:
    """The netlist's parts whose footprint path is the same: it holds no top-level sheet's uuid, so sheets copied from one
    another can give one path to two parts."""
    found: dict[Any, list[str]] = {}
    for comp in raw:
        path = _sheet_link(comp)["path"]
        found.setdefault(path_key(path) or path, []).append(comp["reference"])
    return [f"{' and '.join(sorted(refs, key=_natural_key))} ({_sheet_link(next(c for c in raw if c['reference'] == refs[0]))['path']})"
            for refs in found.values() if len(refs) > 1]


def _check_schematic(
    sch_path: Path, netlist: Any, raw: list[dict], nodes: set[tuple[str, str]], parsed: dict[Path, Any] | None = None
) -> Any:
    """Fail closed (raise ``_Blocked``) on anything that would make a silently partial or
    ambiguous import: unannotated or duplicate references, missing sub-sheets, empty netlist.
    Returns the walked sheet tree, the further top-level sheets of the project joined to it
    (issue 840), so the caller does not walk (and parse) the sheets again."""
    refs = [c.reference for c in netlist.components]
    unannotated = sorted(r for r in refs if "?" in r)
    # this call's parsed sheets, shared by the question before the export, the annotation check and the walk
    memo: dict[Path, Any] = {} if parsed is None else parsed
    problems = list(gate._annotation_problems_in(sch_path, memo))
    if unannotated:
        problems.insert(0, f"unannotated reference(s): {', '.join(unannotated)}")
    if problems:
        raise _Blocked("schematic is not provably complete and annotated: " + "; ".join(problems))
    if not refs:
        raise _Blocked("the schematic exports no components: refusing an empty import")
    project = whole_sheets.read_project(walk_sheet_tree(sch_path, memo))
    if project.not_read:
        raise _Blocked(project.unread_reason)
    tree = project.tree  # the walk's own for a project with one root
    placed = placed_instances(tree)  # one pass over the sheets, shared with the disagreement check below
    records = _schematic_records(tree, placed=placed)  # read once: every check below works on these
    stale_only = _stale_only_entries(records)
    if stale_only:
        raise _Blocked(f"{_STALE_ONLY}: " + "; ".join(stale_only))
    dup_symbols = _duplicate_problems(records)
    if dup_symbols:
        raise _Blocked(
            "duplicate reference designators (a reference must name one symbol): " + "; ".join(dup_symbols)
        )
    counts = Counter(refs)
    dups = sorted((r for r, n in counts.items() if n > 1), key=_natural_key)
    if dups:
        parts = []
        for ref in dups:
            where = [
                f"{c['reference']} value {c['value']!r} sheet {c['sheet_names'] or '/'} uuid {c['tstamps']}"
                for c in raw
                if c["reference"] == ref
            ]
            parts.append(f"{ref}: " + " and ".join(where or [f"{counts[ref]} symbols"]))
        raise _Blocked("duplicate reference designators (a reference must name one symbol): " + "; ".join(parts))
    # The scan above reads each symbol's reference as placed_instances does. kicad-cli can read
    # another one (a symbol whose only instance entry is stale or another project's: its netlist
    # takes that entry's reference and silently drops a part). Not modelled; any disagreement
    # between the sheets' placed references and the netlist's refuses, by name (build ticket 68).
    disagreement = netlist_disagreement(tree, refs, records=placed)
    if disagreement:
        raise _Blocked("the sheets and kicad-cli's netlist disagree on the placed parts: " + "; ".join(disagreement))
    if not raw:  # an exporter that wrote no netlist file: nothing to compare symbol by symbol
        raise _Blocked("kicad-cli's netlist file could not be read: the parts cannot be matched symbol by symbol")
    if project.read and (shared := _shared_paths(raw)):
        raise _Blocked("two parts would get the same footprint path (the link to the symbol), so KiCad could not tell them "
                       "apart: " + "; ".join(shared))
    mismatches = _netlist_mismatches(records, raw, nodes, several_tops=bool(project.read))
    if mismatches:
        raise _Blocked("the sheets and kicad-cli's netlist name a symbol differently: " + "; ".join(mismatches))
    return tree


def _copper_items(root: Any, names: set[str]) -> list[tuple[Any, str]]:
    """``(node, net)`` of every top-level segment/arc/via/zone on one of ``names``, from raw nodes."""
    table = net_table(root)
    hits: list[tuple[Any, str]] = []
    # the board view reads copper only when asked (ticket 153); a full parse holds it among the children
    for n in root.copper_children() if hasattr(root, "copper_children") else root.children:
        if n.name not in ("segment", "arc", "via", "zone"):
            continue
        name = net_name(n, table)  # (net N), (net N "name") and (net "name"); an unknown form raises
        if not name:
            nn = n.find("net_name")
            name = str(nn.values[0]) if nn is not None and nn.values else ""
        if name in names:
            hits.append((n, name))
    return hits


def _item_text(n: Any, name: str) -> str:
    uuid = n.find("uuid")
    return f"{n.name} {uuid.values[0] if uuid is not None and uuid.values else '(no uuid)'} ({name})"


def _copper_on_nets(root: Any, names: set[str]) -> list[str]:
    """``kind uuid (net)`` of every top-level segment/arc/via/zone on one of ``names``, from raw nodes."""
    return [_item_text(n, name) for n, name in _copper_items(root, names)]


def _copper_stack(root: Any) -> list[str]:
    """``raw_geometry.copper_stack``, with a table that cannot be read by name as the reason of the refusal."""
    try:
        return raw_geometry.copper_stack(root)
    except raw_geometry.RawGeometryError as exc:
        raise _Blocked(str(exc)) from exc


def _islands(full: Any, items: list[tuple[Any, str]], pads: list[Any]) -> list[str]:
    """``_item_text`` of every item in ``items`` that ``_unlinked`` does not show linked to one of ``pads``."""
    return [_item_text(*items[i]) for i in _unlinked(full, items, pads)[0]]


def _zone_outline(z: Any) -> tuple[Any, str]:
    """``(polygon, "")`` of the zone's outline less its holes, arcs as polylines within ``_OUTLINE_SAG_MM`` of them,
    or ``(None, why)`` when it cannot be read as an area."""
    from shapely.geometry import Polygon

    contours = (z.outline, *z.holes)
    if any(raw_geometry.contour_extent(c) is None for c in contours):
        return None, "its outline has a collinear arc"
    rings = [courtyard_area.ring(c, _OUTLINE_SAG_MM) for c in contours]
    if any(len(r) < 3 for r in rings):
        return None, "its outline has fewer than 3 points"
    outline = Polygon(rings[0], rings[1:])
    return (outline, "") if outline.is_valid else (None, "its outline or a hole crosses or touches itself or another")


def _unlinked(full: Any, items: list[tuple[Any, str]], pads: list[Any]) -> tuple[list[int], list[str]]:
    """``(indices, unread)``: the items of ``items`` (one net's top-level copper) that no chain of
    touching copper links to one of ``pads`` (that net's ``PadGeometry``), from raw tokens, and one
    ``zone <uuid>: <why>`` for each zone of ``items`` whose copper was not read. With such a zone the
    listed items are not known to be unlinked: the chain may run through it.

    Items touch where an end point equals another's on a shared layer (1e-4 mm; a via is on every
    copper layer from its first to its last named layer), where a point lies in a zone's copper on
    that layer, or a pad covers it. A zone's copper is its stored ``filled_polygon`` rings (a fractured
    ring is repaired, not dropped), only with ``(fill yes)`` and clipped to its outline less its holes
    (issue 367), arcs included (issue 729); a zone without a fill or with an outline that is no area is
    not read. A zone filled on some of its layers but not on another is refused by name.
    shortcut: a track end on the middle of another track (a T) is not a link, so such a chain is
    listed as unlinked; read it as connected only when a case needs it.
    shortcut: only end points are tested against zones and pads; KiCad also links by shape collision
    (connectivity_algo.cpp), so a track crossing a zone with no end in it fails closed as unlinked.
    A ring that a second drill takes links here: the question is which net KiCad gives the copper, and KiCad joins a track
    that ends there (its fills keep off by themselves)."""
    from shapely.geometry import Point as SPoint
    from shapely.geometry import Polygon

    # By node: zones may share a uuid (issue 606). read_zones lists the board's own zones first, in file order.
    zones = {id(n): z for n, z in zip([c for c in full.children if c.name == "zone"], raw_geometry.read_zones(full), strict=False)}
    stack = _copper_stack(full)
    pads = [pad.whole() for pad in pads]
    unread: list[str] = []

    def span(layers: tuple[str, ...]) -> tuple[str, ...]:
        idx = [stack.index(lay) for lay in layers if lay in stack]
        return tuple(stack[min(idx): max(idx) + 1]) if len(idx) == len(layers) == 2 else ()

    def zone_shape(n: Any, z: Any) -> list[tuple[Any, str]]:
        """The zone's copper, as ``(polygon, layer)``: its stored ``filled_polygon`` rings, clipped to its
        outline (the first contour less the later ones, which KiCad reads as holes). Issue 367: KiCad
        connects only through the fill and only when the zone carries ``(fill yes)`` (its IsFilled), so
        an unfilled zone links nothing; the clip keeps a fill left over from a larger outline out.
        Empty, with the reason in ``unread``, for a zone without a fill or whose outline is no area. A fill that
        a scratch refill shows to be stale beyond ``verify_board.FILL_COMPARISON_TOLERANCE`` is refused before
        this runs (``_stale_fills``, issue 390). shortcut: that comparison checks polygon count, area, bounding
        box and centroid only, so a stale lobe below the tolerance can still anchor; compare the refilled rings
        when a case needs it."""
        def skip(why: str) -> list:
            unread.append(f"zone {z.uuid or '(no uuid)'}: {why}")
            return []

        fill = n.find("fill")
        if fill is None or not fill.values or str(fill.values[0]) != "yes":
            return skip("it has no (fill yes), so it holds no fill to read (refill it)")
        outline, why = _zone_outline(z)
        if outline is None:
            return skip(why)
        declared = set(raw_geometry.zone_copper_layers(z.layers, stack))
        got = []
        for f in n.find_all("filled_polygon"):
            pts = f.find("pts")
            ring = [(raw_geometry.num(xy.values[0], "fill"), raw_geometry.num(xy.values[1], "fill"))
                    for xy in (pts.find_all("xy") if pts is not None else [])]
            lay = str(f.find("layer").values[0]) if f.find("layer") is not None and f.find("layer").values else ""
            if len(ring) >= 3 and lay in declared:  # buffer(0) repairs KiCad's fractured ring (one ring with slits)
                got.append((Polygon(ring).buffer(0).intersection(outline), lay))
        missing = sorted(declared - {lay for _, lay in got})
        if got and missing:  # a cheap stale-fill signal (as in changed_copper): refused, not guessed
            raise _Blocked(f"zone {z.uuid or '(no uuid)'} has no stored fill on {missing}: refill it, "
                           "its copper there is unknown")
        if not got:
            return skip("it has no stored fill (refill it)")
        return got

    def pad_area(pad: Any, lay: str, centre: tuple[float, float]) -> Any:
        """Copper surely inside the pad on ``lay`` (a fill's thermal spokes reach its edge, not its
        centre), from ``copper_on(lay)`` as ``pad_covers`` reads it: the rect for a rect pad, the
        ellipse inscribed in its size for a circle, oval or roundrect, the centre for any other shape.
        Turned by ``raw_geometry.place``, the same rotation ``pad_covers`` inverts."""
        import math

        copper = pad.copper_on(lay)
        w, h = copper.extent_mm or (0.0, 0.0)
        if copper.shape == "rect":
            local = [(-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)]
        elif copper.shape in ("circle", "oval", "roundrect"):
            local = [(w / 2 * math.cos(t * math.pi / 32), h / 2 * math.sin(t * math.pi / 32)) for t in range(64)]
        else:
            return SPoint(centre)
        return Polygon([raw_geometry.place(centre, pad.angle_deg, p) for p in local])

    pts: list[list[tuple[tuple[float, float], tuple[str, ...]]]] = []
    polys: list[list[tuple[Any, str]]] = []
    for n, _ in items:
        what = _item_text(n, "")
        if n.name == "zone":
            z = zones.get(id(n))
            if z is None:
                raise _Blocked(f"{what}: the zone outline could not be read")
            polys.append(zone_shape(n, z))
            pts.append([])
            continue
        if n.name == "via":
            token = raw_geometry.child(n, "layers")
            layers = span(tuple(str(v) for v in token.values) if token is not None else ())
        else:
            one = raw_geometry.track_layer(n)
            layers = (one,) if one else ()
        keys = ("at",) if n.name == "via" else ("start", "end")
        got = []
        for k in keys:
            node = n.find(k)
            if node is None or len(node.values) < 2 or not layers:
                raise _Blocked(f"{what}: its ({k} ...) or layer cannot be read")
            got.append(((raw_geometry.num(node.values[0], what), raw_geometry.num(node.values[1], what)), layers))
        pts.append(got)
        polys.append([])
    parent = list(range(len(items)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    anchored: set[int] = set()
    index = raw_geometry.PadIndex(pads)
    by_key: dict[tuple[int, int], list[tuple[int, tuple[str, ...]]]] = {}
    for i, plist in enumerate(pts):
        for (x, y), layers in plist:
            for j, other in by_key.setdefault((round(x * 1e4), round(y * 1e4)), []):
                if set(layers) & set(other):
                    parent[find(i)] = find(j)
            by_key[(round(x * 1e4), round(y * 1e4))].append((i, layers))
            if any(raw_geometry.pads_cover(index, lay, (x, y)) is True for lay in layers):
                anchored.add(i)
    for i, shapes in enumerate(polys):
        for poly, lay in shapes:
            for j, plist in enumerate(pts):
                if any(lay in lays and poly.covers(SPoint(p)) for p, lays in plist):
                    parent[find(i)] = find(j)
            for pad in pads:
                try:
                    centre = raw_geometry.place(pad.at_mm, pad.angle_deg, pad.copper_on(lay).offset_mm)
                except raw_geometry.RawGeometryError:
                    continue  # no copper there, or not known
                if raw_geometry.pad_covers(pad, lay, centre) is True and poly.intersects(pad_area(pad, lay, centre)):
                    anchored.add(i)
    roots = {find(i) for i in anchored}
    return [i for i in range(len(items)) if find(i) not in roots], unread


def _net_uses(root: Any) -> tuple[set[str], dict[str, set[str]], bool]:
    """``(used, elsewhere, unreadable)`` from every ``(net ...)``, ``(net_name ...)``, ``(add_net ...)`` and
    ``(last_netname ...)`` (a length-tuning pattern's net) of the tree and the net table: every name the board declares or uses; per name the places that are
    neither a declaration, a footprint pad nor a top-level track, arc, via or zone (the confirm renames
    none of them there); and whether a ``(net ...)`` could not be read."""
    table = net_table(root)
    used: set[str] = set(table.values())
    elsewhere: dict[str, set[str]] = {}
    unreadable = False
    stack: list[tuple[Any, str]] = []
    for c in root.children:
        if c.is_atom or c.name == "net":
            continue
        if c.name == "footprint":
            stack += [(g, "" if g.name == "pad" else f"a footprint's {g.name}") for g in c.children if not g.is_atom]
        else:
            stack.append((c, "" if c.name in ("segment", "arc", "via", "zone") else c.name))
    while stack:
        node, place = stack.pop()
        name = ""
        if node.name == "net":
            try:
                name = net_node_name(node, table)
            except RawGeometryError:
                unreadable = True
        elif node.name in ("net_name", "add_net", "last_netname") and node.values:
            name = str(node.values[0])
        if name:
            used.add(name)
            if place:
                elsewhere.setdefault(name, set()).add(place)
        stack += [(child, place) for child in node.children if not child.is_atom]
    return used, elsewhere, unreadable


def _not_pure(old: str, new: str, moving: dict[str, set[str]], netlist_nets: set[str],
              uses: tuple[set[str], dict[str, set[str]], bool]) -> list[str]:
    """Why ``old -> new`` is no pure rename (issue 729); empty when it is one. ``moving`` holds every old net a
    pad leaves, with or without copper; the caller has refused a split."""
    used, elsewhere, unreadable = uses
    others = sorted(o for o, targets in moving.items() if o != old and new in targets)
    return [why for failed, why in (
        (new in used, f"the board already has {new}"),
        (bool(others), f"{', '.join(others)} moves to {new} too"),
        (old in netlist_nets, f"the netlist still has {old}"),
        (old in elsewhere, f"{old} is also used by {', '.join(sorted(elsewhere.get(old, ())))}"),
        (unreadable, "a (net ...) of the board cannot be read"),
    ) if failed]


def _copper_entry(zones: dict[int, Any], n: Any, old: str, new: str, why: str) -> dict:
    """One item of ``renamed_copper_not_shown_linked``: kind, uuid, layers and place from the raw tokens
    (a zone's place is the box around its outline, arcs included)."""
    out: dict[str, Any] = {"kind": n.name, "uuid": raw_geometry.direct_uuid(n)}
    if n.name == "zone":
        z = zones[id(n)]
        out["layers"] = list(z.layers)
        pts = raw_geometry.contour_extent(z.outline) or list(z.outline.corners())
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        out["box"] = [round(v, 6) for v in (min(xs), min(ys), max(xs), max(ys))]
    else:
        out["layers"] = ([str(v) for v in raw_geometry.child(n, "layers").values] if n.name == "via"
                         else [raw_geometry.track_layer(n)])
        for key in ("at",) if n.name == "via" else ("start", "mid", "end"):
            node = raw_geometry.child(n, key)
            if node is not None:
                out[key] = [raw_geometry.num(v, n.name) for v in node.values[:2]]
    return {**out, "board_net": old, "new_net": new, "why": why}


def _refill_board(path: Path) -> None:
    """Refill the SCRATCH copy ``path`` with kicad-cli under its timeout (a seam tests stub)."""
    gate.kicad_refill_in_place(path, compare_only=True)


def _stale_fills(pcb_path: Path, uuids: set[str]) -> None:
    """Refuse when a zone in ``uuids`` (the zones the island check anchors through) has a stored fill
    that a fresh refill of a scratch copy does not match, or the refill cannot run (issue 390). One
    kicad-cli refill per proposal, and none when the renamed copper holds no zone."""
    if not uuids:
        return
    report = gate.stored_fill_report(pcb_path)
    summary = gate.stored_fill_comparison(pcb_path, report, _refill_board)
    bad = [f"zone {z['uuid']} ({z['comparison']}: {'; '.join(z['differences']) or summary['reason']})"
           for z in report.get("zones", [])
           if z.get("uuid") in uuids and z.get("comparison") in ("stale", "not_compared")]
    bad += [f"zone {u} (no zone of the comparison)" for u in sorted(uuids - {z.get("uuid") for z in report.get("zones", [])})]
    if bad or summary["status"] == "not_compared":
        raise _Blocked("the island check reads the stored zone fill, which a refill did not confirm: "
                       + ("; ".join(bad) or str(summary["reason"])) + f". First {gate.fill_repair(report.get('zones', []))}")


def _pads_not_in_netlist(pads: dict[tuple[str, str], set[str]], pin_net: dict[tuple[str, str], str], refs: set[str]) -> list[dict]:
    """Every pad of a footprint with a symbol that holds a net although the netlist gives its number none (issue 897,
    B5): the import leaves the net on it, so it is named. KiCad's update would clear it."""
    return [{"reference": ref, "pad": pad, "board_net": net}
            for (ref, pad), board_nets in sorted(pads.items(), key=lambda kv: (_natural_key(kv[0][0]), kv[0][1]))
            if ref in refs and (ref, pad) not in pin_net
            for net in sorted(board_nets - {""})]


def _net_class_changes(
    pcb_path: Path, pads: dict[tuple[str, str], set[str]], pin_net: dict[tuple[str, str], str], present: set[str],
    netlist_nets: set[str],
) -> tuple[list[dict], dict | None]:
    """``(changes, rules_file_not_checked)`` for the nets the import renames (issue 897, B1), compared as the edit
    tools compare them (``sheet_rename``). A net is judged under a new name when its old name is gone (from the
    netlist, or from all its pads) or the new name is one the board does not have yet; a pin that moves to another
    net that stays is rewiring, listed in renetted. Both classes come from the project file, which is what the
    board's DRC reads (the netlist states no class for an old name). A class that cannot be resolved blocks."""
    from boardproof import sheet_rename

    on_board = set().union(*pads.values()) - {""}
    targets: dict[str, set[str]] = {}
    for (ref, pad), board_nets in pads.items():
        for old in board_nets - {""}:
            new = pin_net.get((ref, pad)) if ref in present else None
            targets.setdefault(old, set()).add(old if new is None else new)
    moved = {}
    for old, news in targets.items():
        judged = {n for n in news - {old} if old not in netlist_nets or old not in news or n not in on_board}
        if judged:
            moved[old] = next(iter(judged)) if len(judged) == 1 else sheet_rename._Split(judged)
    if not moved:
        return [], None
    pro = pcb_path.with_suffix(".kicad_pro")
    try:
        data = board_rules._read_project(pro) if pro.is_file() else {}
        settings = data.get("net_settings") or {}
        if any(c.get("nets") for c in settings.get("classes") or []):
            raise _Blocked(f"a net class of {pro.name} lists its nets itself (an old project form), which is not judged here; "
                           "open and save the project in KiCad first")
        before = sheet_rename._Nets({old: frozenset() for old in moved})
        before.classes = {old: board_rules._effective_netclass(data, old) for old in moved}
        after = sheet_rename._Nets()
        after.classes = {new: board_rules._effective_netclass(data, new)
                         for t in moved.values() for new in ([t] if isinstance(t, str) else t)}
        changes = sheet_rename._class_changes(moved, before, after, data, data)
        for change in changes:
            for side, name in (("old", change["net"]), ("new", change["new_name"])):
                change[f"{side}_clearance"] = board_rules._net_value(data, name, "clearance")[0]
        dru_file = pcb_path.with_suffix(".kicad_dru")
        dru_text = dru_file.read_text(encoding="utf-8", errors="replace") if dru_file.is_file() else ""
    except _Blocked:
        raise
    except Exception as exc:  # noqa: BLE001 - unknown is never read as "no class lost"
        raise _Blocked(f"nets are renamed and whether they keep their net class cannot be told, nothing was planned: {exc}") from exc
    return changes, sheet_rename._condition_warning(dru_text, dru_file.name)


def _class_refusal(changes: list[dict]) -> str:
    named = "; ".join(f"{c['net']} -> {c['new_name']}: class {c['old_class']} (clearance {c['old_clearance']}) -> "
                      f"{c['new_class']} (clearance {c['new_clearance']})" for c in changes[:5])
    return (f"{len(changes)} net(s) would not keep their net class: {named}. Change the net class rules in KiCad's board "
            "setup first, or repeat with allow_orphaned_net_rules true to import anyway; nothing was written")


def _first_lines(plan: dict) -> str:
    """Issue 928: what the note of a proposal or a confirm begins with."""
    text = ""
    if plan.get("zones_to_refill"):
        text += (f"REFILL THE ZONES: pads change their net and the import keeps the stored fill, so the fill of the "
                 f"{len(plan['zones_to_refill'])} zone(s) in zones_to_refill is out of date; " + gate.REPAIR_BY_TOOL
                 + " on the new revision (where it refuses, refill and save in KiCad). ")
    if plan.get("pads_held"):
        named = ", ".join(f"{h['reference']}.{h['pad']} ({h['board_net']}, schematic {h['schematic_net']})" for h in plan["pads_held"][:5])
        text += (f"NOT AS THE SCHEMATIC: {len(plan['pads_held'])} pad(s) keep their old net: {named}; pads_held says why "
                 "and what to delete. ")
    return text


def _issue_lists(plan: dict) -> dict:
    """``pads_not_in_netlist``, ``net_class_changes``, ``net_rules_not_checked`` (issue 897): in full, absent when empty."""
    out: dict[str, Any] = {}
    if plan.get("pads_held"):
        out.update(output_detail.listing("pads_held", plan["pads_held"], True))
    if plan.get("zones_to_refill"):
        out.update(output_detail.listing("zones_to_refill", plan["zones_to_refill"], True))
    if plan.get("pads_not_in_netlist"):
        out.update(output_detail.listing("pads_not_in_netlist", plan["pads_not_in_netlist"], True))
    if plan.get("net_class_changes"):  # the keys of the edit tools
        out.update(net_class_changes=plan["net_class_changes"], net_class_change_count=len(plan["net_class_changes"]))
    if plan.get("net_rules_not_checked"):
        out["net_rules_not_checked"] = plan["net_rules_not_checked"]
    return out


_DIFFERENCES_SHOWN = 10


def _difference_listing(plan: dict, detail: bool) -> dict:
    """The fields that differ and are not written without ``update_fields`` (issue 897, B4), 10 rows and the count."""
    rows = plan.get("field_differences")
    if not rows:
        return {}
    return {"field_differences": rows if detail else rows[:_DIFFERENCES_SHOWN], "field_differences_count": len(rows),
            "field_differences_note": "these values and fields of footprints on the board differ from the schematic and are "
                                      "not written; repeat with update_fields=true to write them"
                                      + (" (not the variant_held rows: those parts may carry a variant and are never written)"
                                         if any(r.get("variant_held") for r in rows) else "")}


def _not_written_fields(root: Any, plan: dict) -> list[dict]:
    """Of every footprint with a symbol; a row of a part that may carry a variant, which the import never writes, says so."""
    held = set(plan.get("variant_held", ()))
    rows = _field_changes(root, plan, _field_targets(plan, True) | held, False)
    return [{**row, "variant_held": True} if row["reference"] in held else row for row in rows]


_OWN_SETTINGS = ("clearance", "solder_mask_margin", "solder_paste_margin", "solder_paste_margin_ratio", "solder_paste_ratio",
                 "zone_connect", "thermal_width", "thermal_gap", "thermal_bridge_width", "thermal_bridge_angle")


def _own_values(fp: Any) -> tuple[dict[str, str], list[tuple[str, dict[str, str]]], Counter]:
    """``(footprint overrides, [(pad number, overrides) per pad], user texts)`` of a footprint or its library file."""
    own: dict[str, str] = {}
    pads: list[tuple[str, dict[str, str]]] = []
    texts: Counter = Counter()

    def values(node: Any) -> dict[str, str]:
        return {c.name: " ".join(str(v) for v in c.values) for c in node.children if not c.is_atom and c.name in _OWN_SETTINGS}

    own.update(values(fp))
    for c in fp.children:
        if c.is_atom:
            continue
        if c.name == "pad" and c.values:
            pads.append((str(c.values[0]), values(c)))
        elif c.name == "fp_text" and len(c.values) > 1 and str(c.values[0]) == "user":
            texts[str(c.values[1])] += 1
        elif c.name == "fp_text_box" and c.values:
            texts[str(c.values[0])] += 1
    return own, pads, texts


def _lost_in_swap(ref: str, fp: Any, lib: Any) -> list[dict]:
    """What the old footprint has of its own that the library footprint is not shown to bring (issue 897, item 6).
    Pads are told apart by number only, so a pad override counts as brought only when every library pad of that
    number has the same value."""
    old_own, old_pads, old_texts = _own_values(fp)
    new_own, new_pads, new_texts = _own_values(lib)
    lost = [{"reference": ref, "item": key, "board": value, "library": new_own.get(key)}
            for key, value in old_own.items() if new_own.get(key) != value]
    for number, overrides in old_pads:
        for key, value in overrides.items():
            brought = [new.get(key) for n, new in new_pads if n == number]
            if not brought or any(v != value for v in brought):
                lost.append({"reference": ref, "item": f"pad {number} {key}", "board": value,
                             "library": next((v for v in brought if v != value), None)})
    lost += [{"reference": ref, "item": f"text {text!r}", "board": text, "library": None}
             for text in (old_texts - new_texts).elements()]
    return lost


# Issue 928: the tools that remove copper, named by the refusals.
_DELETE_COPPER = (
    "delete tracks with propose_track_window_clear and vias with propose_via_edits (action remove), each applied with "
    "confirm_track_edit (routing toolset); an arc, and a track with a solder mask opening, has no tool here: delete it in KiCad"
)
_DELETE_ZONE = "a zone has no delete tool here: delete it or change its net in KiCad"


def _old_nets(
    pads: dict[tuple[str, str], set[str]], pin_net: dict[tuple[str, str], str], present: set[str]
) -> tuple[dict[str, set[str]], set[str]]:
    """``(moving, goes_on)``: every old net a pad leaves with the names its pads get, and of those the nets that go on
    (issue 928): at least one pad on the board keeps it and the netlist says so."""
    targets: dict[str, set[str]] = {}
    keeps: set[str] = set()
    for (ref, pad), board_nets in pads.items():
        for old in board_nets - {""}:
            new = pin_net.get((ref, pad)) if ref in present else None
            targets.setdefault(old, set()).add(old if new is None else new)
            if new == old:
                keeps.add(old)
    moving = {old: t for old, t in targets.items() if t != {old}}
    return moving, keeps & set(moving)


def _net_map(
    pcb_path: Path, pads: dict[tuple[str, str], set[str]], pin_net: dict[tuple[str, str], str], present: set[str],
    renetted: list[dict], netlist_nets: set[str],
    removed: set[str], swapped: set[str],
) -> tuple[dict[str, str], set[str], list[dict]]:
    """The old -> new net map of the board's copper, built from the pads (KiCad's ``m_oldToNewNets``,
    GitHub issue 347), as ``(net_map, leaving, not_linked)``: ``net_map`` holds every old net with top-level
    copper whose pads all move to one new net and that does not go on (``_old_nets``); ``leaving`` every old net none of whose pads keeps it;
    ``not_linked`` the copper that takes a new name and that ``_unlinked`` does not show linked to a pad (issue 729),
    judged without the items in ``removed`` (uuids) and the pads of the ``swapped`` references; the refusals are judged
    on the board as it is.

    A net that goes on keeps its name and its copper; only its leaving pads get their new net (issue 928,
    ``_held_pads`` judges what touches them).

    Refused (``_Blocked``) for an old net with copper: a split in which no pad stays, a merge (two renamed old
    nets go to one new net; an old net may join a net the board already has, as KiCad's update does), a swap
    (pads move both ways between nets, or onto the name of a net whose copper is renamed away) and, unless the
    rename is pure (``_not_pure``), copper that is not shown linked to a pad of the old net."""
    moving, goes_on = _old_nets(pads, pin_net, present)
    leaving = {old for old, t in moving.items() if old not in t}
    if not moving:
        return {}, leaving, []
    full = _parse(pcb_path)
    items = _copper_items(full, set(moving))
    if not items:
        return {}, leaving, []
    with_copper = sorted({name for _, name in items})

    def pads_of(old: str) -> str:
        return ", ".join(f"{r['reference']}.{r['pad']}" for r in renetted if r["board_net"] == old)

    problems = [
        f"split: {old} (pads {pads_of(old)}) -> {', '.join(sorted(moving[old]))}, and no pad stays on {old}, so its copper "
        "belongs to nobody"
        for old in with_copper if old not in goes_on and len(moving[old]) > 1
    ]
    net_map = {old: next(iter(moving[old])) for old in with_copper if old not in goes_on and len(moving[old]) == 1}
    sources: dict[str, list[str]] = {}
    for old, new in net_map.items():
        sources.setdefault(new, []).append(old)
    problems += [f"merge: {', '.join(olds)} -> {new}" for new, olds in sorted(sources.items()) if len(olds) > 1]
    copper_of = {old: "; ".join(_item_text(n, nm) for n, nm in items if nm == old) for old in with_copper}
    problems += [  # a swap or chain: the new net's own pads move away, so the copper would follow the wrong pads
        f"swap: {old} (pads {pads_of(old)}; {copper_of[old]}) -> {new} while {new} -> {', '.join(sorted(moving[new]))}"
        for old, new in sorted(net_map.items()) if new in moving and new not in goes_on
    ]
    reach: dict[str, set[str]] = {}
    for old in moving:
        reached: set[str] = set()
        front = [old]
        while front:
            here = front.pop()
            for name in moving.get(here, set()) - {here} - reached:  # a net that goes on keeping a pad is no move
                reached.add(name)
                front.append(name)
        reach[old] = reached
    circles = {frozenset(n for n in reach[old] | {old} if n == old or old in reach.get(n, set())) for old in moving}
    for circle in sorted(sorted(c) for c in circles if len(c) > 1 and c & set(with_copper)):
        problems.append(f"swap: pads move both ways between {circle[0]} (pads {pads_of(circle[0])}) and {', '.join(circle[1:])}")
    problems += [f"swap: a pad of {old} gets the name {new}, whose copper moves to {net_map[new]}"
                 for old in sorted(goes_on & set(with_copper)) for new in sorted(moving[old] - {old}) if new in net_map]
    if problems:
        raise _Blocked(
            "renetting existing pads would move copper of one net to several nets or several nets onto one: "
            + "; ".join(problems) + ". Not applied. To go on, remove the copper of the nets named here (" + _DELETE_COPPER
            + "; " + _DELETE_ZONE + ") and run propose_schematic_import again"
        )
    if not net_map:
        return {}, leaving, []
    _stale_fills(pcb_path, {gate._zone_uuid(n) for n, nm in items if n.name == "zone" and nm in net_map})
    geo = raw_geometry.read_footprints(full)
    uses = _net_uses(full)
    zones = {id(n): z for n, z in zip([c for c in full.children if c.name == "zone"], raw_geometry.read_zones(full), strict=False)}
    not_linked: list[dict] = []
    islands: list[str] = []
    unjudged: list[str] = []
    for old in sorted(net_map):
        new = net_map[old]
        old_pads = [p for fp in geo for p in fp.pads if old in pads.get((fp.reference, p.number), set())]
        own = [(n, nm) for n, nm in items if nm == old]
        found, unread = _unlinked(full, own, old_pads)
        why_not = _not_pure(old, new, moving, netlist_nets, uses) if found else []
        if not why_not:
            kept = [(n, nm) for n, nm in own if raw_geometry.direct_uuid(n) not in removed]
            kept_pads = [p for fp in geo if fp.reference not in swapped for p in fp.pads
                         if old in pads.get((fp.reference, p.number), set())]
            left, left_unread = _unlinked(full, kept, kept_pads) if removed or swapped else (found, unread)
            was = {id(own[i][0]) for i in found}
            for i in left:
                n = kept[i][0]
                if left_unread:
                    why = f"not judged, a zone of the net was not read: {'; '.join(left_unread)}"
                elif id(n) in was:
                    why = f"no chain this check reads links it to a pad of {old}"
                else:
                    why = f"linked to a pad of {old} only through copper or a pad that is removed or replaced"
                not_linked.append(_copper_entry(zones, n, old, new, why))
            continue
        zones_text = "; ".join(unread)
        text = (f"{old} -> {new} (pads {pads_of(old)}; no pure rename: {', '.join(why_not)}): "
                + "; ".join(_item_text(*own[i]) for i in found))
        if unread:
            unjudged.append(f"{text}. Not read: {zones_text}")
        else:
            islands.append(text)
    problems = []
    if islands:
        problems.append("renetting existing pads would leave copper on the old net that touches none of its pads: "
                        + " | ".join(islands) + ". Remove that copper (" + _DELETE_COPPER + ") or connect it with add_traces, "
                        "then run propose_schematic_import again; an island is not guessed")
    if unjudged:
        problems.append("renetting existing pads cannot be judged: a zone was not read, so this copper is not shown "
                        "linked to a pad of its old net: " + " | ".join(unjudged) + ". Refill the zones (propose_zone_refill, "
                        "confirm_zone_refill), then run propose_schematic_import again")
    if problems:
        raise _Blocked(". ".join(problems))
    return net_map, leaving, not_linked


def _held_pads(
    pcb_path: Path, renetted: list[dict], pads: dict[tuple[str, str], set[str]], pin_net: dict[tuple[str, str], str],
    present: set[str], net_map: dict[str, str], swaps: list[dict], removed: set[str],
) -> list[dict]:
    """Issue 928: the leaving pads of a net that goes on that the import does not renet, each with why. A top-level
    track, arc or via that touches such a pad (raw pad and track geometry), or is not proven clear of it, while its
    net after the import is not the pad's new net would be a short: it is listed and the pad keeps its net. So does a
    pad whose geometry is not read, and one of a net that something else than pads, tracks, vias and zones names.
    A pad of a swapped footprint cannot be kept on its net (``_Blocked``). Zone fill is not judged: it is refilled."""
    goes_on = _old_nets(pads, pin_net, present)[1]
    leaving = [{**r, "board_net": min(olds)} for r in renetted
               if (olds := pads[(r["reference"], str(r["pad"]))] & goes_on)]
    if not leaving:
        return []
    root = _parse(pcb_path)
    refs = {r["reference"] for r in leaving}
    swapped_refs = {w["reference"] for w in swaps}
    trees = [root, _swapped_copy(root, swaps)] if refs & swapped_refs else [root]
    geometry = [(f.reference, p) for tree in trees for f in raw_geometry.read_footprints(tree, refs) for p in f.pads]
    layers = [n for n, _ in raw_geometry.board_copper_layers(root) or ()]
    table = net_table(root)
    elsewhere = _net_uses(root)[1]
    copper = [(n, net_name(n, table)) for n in root.children
              if not n.is_atom and n.name in _COPPER_ITEMS and raw_geometry.direct_uuid(n) not in removed]
    held: list[dict] = []
    for r in leaving:
        ref, number, new = r["reference"], str(r["pad"]), r["schematic_net"]
        mine = [p for f, p in geometry if f == ref and p.number == number]
        why = []
        if not mine:
            why.append("the geometry of the pad is not read")
        others = sorted(u for u in elsewhere.get(r["board_net"], ()) if not u.endswith("zone"))
        if others:
            why.append(f"{r['board_net']} is also used by {', '.join(others)}, whose contact with the pad is not judged")
        items = []
        for node, net in copper:
            if net_map.get(net, net) == new:
                continue
            found = [_touches(node, p, layers) for p in mine if p.carries_copper]
            if any(t is not False for t in found):
                entry: dict[str, Any] = {"kind": node.name, "uuid": raw_geometry.direct_uuid(node), "net": net,
                                         "layers": [str(v) for tag in ("layer", "layers")
                                                    if (token := raw_geometry.child(node, tag)) is not None for v in token.values],
                                         "touches": True if True in found else None}
                for key in ("at",) if node.name == "via" else ("start", "mid", "end"):
                    point = raw_geometry.child(node, key)
                    if point is not None:
                        entry[key] = [raw_geometry.num(v, node.name) for v in point.values[:2]]
                items.append(entry)
        if items:
            why.append(f"copper touches the pad, or is not proven clear of it (touches null), and would short to {new}: "
                       f"{_DELETE_COPPER}; then run propose_schematic_import again")
        if not why:
            continue
        if len(pads[(ref, number)]) > 1:
            raise _Blocked(f"{ref} pad {number} cannot keep its nets, its pads of that number are on several "
                           f"({', '.join(sorted(pads[(ref, number)]))}): " + "; ".join(why))
        if ref in swapped_refs:
            raise _Blocked(f"{ref} pad {number} cannot keep {r['board_net']} while its footprint is swapped: " + "; ".join(why))
        held.append({"reference": ref, "pad": number, "board_net": r["board_net"], "schematic_net": new,
                     "why": "; ".join(why), "items": items})
    return held


def _copper_zones(root: Any) -> list[str]:
    """The uuid of every zone that pours copper (no rule area), on the board and in its footprints."""
    zones = [n for n in root.children if not n.is_atom and n.name == "zone"]
    zones += [z for fp in root.children if not fp.is_atom and fp.name == "footprint"
              for z in fp.children if not z.is_atom and z.name == "zone"]
    return [raw_geometry.direct_uuid(z) or "(no uuid)" for z in zones if raw_geometry.child(z, "keepout") is None]


def _net_number(node: Any) -> int | None:
    """The first value of a raw ``(net ...)`` node as an int, or None when it is not one."""
    if not node.values or not isinstance(node.values[0], int):
        return None  # a quoted name that looks like a number is a name, not a number
    return node.values[0]


def _stale_net_evidence(
    pcb_path: Path, stale: Sequence[str], movable: set[str] = frozenset()  # type: ignore[assignment]
) -> tuple[dict[str, int], dict[str, list[str]]]:
    """Which of the net names ``stale`` (declared on the board, absent from the netlist) may be
    removed. ``(removable {name: number}, blocked {name: reasons})``.

    GitHub issue 69. The evidence is a fresh full parse of the raw board (never a ``kicad_tools``
    convenience property, never the partial view): a net is removable only when it is declared
    exactly once with a readable number, no other declaration shares the number, and nowhere in the
    tree (pads, segments, arcs, vias, zones, footprint-embedded zones) does a ``(net ...)`` node, a
    ``(net_name ...)`` or an ``(add_net ...)`` refer to it by number or by name. A ``(net ...)``
    reference whose number cannot be read could refer to any net, so it blocks every stale net.
    Anything not shown to be unused is blocked, so the refusal stays. For a name in ``movable``
    (issue 347: the confirm moves its pads and top-level copper to the new net) those uses do not count."""
    root = _parse(pcb_path)
    table = net_table(root)
    declared: list[tuple[int | None, str]] = []
    table_nodes = [n for n in root.children if n.name == "net"]
    for n in table_nodes:
        if len(n.values) > 1:
            declared.append((_net_number(n), str(n.values[1])))
    wanted = set(stale)
    numbers = {name: [num for num, nm in declared if nm == name] for name in wanted}
    blocked: dict[str, list[str]] = {name: [] for name in wanted}
    uses: dict[str, list[str]] = {name: [] for name in wanted}
    unreadable: list[str] = []
    by_number: dict[int, list[str]] = {}
    for num, nm in declared:
        if num is not None:
            by_number.setdefault(num, []).append(nm)
    skip = {id(n) for n in table_nodes}
    same_name: set[int] = set()
    stack = [(c, c.name) for c in root.children if id(c) not in skip]
    while stack:
        node, owner = stack.pop()
        if node.name == "pad":
            owner = "pad"
        if node.name == "zone" and node.find("net") is not None:
            try:
                own = net_node_name(node.find("net"), table)
            except RawGeometryError:
                own = None
            if own in movable:  # its (net_name ...) moves with it only when its (net ...) names the same net
                same_name.update(id(c) for c in node.children if not c.is_atom and c.name == "net_name" and c.values and str(c.values[0]) == own)
        if node.name == "net":
            num = _net_number(node)
            try:
                name = net_node_name(node, table)  # (net "name"), (net N "name"), (net N); "" is no net
            except RawGeometryError:
                name = None
            if num is None and name is None:
                unreadable.append(f"{owner} (net {' '.join(str(v) for v in node.values)})")
            else:
                for nm in wanted:
                    if nm in movable and owner in ("pad", "segment", "arc", "via", "zone"):
                        continue
                    if name == nm or (num is not None and num in numbers[nm]):
                        uses[nm].append(owner)
        elif node.name in ("net_name", "add_net") and node.values and str(node.values[0]) in wanted:
            if id(node) in same_name:
                continue
            uses[str(node.values[0])].append(f"{owner} ({node.name})")
        for child in node.children:
            if not child.is_atom:
                stack.append((child, owner))
    for name in sorted(wanted):
        nums = numbers[name]
        if not nums and not declared and name in movable and not uses[name] and not unreadable:
            continue  # issue 347: no table to remove it from; its pads and copper move to the new net
        if not nums:
            blocked[name].append(
                "its declaration could not be read" if declared else "the board has no net declarations (KiCad 10 files, version 20260206 and later, write none)"
            )
        elif len(nums) > 1:
            blocked[name].append(f"it is declared {len(nums)} times")
        elif nums[0] is None:
            blocked[name].append("its net number is not a number")
        elif len(by_number.get(nums[0], [])) > 1:
            blocked[name].append(f"its net number {nums[0]} is shared with another declaration")
        if uses[name]:
            kinds = sorted(set(uses[name]))
            blocked[name].append(f"{len(uses[name])} use(s): {', '.join(kinds[:5])}")
        if unreadable:
            blocked[name].append(f"a (net ...) reference could not be read ({unreadable[0]})")
    removable = {n: numbers[n][0] for n in sorted(wanted) if not blocked[n] and numbers[n]}
    return removable, {n: r for n, r in blocked.items() if r}


def _check_net_reconciliation(
    pin_net: dict[tuple[str, str], str],
    pads: dict[tuple[str, str], set[str]],
    present: set[str],
    blocked_stale: dict[str, list[str]],
) -> None:
    """Raise ``_Blocked`` for a stale net this version cannot remove (renamed copper: ``_net_map``).

    ``blocked_stale`` holds the declared nets absent from the netlist that are NOT shown to be
    unused (GitHub issue 69); the unused ones are removed by the confirm instead."""
    if blocked_stale:
        moves = []
        for old in sorted(blocked_stale):
            targets = sorted(
                {
                    pin_net[(ref, pad)]
                    for (ref, pad), board_nets in pads.items()
                    if old in board_nets and ref in present and (ref, pad) in pin_net
                }
            )
            moves.append(f"{old} -> {', '.join(targets) if targets else '(removed)'}")
        raise _Blocked(
            "net renamed or removed in the schematic: reconcile the net table (not supported in this version): "
            + "; ".join(moves)
            + ". Not removed as an orphan because "
            + "; ".join(f"{old}: {'; '.join(blocked_stale[old])}" for old in sorted(blocked_stale))
            + f". Remove what uses the net ({_DELETE_COPPER}; {_DELETE_ZONE}), then run propose_schematic_import again"
        )


def _plan(*args: Any, **kwargs: Any) -> dict:
    """``_plan_board`` with a net the board states in a form this reader does not know turned into
    ``_Blocked`` (ticket 224): unknown is never read as an empty or a guessed net name."""
    try:
        return _plan_board(*args, **kwargs)
    except RawGeometryError as exc:
        raise _Blocked(f"the net names on the board cannot be read, nothing was planned: {exc}") from exc


def _plan_board(
    pcb_path: Path,
    sch_path: Path,
    staging_origin: tuple[float, float] | None,
    columns: int,
    spacing: float,
    footprint_dirs: Sequence[str | Path] | None,
    netlist_exporter: NetlistExporter | None,
    *,
    replace_footprints: bool = False,
    replace_locked: bool = False,
    remove_conflicting_copper: bool = False,
    align: str = "origin",
    parsed: dict[Path, Any] | None = None,
) -> dict:
    parsed = {} if parsed is None else parsed  # this call's parsed sheets
    netlist, raw, nodes = _load_netlist(sch_path, netlist_exporter, parsed)
    tree = _check_schematic(sch_path, netlist, raw, nodes, parsed)
    root = read_board_view(pcb_path)  # footprints, outline, net and layer table; copper only if asked (ticket 153)
    _copper_stack(root)  # the side of a footprint (for its new fields) and the copper at its pads are read by layer name
    facts = _footprint_facts(root)
    present = set(facts) - {""}
    resolver = Resolver(pcb_path.parent, footprint_dirs)

    components = {c.reference: c for c in netlist.components}
    meta = {c["reference"]: c for c in raw}
    new_refs = [r for r in components if r not in present]
    occupied = [f["at"] for f in facts.values() if f["at"] is not None]
    extents: dict[str, _Box] = {}
    resolved = {r: resolver.resolve(components[r].footprint) for r in new_refs}
    unsupported: list[str] = []
    for ref, (f, _source, _reason) in sorted(resolved.items(), key=lambda kv: _natural_key(kv[0])):
        if f is None:
            continue
        try:
            library = write_layer.load(f)
            if bad := footprint_page_form.unproven(library):  # issue 939
                unsupported.append(f"{ref} ({components[ref].footprint}): {', '.join(bad)}")
                continue
            box = _extent(library)
        except (ValueError, footprint_courtyard.UnmeasuredPads) as exc:
            raise _Blocked(f"{ref}: the size of {components[ref].footprint} cannot be read, so it cannot be staged clear of "
                           f"the other parts, nothing was planned: {exc}") from exc
        if box is not None:
            extents[ref] = box
    if unsupported:
        raise _Blocked("a new part's library footprint holds an item whose form on a board is not proven, nothing was planned "
                       "(take the item out of the library footprint, or add the part in KiCad): " + "; ".join(unsupported))
    try:
        outline, outline_problems = _staging_outline(root)
    except RawGeometryError as exc:
        if staging_origin is None:
            raise _Blocked(f"the board outline cannot be read, so nothing can be staged beside it: {exc}; "
                           "give staging_origin, nothing was planned") from exc
        outline, outline_problems = None, []  # a declared origin does not use the outline
    positions, staging = _stage(new_refs, outline, staging_origin, columns, spacing, occupied, extents,
                                # the view drops the graphics of a footprint without an edge, so courtyards are read from the whole board
                                _board_extents(write_layer.load(pcb_path)) if extents else ())
    if staging_origin is None and outline_problems:
        staging["outline_unproven"] = outline_problems
        staging["outline_note"] = ("the board outline is not proven (outline_unproven), so a staged part may lie on the "
                                   "board; give staging_origin to choose the place")

    # (reference, attribute flags) per footprint of the board, then per new one from its library file
    board_flags = [(_reference_of(n), _attr_flags(n)) for n in root.children if n.name == "footprint"]
    library_flags: dict[Path, list[str]] = {}
    footprints: list[dict] = []
    unresolved: list[dict] = []
    for ref in sorted(new_refs, key=_natural_key):
        comp = components[ref]
        f, source, reason = resolved[ref]
        if f is None:
            unresolved.append({"reference": ref, "library_id": comp.footprint, "reason": reason})
            continue
        m = meta.get(ref)
        spec = {
            "reference": ref,
            "value": comp.value,
            "library_id": comp.footprint,
            "source": source,
            "file": str(f),
            "file_sha256": _sha256(f),
            "staging_at": positions[ref],
            "dnp": bool(m and m["dnp"]),
        }
        if m and m["tstamps"]:
            spec.update(_sheet_link(m))
        footprints.append(spec)
        if f not in library_flags:
            library_flags[f] = _attr_flags(write_layer.load(f))
        board_flags.append((ref, library_flags[f]))

    nets = {n.name: sorted(f"{x.reference}.{x.pin}" for x in n.nodes) for n in netlist.nets if n.name}
    pin_net = {(x.reference, str(x.pin)): n.name for n in netlist.nets if n.name for x in n.nodes}
    pads = _pad_nets(root)
    # issue 428: a part with design variants whose board footprint is not the base one may carry a
    # variant's footprint; KiCad then applies that variant's fields and never swaps it
    # (board_netlist_updater.cpp, firstAssociatedVariant). Such a footprint is left untouched here.
    variant_held = sorted(
        (r for r in present & set(components)
         if meta.get(r, {}).get("variants") and components[r].footprint
         and facts[r]["name"] != components[r].footprint),
        key=_natural_key,
    )
    mismatches = [
        {"reference": r, "board": facts[r]["name"], "schematic": components[r].footprint}
        for r in sorted(present & set(components), key=_natural_key)
        if components[r].footprint and facts[r]["name"] != components[r].footprint and r not in variant_held
    ]
    # issue 428: a board-only footprint ("Not in schematic") has no symbol by design; KiCad never deletes
    # one (board_netlist_updater.cpp, the FP_BOARD_ONLY check in the unused-footprint deletion)
    board_only = {_reference_of(n) for n in root.children if n.name == "footprint" and _is_board_only(n)}
    orphans = sorted(present - set(components) - board_only, key=_natural_key)
    swaps = _swap_plan(pcb_path, mismatches, resolver, nodes, replace_locked, pads, align) if replace_footprints else []
    renetted = []
    for (ref, pad), board_nets in sorted(pads.items(), key=lambda kv: (_natural_key(kv[0][0]), kv[0][1])):
        if ref not in components or ref not in present:
            continue
        want = pin_net.get((ref, pad))
        if want is not None and board_nets != {want}:
            renetted.append({"reference": ref, "pad": pad, "board_net": sorted(board_nets)[0], "schematic_net": want})
    # KiCad 10 files declare no nets: the names on the pads are then the declared ones (ticket 224).
    declared = (set(net_table(root).values()) | set().union(*pads.values())) - {""}
    stale = sorted(declared - set(nets))
    silent = _silent_position_flag(tree)
    symbol_fields = {
        r: {"fields": m.get("fields", {}), "dnp": m["dnp"], "exclude_from_bom": m.get("exclude_from_bom", False),
            # None: the schematic does not state it, so the footprint keeps what it has (issue 493)
            "exclude_from_pos_files": True if m.get("exclude_from_pos_files") else None if r in silent else False,
            "variants": m.get("variants", False), "value": components[r].value if r in components else None}
        for r, m in meta.items()
    }
    sheet_links = {r: {**_sheet_link(m), "footprints": m["footprints"]} for r, m in meta.items()}  # kicad-cli lists no symbol that is excluded from the board
    legacy = _sheet_as_property(root)  # rare: the view drops the properties, so such a board is read whole
    sheet_changes, sheet_kept = _sheet_changes(write_layer.load(pcb_path) if legacy else root, sheet_links)
    fab_text = _fab_text_defaults(pcb_path)
    class_changes, rules_unchecked = _net_class_changes(pcb_path, pads, pin_net, present, set(nets))
    conflicting = _conflicting_copper(pcb_path, swaps) if remove_conflicting_copper else []
    net_map, leaving, not_linked = _net_map(pcb_path, pads, pin_net, present, renetted, set(nets),
                                            {c["uuid"] for c in conflicting}, {w["reference"] for w in swaps})
    held = _held_pads(pcb_path, renetted, pads, pin_net, present, net_map, swaps, {c["uuid"] for c in conflicting})
    kept_back = {(h["reference"], h["pad"]) for h in held}
    renetted = [r for r in renetted if (r["reference"], str(r["pad"])) not in kept_back]
    # a pad that changes its net while the copper of its old net stays: every stored fill may be out of date
    refill = _copper_zones(write_layer.load(pcb_path)) if any(r["board_net"] not in net_map for r in renetted) else []
    removable, blocked_stale = _stale_net_evidence(pcb_path, stale, leaving) if stale else ({}, {})
    _check_net_reconciliation(pin_net, pads, present, blocked_stale)
    hashed: dict[str, Any] = {"swaps": [(w["reference"], w["schematic"], w["file_sha256"]) for w in swaps]} if replace_footprints else {}
    if align != "origin":  # no new key for the default: the plan hash stays as before
        hashed["align"] = align
    if remove_conflicting_copper:
        hashed["conflicting_copper"] = sorted(c["uuid"] for c in conflicting)
    if held:
        hashed["pads_held"] = [(h["reference"], h["pad"], [i["uuid"] for i in h["items"]]) for h in held]
    digest = hashlib.sha256(
        json.dumps(
            {
                **hashed,
                "netlist": _netlist_digest(netlist),
                "footprints": [
                    (f["reference"], f["library_id"], f["file_sha256"], f["staging_at"], f.get("path"))
                    for f in footprints
                ],
                "unresolved": [(u["reference"], u["library_id"]) for u in unresolved],
                "stale_nets": sorted(removable.items()),
                "net_map": sorted(net_map.items()),
                "symbol_fields": symbol_fields,
                "sheet_links": sheet_links,
                "fab_text": fab_text,
                "project_libs": [e for e in resolver.entries() if e[0] == "project"],
                "global_libs": [e for e in resolver.entries() if e[0] == "global"],
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()
    return {
        "netlist": netlist,
        "footprints": footprints,
        "unresolved": unresolved,
        "already_present": sorted((r for r in components if r in present), key=_natural_key),
        "footprint_mismatches": mismatches,
        "variant_held": variant_held,
        "swaps": swaps,
        "orphans": orphans,
        "renetted": renetted,
        "pads_held": held,
        "zones_to_refill": refill,
        "sheet_files": list(tree.files),
        "pads_not_in_netlist": _pads_not_in_netlist(pads, pin_net, present & set(components)),
        "net_class_changes": class_changes,
        "net_rules_not_checked": rules_unchecked,
        "stale_nets": removable,
        "net_map": net_map,
        "not_linked": not_linked,
        "staging": staging,
        "nets": nets,
        "plan_hash": digest,
        "replace_footprints": replace_footprints,
        "remove_conflicting_copper": remove_conflicting_copper,
        "align": align,
        "conflicting_copper": conflicting,
        "copper_under_new_pads": _copper_under_new_pads(pcb_path, swaps, pin_net, net_map),
        "board_flags": board_flags,
        "symbol_fields": symbol_fields,
        "sheet_links": sheet_links,
        "sheet_changes": sheet_changes,
        "sheet_kept": sheet_kept,
        "fab_text": fab_text,
        "unreferenced_sheets": list(tree.unreferenced),  # from the walk of this call, not a second one
    }


def _copper_pad(pad: Any) -> bool:
    kind = str(pad.values[1]) if len(pad.values) > 1 else ""
    return kind != "np_thru_hole" and raw_geometry.is_on_copper(pad)


def _swap_plan(
    pcb_path: Path, mismatches: list[dict], resolver: Resolver, nodes: set[tuple[str, str]], replace_locked: bool,
    board_pads: dict[tuple[str, str], set[str]], align: str = "origin",
) -> list[dict]:
    """The footprint swaps of ``replace_footprints`` (issue 348), one per mismatch, or ``_Blocked`` naming
    every one that cannot be proven: an unresolved library id, a footprint that is locked (without
    ``replace_locked``), on the back side or not unique, a copper pad the netlist has no node for, or a
    netlist pin the new footprint has no pad for (a net comes from the schematic, never by guess)."""
    from boardproof.placement_anchor import is_locked

    swaps: list[dict] = []
    root = write_layer.load(pcb_path) if mismatches else None  # the board view drops (layer) and (locked)
    refused: list[str] = []
    for m in mismatches:
        ref = m["reference"]
        fps = [n for n in root.children if n.name == "footprint" and _reference_of(n) == ref]
        f, source, reason = resolver.resolve(m["schematic"])
        if f is None:
            refused.append(f"{ref} ({m['schematic']}): {reason}")
            continue
        if len(fps) != 1:
            refused.append(f"{ref}: held by {len(fps)} footprints, not unique")
            continue
        layer = fps[0].find("layer")
        if layer is None or not layer.values or str(layer.values[0]) != "F.Cu":
            refused.append(f"{ref}: not on the front side (F.Cu); a swap does not flip a footprint")
            continue
        if is_locked(fps[0]) and not replace_locked:
            refused.append(f"{ref}: the footprint is locked (pass replace_locked=true to swap it)")
            continue
        lib = write_layer.load(f)
        bad = sorted({c.name for c in lib.children if not c.is_atom} - _swap_lib_ok())
        if bad:  # a board stores these board-absolute; the swap only moves pads, texts and points (review 348)
            refused.append(f"{ref}: library footprint has {', '.join(bad)}; swap not supported")
            continue
        pads = [p for p in lib.children if p.name == "pad" and p.values]
        numbers = {str(p.values[0]) for p in pads}
        pins = {pin for r, pin in nodes if r == ref}
        refused += [  # renetted and the net map read pads by number: a netted pad must survive the swap
            f"{ref}: pad {pad} on net {', '.join(sorted(n))} has no pad in {m['schematic']}; its connection would be dropped"
            for (r, pad), n in sorted(board_pads.items()) if r == ref and n - {""} and pad not in numbers
        ]
        refused += [
            f"{ref}: pad {n or '(unnumbered)'} of {m['schematic']} is copper and has no netlist node"
            for n in sorted({str(p.values[0]) for p in pads if _copper_pad(p)} - pins)
        ]
        refused += [f"{ref}: netlist pin {n} has no pad in {m['schematic']}" for n in sorted(pins - numbers)]
        spec = {**m, "source": source, "file": str(f), "file_sha256": _sha256(f), "lost": _lost_in_swap(ref, fps[0], lib)}
        if align != "origin":
            try:
                spec["offset"] = _align_offset(fps[0], lib, align)
            except RawGeometryError as exc:
                refused.append(f"{ref}: align={align}: {exc}")
                continue
        swaps.append(spec)
    if refused:
        raise _Blocked("footprint swap refused, nothing was planned: " + "; ".join(refused))
    return swaps


def _anchor(fp: Any, align: str) -> tuple[float, float]:
    """The footprint-local point ``align`` keeps in place, from raw tokens: pad 1's (at x y) (a pad's position is
    stored footprint-local, only its angle board-absolute) or the centre of the F.CrtYd centre-line box."""
    if align == "pad1":  # a hole is no pin: only a copper pad numbered 1 counts
        ones = [p for p in fp.children if not p.is_atom and p.name == "pad" and p.values and str(p.values[0]) == "1"
                and _copper_pad(p)]
        if len(ones) != 1:
            raise RawGeometryError(f"{len(ones)} copper pads numbered 1, need exactly one")
        x, y, _ = raw_geometry.at_of(ones[0], "pad 1")
        return x, y
    pts = raw_geometry.courtyard_extent(fp)
    if not pts:
        raise RawGeometryError("no courtyard (F.CrtYd)")
    return (min(p[0] for p in pts) + max(p[0] for p in pts)) / 2, (min(p[1] for p in pts) + max(p[1] for p in pts)) / 2


def _align_offset(fp: Any, lib: Any, align: str) -> list[float]:
    """The board move of the (at ...) that keeps ``align``'s anchor in place: the local difference, old minus new,
    turned by the footprint's angle (KiCad's rotation, ``raw_geometry.place``). Only front-side footprints swap."""
    _, _, angle = raw_geometry.at_of(fp, "footprint")
    (ox, oy), (nx, ny) = _anchor(fp, align), _anchor(lib, align)
    dx, dy = raw_geometry.place((0.0, 0.0), angle, (ox - nx, oy - ny))
    return [round(dx, 6), round(dy, 6)]


def _shift_at(fp: Any, spec: dict) -> None:
    off = spec.get("offset")
    if off:
        at = fp.find("at")
        write_layer.set_number(at, 0, round(float(at.values[0]) + off[0], 6))
        write_layer.set_number(at, 1, round(float(at.values[1]) + off[1], 6))


_COPPER_ITEMS = ("segment", "arc", "via")
_TOUCH_EPS = 1e-6


def _pad_gap(pad: Any, layer: str, point: tuple[float, float]) -> float | None:
    """Distance from ``point`` (page mm) to the pad's copper on ``layer`` (<= 0 inside), ``inf`` when the pad is not
    on that layer, None when the outline is not proven (``raw_geometry.pad_outline``). A ring that a second drill takes counts:
    KiCad keeps foreign copper off it."""
    try:
        if layer not in pad._on_copper("pad"):
            return math.inf
        outline = raw_geometry.pad_outline(pad, pad.whole().copper_on(layer))
    except RawGeometryError:
        return None
    return None if outline is None else raw_geometry.outline_gap(pad, outline, point)


def _segment_gap(pad: Any, layer: str, a: tuple[float, float], b: tuple[float, float], half: float = 0.0) -> float | None:
    """The least ``_pad_gap`` along the segment a-b; ``inf`` when copper ``half`` wide on each side of it cannot reach the pad. The gap of a convex outline is convex along a line,
    so a ternary search finds its minimum."""
    cx, cy = raw_geometry.front_centre(pad)
    vx, vy = b[0] - a[0], b[1] - a[1]
    t0 = 0.0 if vx == vy == 0 else min(max(((cx - a[0]) * vx + (cy - a[1]) * vy) / (vx * vx + vy * vy), 0.0), 1.0)
    if math.hypot(a[0] + t0 * vx - cx, a[1] + t0 * vy - cy) > raw_geometry.pad_reach(pad) + half + _TOUCH_EPS:
        return math.inf  # the copper stays outside even the circle that holds the pad's

    def gap(t: float) -> float | None:
        return _pad_gap(pad, layer, (a[0] + t * vx, a[1] + t * vy))

    lo, hi = 0.0, 1.0
    for _ in range(80):
        m1, m2 = lo + (hi - lo) / 3, hi - (hi - lo) / 3
        g1, g2 = gap(m1), gap(m2)
        if g1 is None or g2 is None:
            return None
        lo, hi = (lo, m2) if g1 <= g2 else (m1, hi)
    ends = [gap(0.0), gap(1.0), gap((lo + hi) / 2)]
    return None if None in ends else min(ends)  # type: ignore[type-var]


def _arc_points(start: list[float], mid: list[float], end: list[float]) -> list[tuple[float, float]]:
    """An arc as a polyline of 32 chords through its raw start, mid and end.
    shortcut: a chord lies inside the arc by at most r(1 - cos(pi/32)), 0.5 % of r; exact arc distance if that matters."""
    (x1, y1), (x2, y2), (x3, y3) = start[:2], mid[:2], end[:2]
    d = 2 * (x1 * (y2 - y3) + x2 * (y3 - y1) + x3 * (y1 - y2))
    if abs(d) < 1e-12:
        return [(x1, y1), (x3, y3)]
    ux = ((x1**2 + y1**2) * (y2 - y3) + (x2**2 + y2**2) * (y3 - y1) + (x3**2 + y3**2) * (y1 - y2)) / d
    uy = ((x1**2 + y1**2) * (x3 - x2) + (x2**2 + y2**2) * (x1 - x3) + (x3**2 + y3**2) * (x2 - x1)) / d
    r = math.hypot(x1 - ux, y1 - uy)
    a1, a2, a3 = (math.atan2(y - uy, x - ux) for x, y in ((x1, y1), (x2, y2), (x3, y3)))
    sweep = (a3 - a1) % (2 * math.pi)
    if (a2 - a1) % (2 * math.pi) > sweep:  # the mid point lies on the other way round
        sweep -= 2 * math.pi
    return [(ux + r * math.cos(a1 + sweep * i / 32), uy + r * math.sin(a1 + sweep * i / 32)) for i in range(33)]


def _item_shape(node: Any, board_layers: list[str]) -> tuple[list[str], float, list[tuple[float, float]]]:
    """``(layers, half width, polyline)`` of a top-level track, arc or via, from its raw tokens. ``layers`` are the
    copper layers of the board it is on: empty for a track or arc that names none (``_touches`` then proves nothing)."""
    def nums(name: str) -> list[float]:
        child = node.find(name)
        if child is None or not child.values:
            raise RawGeometryError(f"a {node.name} has no ({name} ...)")
        return [float(v) for v in child.values]

    if node.name == "via":
        names = [str(v) for v in raw_geometry.child(node, "layers").values] if raw_geometry.child(node, "layers") is not None else []
        ends = [board_layers.index(n) for n in names if n in board_layers]
        if len(ends) != 2:
            raise RawGeometryError(f"via {raw_geometry.direct_uuid(node)}: layers {names} are not two board copper layers")
        # a blind or buried via counts on the layers it spans, from its first to its last named layer
        at = nums("at")
        return board_layers[min(ends): max(ends) + 1], nums("size")[0] / 2, [(at[0], at[1])]
    layer = raw_geometry.track_layer(node)
    if node.name == "arc":
        points = _arc_points(nums("start"), nums("mid"), nums("end"))
    else:
        points = [tuple(nums("start")[:2]), tuple(nums("end")[:2])]
    return [layer] if layer in board_layers else [], nums("width")[0] / 2, points  # type: ignore[list-item,return-value]


def _touches(node: Any, pad: Any, board_layers: list[str]) -> bool | None:
    """Whether the item's copper touches the pad's copper on a shared layer; None when not proven."""
    layers, half, points = _item_shape(node, board_layers)
    pairs = list(zip(points, points[1:], strict=False)) or [(points[0], points[0])]
    unknown = False
    unnamed = not layers  # no copper layer read: clear only when clear on every copper layer
    if unnamed and not board_layers:
        return None
    for layer in layers or board_layers:
        for a, b in pairs:
            g = _segment_gap(pad, layer, a, b, half)
            if g is None:
                unknown = True
            elif g <= half + _TOUCH_EPS:
                return None if unnamed else True
    return None if unknown else False


def _swapped_copy(root: Any, swaps: list[dict]) -> Any:
    """A copy of the board tree with every planned swap applied as the confirm applies it."""
    swapped = copy.deepcopy(root)
    for spec in swaps:
        fp = next(n for n in swapped.children if n.name == "footprint" and _reference_of(n) == spec["reference"])
        _swap_footprint(fp, spec, write_layer.load(spec["file"]))
    return swapped


def _copper_under_new_pads(
    pcb_path: Path, swaps: list[dict], pin_net: dict[tuple[str, str], str], net_map: dict[str, str]
) -> list[dict]:
    """Issue 493: every top-level track, arc and via that touches a new copper pad of a swapped footprint, or is not
    proven clear of it (``touches`` None), while its net after the import is not the pad's: one row per item and pad,
    with both nets. Copper that touches gets the pad's net from KiCad or is a short, and the confirm refuses it
    (``_swap_net_problem``, ``_drc_problem``). Where the distance is not measured those two checks decide and may import."""
    from boardproof.dangling_copper import _describe

    if not swaps:
        return []
    root = write_layer.load(pcb_path)
    pads = [(f.reference, p) for f in raw_geometry.read_footprints(_swapped_copy(root, swaps), {w["reference"] for w in swaps})
            for p in f.pads if p.carries_copper]
    layers = [n for n, _ in raw_geometry.board_copper_layers(root) or ()]
    table = net_table(root)
    rows: list[dict] = []
    for node in root.children:
        if node.is_atom or node.name not in _COPPER_ITEMS:
            continue
        net = net_name(node, table)
        net = net_map.get(net, net)
        for ref, pad in pads:
            pad_net = pin_net.get((ref, pad.number), "")
            touches = _touches(node, pad, layers) if net != pad_net else False
            if touches is not False:
                rows.append({"uuid": raw_geometry.direct_uuid(node), **_describe(node, table), "net": net,
                             "reference": ref, "pad": pad.number, "pad_net": pad_net, "touches": touches})
    return sorted(rows, key=lambda r: (_natural_key(r["reference"]), r["pad"], r["uuid"] or ""))


def _conflicting_copper(pcb_path: Path, swaps: list[dict]) -> list[dict]:
    """The ``remove_conflicting_copper`` plan (issue 431): every top-level track, arc and via whose copper touches
    a copper pad of a swapped footprint, before the swap (the board's raw pads) or after it (the library pads as
    ``_swap_footprint`` places them, on a copy). ``_Blocked`` names locked copper, group members, copper without
    a uuid and an item near a pad whose shape is not measured: nothing is removed by guess."""
    from boardproof.dangling_copper import _describe
    from boardproof.placement_anchor import is_locked

    if not swaps:
        return []
    root = write_layer.load(pcb_path)
    refs = {w["reference"] for w in swaps}
    swapped = _swapped_copy(root, swaps)
    pads = [(f.reference, p) for tree in (root, swapped) for f in raw_geometry.read_footprints(tree, refs)
            for p in f.pads if p.carries_copper]
    board_layers = [n for n, _ in raw_geometry.board_copper_layers(root) or ()]
    members: set[str] = set()  # a group names its members by uuid (dangling_copper's walk)
    stack = list(root.children)
    while stack:
        node = stack.pop()
        if not node.is_atom:
            if node.name == "members":
                members.update(str(v) for v in node.values)
            stack.extend(node.children)
    table = net_table(root)
    contacts = copper_edge.DrawingContacts(root)
    found: list[dict] = []
    refused: list[str] = []
    for node in root.children:
        if node.is_atom or node.name not in _COPPER_ITEMS:
            continue
        uid = raw_geometry.direct_uuid(node)
        hit: set[str] = set()
        unknown: set[str] = set()
        for ref, pad in pads:
            t = _touches(node, pad, board_layers)
            if t:
                hit.add(ref)
            elif t is None:
                unknown.add(f"{ref} pad {pad.number or '?'}")
        if not hit:
            if unknown:
                refused.append(f"{node.name} {uid or '(no uuid)'}: its distance to {', '.join(sorted(unknown))} is not measured")
            continue
        if not uid:
            refused.append(f"a {node.name} touching {', '.join(sorted(hit))} has no uuid")
        elif is_locked(node):
            refused.append(f"{node.name} {uid} is locked")
        elif uid in members:
            refused.append(f"{node.name} {uid} is a group member")
        else:
            why = contacts.node(node)
            found.append({"uuid": uid, **_describe(node, table), "reference": ", ".join(sorted(hit, key=_natural_key)),
                          **({"drawing_contact": why} if why else {})})
    if refused:
        raise _Blocked("remove_conflicting_copper refused, nothing was planned: " + "; ".join(refused))
    return sorted(found, key=lambda c: (c["net"], c["uuid"]))


def _unresolved_reason(unresolved: list[dict]) -> str:
    return "unresolved footprint(s), nothing written: " + "; ".join(
        f"{u['reference']} ({u['library_id'] or 'no footprint'}): {u['reason']}" for u in unresolved
    )


def _default_output_dir(pcb_path: Path) -> Path:
    return checkpoint.default_output_dir(pcb_path, "_imported")


def _output_dir_problem(src: Path, out_dir: Path) -> str | None:
    return checkpoint.output_dir_problem(src, out_dir, what="the import")


def _swap_listing(plan: dict) -> dict:
    """``footprints_replaced`` only when the plan asked for swaps (no new key without the opt-in)."""
    if not plan.get("replace_footprints"):
        return {}
    rows = [{**{k: w[k] for k in ("reference", "board", "schematic", "source")},
             **({"align": plan["align"], "offset": w["offset"]} if "offset" in w else {})} for w in plan["swaps"]]
    out = output_detail.listing("footprints_replaced", rows, True)
    if lost := [row for w in plan["swaps"] for row in w.get("lost", ())]:
        out.update(output_detail.listing("swap_settings_lost", lost, True))
    if plan.get("remove_conflicting_copper"):  # issue 431: always full, the caller decides on it
        out.update(output_detail.listing("conflicting_copper", plan["conflicting_copper"], True))
    return out


def _change_listing(plan: dict, detail: bool) -> dict:
    """What the import changes on footprints besides pads and nets (issue 493): the flags always in full, the
    fields (only with ``update_fields``) cut to the first 20 without ``detail``; the sheet names and files (issue 700)
    one row per old and new value with its count, the references with ``detail``; the paths (issue 711), which are all
    different, in one first row with their count, one row each with ``detail``; a value the netlist lacks, which the
    confirm clears, and a value that differs and is not written always with their reference."""
    changes = plan.get("sheet_changes", [])
    groups: dict[tuple, list[str]] = {}
    for c in changes:
        groups.setdefault((c["field"], c["board"], c["schematic"]), []).append(c["reference"])
    rows = [{"field": f, "board": b, "schematic": s, "count": len(refs), **({"references": refs} if detail else {})}
            for (f, b, s), refs in groups.items() if detail or f != "path"]
    paths = sum(c["field"] == "path" for c in changes)
    if paths and not detail:
        rows.insert(0, {"field": "path", "count": paths})
    out: dict[str, Any] = output_detail.listing("sheet_changes", rows, detail)
    out["sheet_changes_count"] = len(changes)  # the values, not the rows
    cleared = [c for c in changes if c["schematic"] is None]
    if cleared:
        out.update(output_detail.listing("sheet_values_cleared", cleared, True))
    if plan.get("sheet_kept"):
        out.update(output_detail.listing("sheet_values_kept", plan["sheet_kept"], True))
    if "flag_differences" in plan:
        out.update(output_detail.listing("flag_differences", plan["flag_differences"], True))
    if "field_changes" in plan:
        out.update(output_detail.listing("field_changes", plan["field_changes"], detail))
    return out


def _not_linked_listing(plan: dict) -> dict:
    """``renamed_copper_not_shown_linked``, always full and absent when empty (issue 729)."""
    entries = plan.get("not_linked")
    return output_detail.listing("renamed_copper_not_shown_linked", entries, True) if entries else {}


def _proposal_lists(plan: dict, detail: bool) -> dict:
    """The lists of a proposal (issue 230, slice 2). What the caller decides on (unresolved, mismatches,
    orphans, renetted, stale nets, unreferenced sheets) is always full, each with its ``*_count``. The
    footprints and nets that would be added are cut to the first 20 without ``detail``; the stored plan
    (the token's payload and plan_hash) is not this answer and stays full."""
    out: dict[str, Any] = {
        **output_detail.listing("footprints", plan["footprints"], detail),
        **output_detail.counted("already_present", plan["already_present"], detail),
    }
    for key in ("unresolved", "footprint_mismatches", "orphans", "renetted"):
        out.update(output_detail.listing(key, plan[key], True))
    # declared on the board, used by no pad or copper, absent from the netlist (issue 69)
    out.update(output_detail.listing("stale_nets_removed", sorted(plan["stale_nets"]), True))
    out.update(_not_linked_listing(plan))
    out.update(_issue_lists(plan))
    out.update(_difference_listing(plan, detail))
    nets = plan["nets"]
    shown = nets if detail else dict(list(nets.items())[: output_detail.LIMIT])
    out.update(staging=plan["staging"], nets=shown, net_count=len(nets))
    if not detail and len(nets) > output_detail.LIMIT:
        out["nets_truncated"] = True
    # never read: kicad-cli and the walks start at the root (build ticket 26)
    out["unreferenced_sheets"] = plan["unreferenced_sheets"]
    out.update(_change_listing(plan, detail))
    out.update(_swap_listing(plan))
    if plan.get("replace_footprints"):  # the proposal only: the confirm refuses it or has removed it
        out.update(output_detail.listing("copper_under_new_pads", plan["copper_under_new_pads"], True))
    if not detail:
        out["detail_note"] = "already_present is counted only. " + output_detail.DETAIL_NOTE
    return out


@drc_compare.names_checks_off(links=True)
@checkpoint.reads_before_issue
def propose_schematic_import(
    pcb_path: str | Path,
    schematic_path: str | Path | None = None,
    output_dir: str | Path | None = None,
    *,
    staging_origin: tuple[float, float] | None = None,
    columns: int = _DEFAULT_COLUMNS,
    spacing: float = _DEFAULT_SPACING,
    footprint_dirs: Sequence[str | Path] | None = None,
    netlist_exporter: NetlistExporter | None = None,
    detail: bool = False,
    update_fields: bool = False,
    remove_extra_fields: bool = False,
    replace_footprints: bool = False,
    replace_locked: bool = False,
    remove_conflicting_copper: bool = False,
    align: str = "origin",
    accept_broken_by: Sequence[str] | None = None,
    allow_orphaned_net_rules: bool = False,
) -> dict:
    """Dry run. Exports the kicad-cli netlist (to a temp file), resolves every
    footprint, plans the staging grid and the nets. Writes nothing. With any
    unresolved footprint the status is ``blocked`` and no token is issued.
    New footprints always get the symbol's fields and flags; ``update_fields``
    also syncs them to the footprints already on the board, ``remove_extra_fields`` (only with
    ``update_fields``) also removes their non-mandatory properties the symbol does not have."""
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    sch = Path(schematic_path) if schematic_path else src.with_suffix(".kicad_sch")
    checkpoint.mark_file(sch)
    checkpoint.mark_file(sch.with_suffix(".kicad_pro"))
    if not sch.is_file():
        return {"status": "incomplete", "reason": f"schematic not found: {sch}"}
    if columns < 1 or spacing <= 0:
        return {"status": "error", "reason": "columns must be >= 1 and spacing > 0"}
    if remove_extra_fields and not update_fields:
        return {"status": "error", "reason": "remove_extra_fields needs update_fields=true"}
    if replace_locked and not replace_footprints:
        return {"status": "error", "reason": "replace_locked needs replace_footprints=true"}
    if remove_conflicting_copper and not replace_footprints:
        return {"status": "error", "reason": "remove_conflicting_copper needs replace_footprints=true"}
    if align not in ("origin", "pad1", "courtyard"):
        return {"status": "error", "reason": f"align must be origin, pad1 or courtyard, not {align!r}"}
    if align != "origin" and not replace_footprints:
        return {"status": "error", "reason": "align needs replace_footprints=true"}
    swap: dict[str, Any] = {"replace_footprints": True, "replace_locked": replace_locked} if replace_footprints else {}
    if align != "origin":  # no new key without the opt-in
        swap["align"] = align
    if remove_conflicting_copper:  # no new key without the opt-in: the plan hash stays as before
        swap["remove_conflicting_copper"] = True
    own_sheet = _norm(sch) == _norm(src.with_suffix(".kicad_sch"))
    if replace_footprints and not own_sheet:  # the swap's parity check reads the sheet beside the board
        return {"status": "error", "reason": f"replace_footprints reads the board's own schematic, {src.with_suffix('.kicad_sch').name}: "
                "leave schematic_path out, or import without replace_footprints"}
    out_dir = Path(output_dir) if output_dir else _default_output_dir(src)
    problem = _output_dir_problem(src, out_dir)
    if problem:
        return {"status": "error", "reason": problem}
    try:
        sheets = whole_sheets.read_project(walk_sheet_tree(sch)).tree
        for sheet in sheets.files:  # issue 928: recorded before the plan reads it
            checkpoint.mark_file(sheet)
        # the plan's sheet memo starts with this walk's parse
        plan = _plan(src, sch, staging_origin, columns, spacing, footprint_dirs, netlist_exporter, parsed=sheets.parsed, **swap)
    except _Blocked as exc:
        return {"status": "blocked", "revision_token": None, "reason": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"status": "incomplete", "reason": f"could not plan the import: {exc}"}

    accepted = sorted({str(r) for r in accept_broken_by or ()}, key=_natural_key)
    if unknown := [r for r in accepted if r not in {w["reference"] for w in plan["swaps"]}]:
        return {"status": "error", "reason": f"accept_broken_by names {', '.join(unknown)}, whose footprint this import does not "
                "swap: only a swapped footprint (replace_footprints) can be named"}
    targets = _field_targets(plan, update_fields)
    plan["flag_differences"] = _flag_differences(plan, targets)
    try:  # the plan's board view drops the properties, so the whole board is read here
        if update_fields:
            plan["field_changes"] = _field_changes(write_layer.load(src), plan, targets, remove_extra_fields)
        else:
            plan["field_differences"] = _not_written_fields(write_layer.load(src), plan)
    except Exception as exc:  # noqa: BLE001
        return {"status": "incomplete", "reason": f"could not read the board's fields: {exc}"}
    base = _proposal_lists(plan, detail)
    if plan["unresolved"]:
        return {"status": "blocked", "revision_token": None, "reason": _unresolved_reason(plan["unresolved"]), **base}
    collisions = _field_collisions(plan, targets)
    if collisions:
        return {
            "status": "blocked", "revision_token": None,
            "reason": "symbol fields that cannot be written (a name like a mandatory footprint field): "
            + ", ".join(collisions),
            **base,
        }

    if plan["net_class_changes"] and not allow_orphaned_net_rules:
        return {"status": "blocked", "revision_token": None, "reason": _class_refusal(plan["net_class_changes"]), **base}

    payload = {
        "allow_orphaned_net_rules": allow_orphaned_net_rules,
        "update_fields": update_fields,
        "remove_extra_fields": remove_extra_fields,
        "sch": _norm(sch),
        "out_dir": str(out_dir),
        "plan_hash": plan["plan_hash"],
        "staging_origin": staging_origin,
        "columns": columns,
        "spacing": spacing,
        **swap,
        **({"accept_broken_by": accepted} if accepted else {}),
    }
    try:  # the schematic may lie outside the board's directory tree: its sheets and project file are hashed on their own too
        token = _PENDING.issue(src, payload, extra_files=(sch, sch.with_suffix(".kicad_pro"), *plan["sheet_files"]))
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    return {
        "status": "proposed",
        "revision_token": token,
        "output_pcb": str(out_dir / src.name),
        "note": (
            _first_lines(plan) +
            "creates a new board revision; the original is untouched. Footprints are staged on a grid "
            "(not placed). Call confirm_schematic_import with this revision_token to apply."
        ),
        **_variant_note(plan),
        **base,
    }


# --- confirm ------------------------------------------------------------------------


def _set_quoted_child(fp: Any, name: str, value: str) -> None:
    from kicad_tools.sexp import SExp

    old = raw_geometry.child(fp, name)  # a rule area in the footprint has a (sheetname) of its own
    if old is not None:
        fp.remove(old)
    fp.append(SExp.list(name, SExp.quoted_atom(value)))


_SHEET_KEYS = ("sheetname", "sheetfile", "path")
_SHEET_PROPERTIES = {"Sheetname": "sheetname", "Sheet name": "sheetname", "Sheetfile": "sheetfile", "Sheet file": "sheetfile"}


def _sheet_link(record: dict) -> dict[str, str]:
    """The sheet name, sheet file and path KiCad 10.0.9 gives the footprint of a netlist component (board_netlist_updater.cpp:
    481-507 and 659-711, ``updateFootprintParameters``): the name is the sheet's path in the netlist (``(sheetpath (names
    "/power/"))``, ``/`` for the root) and the Sheetname property only when that is empty; the file is the Sheetfile property;
    the path is the uuids of the sheets and the first symbol uuid of the component, whichever unit that is."""
    ids = [i for i in f"{record['sheet_tstamps']}/{record['tstamps']}".split("/") if i]
    return {"sheetname": record["sheet_names"] or record["sheetname"], "sheetfile": record["sheetfile"],
            "path": "".join(f"/{i}" for i in ids)}


def _same_value(key: str, have: str, want: str) -> bool:
    """Whether KiCad reads both as the same value: a path is a list of ids there, not a text (``sheet_tree.path_key``)."""
    return have == want or (key == "path" and path_key(have) is not None and path_key(have) == path_key(want))


def _is_footprint(have: str, wanted: str) -> bool:
    """KiCad's ``fpidsEquivalent``: a wanted id without a library name is compared by the footprint's name only."""
    return have == wanted or (":" not in wanted and have.rpartition(":")[2] == wanted)


def _linked(root: Any, links: dict[str, dict]) -> list[tuple[Any, str, bool]]:
    """``(footprint, reference, chosen)`` of every footprint whose reference has a symbol, in file order. ``chosen`` is KiCad's
    choice (``UpdateNetlist``, matching by reference): of several footprints with one reference it updates the first with the
    component's footprint, or else the first that no variant names, and for each further footprint id of its variants the first
    with it that is not taken yet, no other. The reference is compared with case, as in the whole import; KiCad ignores case."""
    rows = [(fp, _reference_of(fp)) for fp in root.children if fp.name == "footprint"]
    held: dict[str, list[Any]] = {}
    for fp, ref in rows:
        if ref in links:
            held.setdefault(ref, []).append(fp)
    chosen: set[int] = set()
    for ref, fps in held.items():
        base, *variants = links[ref].get("footprints") or [""]
        names = {id(fp): str(fp.values[0]) if fp.values else "" for fp in fps}
        found = [fp for fp in fps if _is_footprint(names[id(fp)], base)] or [
            fp for fp in fps if not any(_is_footprint(names[id(fp)], v) for v in variants)]
        chosen |= {id(fp) for fp in (found if base else fps)[:1]}
        for variant in dict.fromkeys(variants):
            if _is_footprint(variant, base) or _is_footprint(base, variant):
                continue  # the component's own footprint in another form
            chosen |= {id(fp) for fp in [f for f in fps if id(f) not in chosen and _is_footprint(names[id(f)], variant)][:1]}
    return [(fp, ref, id(fp) in chosen) for fp, ref in rows if ref in links]


def _sheet_as_property(root: Any) -> bool:
    """True for a board older than version 20230620: there KiCad reads a footprint's Sheetname and Sheetfile property as its
    sheet name and file (pcb_io_kicad_sexpr_parser.cpp:5269-5302); in a newer one they are fields of the user."""
    node = raw_geometry.child(root, "version")
    return node is not None and bool(node.values) and int(node.values[0]) < 20230620


def _sheet_values(fp: Any, legacy: bool) -> dict[str, str]:
    """The sheet name, sheet file and path KiCad reads from a footprint: its direct children only (a rule area in it has a
    ``(sheetname)`` of its own), the last one of a kind; '' when it has none."""
    out = dict.fromkeys(_SHEET_KEYS, "")
    for c in fp.children:
        if c.is_atom:
            continue
        if c.name in out:
            out[c.name] = str(c.values[0]) if c.values else ""
        elif legacy and c.name == "property" and c.values and property_parts(c)[0] in _SHEET_PROPERTIES:
            out[_SHEET_PROPERTIES[property_parts(c)[0]]] = property_parts(c)[1]
    return out


def _sheet_changes(root: Any, links: dict[str, dict]) -> tuple[list[dict], list[dict]]:
    """Every sheet name, sheet file and path on the board that differs from the netlist's, as ``(to write, kept)``: kept are
    those on a further footprint of the same reference, see ``_linked``. null: absent on the board, or absent in the
    netlist, where the confirm removes it from the footprint, as KiCad does. A footprint without a symbol has no row."""
    legacy = _sheet_as_property(root)
    rows: tuple[list[dict], list[dict]] = ([], [])
    for fp, ref, chosen in _linked(root, links):
        have = _sheet_values(fp, legacy)
        rows[not chosen].extend({"reference": ref, "field": k, "board": have[k] or None, "schematic": links[ref][k] or None}
                                for k in _SHEET_KEYS if not _same_value(k, have[k], links[ref][k]))
    for part in rows:
        part.sort(key=lambda r: (_natural_key(r["reference"]), _SHEET_KEYS.index(r["field"])))
    return rows


def _sync_sheets(root: Any, links: dict[str, dict]) -> None:
    """Write the sheet name, sheet file and path of every footprint that has a symbol. KiCad does so on each update, without
    an option and for parts with design variants too."""
    from kicad_tools.sexp import SExp

    old_board = _sheet_as_property(root)
    for fp, ref, chosen in _linked(root, links):
        if not chosen:
            continue
        have = _sheet_values(fp, old_board)
        for key in _SHEET_KEYS:
            value = links[ref][key]
            if _same_value(key, have[key], value):
                continue
            legacy = old_board and key != "path"  # no property ever held the path
            old = [c for c in fp.children if not c.is_atom and c.name == key]
            if len(old) == 1 and old[0].values and value and not legacy:
                write_layer.set_string(old[0], 0, value)
                continue
            for node in old:
                fp.remove(node)
            if value or legacy:  # legacy: last, so that it wins over the property, also when it is empty
                fp.append(SExp.list(key, SExp.quoted_atom(value)))


def _sheet_snapshot(root: Any) -> list[tuple[str, dict[str, str], list[str]]]:
    """``(reference, sheet name, file and path, every (placement ...) of its rule areas)`` per footprint, in file order."""
    legacy = _sheet_as_property(root)
    return [
        (_reference_of(fp), _sheet_values(fp, legacy),
         [write_layer.serialise(p, compact=True) for z in fp.children if not z.is_atom and z.name == "zone"
          for p in z.children if not p.is_atom and p.name == "placement"])
        for fp in root.children if fp.name == "footprint"
    ]


def _sheets_problem(fresh: Any, plan: dict, before: list) -> tuple[str, str, Any, Any] | None:
    """The first footprint whose raw sheet name, sheet file or path is not the netlist's (without a symbol, or not chosen by
    ``_linked``: not the one it had), or whose rule areas changed. ``before`` is the snapshot after a swap, which may bring
    other rule areas."""
    links = plan["sheet_links"]
    chosen = {id(fp) for fp, _ref, yes in _linked(fresh, links) if yes}
    footprints = [fp for fp in fresh.children if fp.name == "footprint"]
    for i, (fp, (ref, got, areas)) in enumerate(zip(footprints, _sheet_snapshot(fresh), strict=True)):
        was = before[i] if i < len(before) else None  # the new footprints follow the ones already there
        if was is not None and was[0] != ref:
            return f"footprint {i + 1} is {ref!r}, it was {was[0]!r}", f"footprint:{was[0]}", was[0], ref
        linked = id(fp) in chosen
        want = links[ref] if linked else was[1] if was is not None else got
        for key in _SHEET_KEYS:
            if not (_same_value(key, got[key], want[key]) if linked else got[key] == want[key]):
                return (
                    f"{ref}: raw ({key} ...) is {got[key]!r}, expected {want[key]!r}",
                    f"footprint:{ref} ({key} ...)", want[key], got[key],
                )
        if was is not None and areas != was[2]:
            return f"{ref}: the placement of a rule area changed", f"footprint:{ref} (zone (placement ...))", was[2], areas
    return None


def _apply_symbol_link(fp: Any, spec: dict) -> None:
    """Tie a new footprint to its symbol the way KiCad does (``path`` = sheet uuids + symbol uuid,
    plus sheetname/sheetfile), and carry the schematic DNP flag into ``(attr ... dnp)``."""
    from kicad_tools.sexp import SExp

    if spec.get("path"):
        _set_quoted_child(fp, "path", spec["path"])
        _set_quoted_child(fp, "sheetname", spec.get("sheetname", ""))
        _set_quoted_child(fp, "sheetfile", spec.get("sheetfile", ""))
    if spec.get("dnp"):
        attr = fp.find("attr")
        if attr is None:
            fp.append(SExp.list("attr", "dnp"))
        elif "dnp" not in [str(v) for v in attr.values]:
            attr.add("dnp")


def _tag_counts(root: Any) -> Counter:
    return write_layer.saved_tag_counts(root)  # a KiCad 10 board is saved without net declarations (issue 226)


def _split_net_problem(tmp_pcb: Path, src: Path, plan: dict) -> tuple[str, str, Any, Any] | None:
    """Issue 928: where a pad left a net that goes on, every track, arc and via of that net keeps its net in a
    kicad-cli save of the revision (a difference the source already had is not this import's)."""
    from boardproof import net_propagation

    nets = {r["board_net"] for r in plan["renetted"] if r["board_net"] not in plan["net_map"]}
    root = write_layer.load(tmp_pcb)
    table = net_table(root)
    ids = {raw_geometry.direct_uuid(n) for n in root.children
           if not n.is_atom and n.name in _COPPER_ITEMS and net_name(n, table) in nets} - {None}
    check = net_propagation.check_written(tmp_pcb, ids)
    if check["ok"]:
        return None
    if check["net_differences"]:
        net_propagation._mark_in_source(check, write_layer.load(src), tmp_pcb)
        if all(d.get("in_source") for d in check["net_differences"]):
            return None
    return (f"copper of a net that a pad left takes another net in KiCad: {check['reason']}", "net propagation",
            "the written net", check["net_differences"])


def _pad_nets(root: Any) -> dict[tuple[str, str], set[str]]:
    out: dict[tuple[str, str], set[str]] = {}
    for fp in root.children:
        if fp.name != "footprint":
            continue
        ref = _reference_of(fp)
        for pad in fp.children:
            if pad.name != "pad" or not pad.values:
                continue
            name = net_name(pad)  # both pad forms; refuses an unknown one (ticket 224)
            out.setdefault((ref, str(pad.values[0])), set()).add(name)
    return out


def _verify(
    fresh: Any, before: Counter, present: set[str], plan: dict, before_facts: dict
) -> tuple[str, str, Any, Any] | None:
    """``(reason, item, expected, actual)`` for the first way the reloaded revision does not
    match the plan, else None."""
    netlist = plan["netlist"]
    planned = {f["reference"]: f for f in plan["footprints"]}
    refs = _board_refs(fresh)
    if refs != present | set(planned):
        extra = sorted(refs - present - set(planned))
        missing = sorted((present | set(planned)) - refs)
        return (
            f"footprint set after reload differs from the plan: extra {extra}, missing {missing}",
            "footprint set", sorted(present | set(planned)), sorted(refs),
        )
    for fp in fresh.children:
        if fp.name != "footprint":
            continue
        ref = _reference_of(fp)
        spec = planned.get(ref)
        if spec is None:
            continue
        if str(fp.values[0]) != spec["library_id"]:
            return (
                f"{ref}: footprint is {fp.values[0]!r}, expected {spec['library_id']!r}",
                f"footprint:{ref} library id", spec["library_id"], str(fp.values[0]),
            )
        for key in ("path", "sheetname", "sheetfile"):
            if spec.get("path"):
                node = raw_geometry.child(fp, key)
                got_v = str(node.values[0]) if node is not None and node.values else None
                if got_v != spec[key if key == "path" else key]:
                    return (
                        f"{ref}: raw ({key} ...) is {got_v!r}, expected {spec[key]!r}",
                        f"footprint:{ref} ({key} ...)", spec[key], got_v,
                    )
        if spec.get("dnp"):
            attr = fp.find("attr")
            if attr is None or "dnp" not in [str(v) for v in attr.values]:
                return (
                    f"{ref}: schematic marks it DNP but the footprint has no dnp attribute",
                    f"footprint:{ref} (attr ...)", "dnp", [str(v) for v in attr.values] if attr is not None else None,
                )
        at = fp.find("at")
        got = [float(v) for v in at.values[:2]] if at is not None else None
        if got is None or any(
            abs(got[i] - spec["staging_at"][i]) > 0.005 + 1e-5 * abs(spec["staging_at"][i]) for i in (0, 1)
        ):
            return (
                f"{ref}: raw (at ...) is {got}, planned {spec['staging_at']}",
                f"footprint:{ref} (at ...)", spec["staging_at"], got,
            )
        if problem := footprint_page_form.zone_problem(fp, write_layer.load(spec["file"])):  # issue 939
            return f"{ref}: {problem}", f"footprint:{ref} (zone ...)", "the library footprint's zones at the part", problem
    after_facts = _footprint_facts(fresh)
    swapped = {w["reference"]: w["schematic"] for w in plan.get("swaps", [])}
    for ref, was in before_facts.items():  # re-import only adds: position stays, the lib id unless swapped
        now = after_facts.get(ref)
        if ref in swapped:
            was = {**was, "name": swapped[ref]}
        if now != was:
            return f"{ref}: existing footprint changed (was {was}, now {now})", f"footprint:{ref}", was, now
    after = _tag_counts(fresh)
    for tag in set(before) | set(after):
        if tag == "net":
            floor = before[tag] - len(plan["stale_nets"])
            if after[tag] < floor:
                return "net table shrank during import", "top-level net count", f"at least {floor}", after[tag]
            continue
        want = before[tag] + (len(planned) if tag == "footprint" else 0)
        if after[tag] != want:
            return f"top-level {tag!r} count is {after[tag]}, expected {want}", f"top-level {tag} count", want, after[tag]
    pads = _pad_nets(fresh)
    wanted: dict[tuple[str, str], str] = {}
    for net in netlist.nets:
        if not net.name:
            continue
        for node in net.nodes:
            wanted[(node.reference, node.pin)] = net.name
    held = {(h["reference"], h["pad"]): h["board_net"] for h in plan["pads_held"]}
    only_held = {n.name for n in netlist.nets if n.name and n.nodes and all((x.reference, str(x.pin)) in held for x in n.nodes)}
    wanted.update({key: old for key, old in held.items() if key in wanted})
    for key, name in sorted(wanted.items()):
        if key not in pads:
            return f"{key[0]}.{key[1]}: pad does not exist on the board", f"pad {key[0]}.{key[1]}", name, None
        if pads[key] != {name}:
            return (
                f"{key[0]}.{key[1]}: net is {sorted(pads[key])}, kicad-cli netlist says {name!r}",
                f"pad {key[0]}.{key[1]} net", name, sorted(pads[key]),
            )
    for key in sorted(k for k in pads if (k[0] in planned or k[0] in swapped) and k not in wanted):
        if pads[key] != {""}:
            return (
                f"{key[0]}.{key[1]}: carries net {sorted(pads[key])} but is on no net in the netlist",
                f"pad {key[0]}.{key[1]} net", "", sorted(pads[key]),
            )
    dangling = _dangling_net_reference(fresh) if plan["stale_nets"] else None
    if dangling:
        return (
            f"a net declaration still in use was removed: {dangling}",
            "copper net reference", "a declared net", dangling,
        )
    board_nets = {str(n.values[1]) for n in fresh.children if n.name == "net" and len(n.values) > 1} - {""}
    if write_layer.drops_net_declarations(fresh):  # saved without declarations (issue 226): the pads hold the names
        board_nets = set().union(*_pad_nets(fresh).values()) - {""}
    netlist_nets = {n.name for n in netlist.nets if n.name}
    if not netlist_nets - only_held <= board_nets <= netlist_nets:
        return (
            "net names on the board differ from the kicad-cli netlist",
            "net names", sorted(netlist_nets), sorted(board_nets),
        )
    return None


def _build_revision(
    src: Path,
    sch: Path,
    entry: dict,
    out_dir: Path,
    netlist_exporter: NetlistExporter | None,
) -> dict:
    """Build, verify and move the revision into ``out_dir`` (the checkpoint helper's temporary
    sibling, reload and compare, then the move). Every failure leaves nothing behind."""
    return checkpoint.build_revision(
        out_dir,
        source_pcb=src,
        write=lambda tmp: _build_inner(src, sch, entry, tmp, netlist_exporter),
        verify=_verify_revision,
        success="built",
        before_verified="import failed before a revision was verified",
        note=_KEPT,
    )


def _held_nodes(root: Any, plan: dict) -> list[Any]:
    """The pad nodes of the held pads (every pad of the number that is on the held net)."""
    held = {(h["reference"], h["pad"]): h["board_net"] for h in plan["pads_held"]}
    return [pad for fp in root.children if not fp.is_atom and fp.name == "footprint"
            for pad in fp.children if not pad.is_atom and pad.name == "pad" and pad.values
            and (key := (_reference_of(fp), str(pad.values[0]))) in held and net_name(pad) == held[key]]


def _load_model(tmp_pcb: Path) -> Any:
    """``kicad_tools``' model of the SCRATCH board. It reads the layer of an arc from ``(layer ...)`` only and refuses the whole
    board over an arc with a solder mask opening (``(layers ...)``, issue 928), so such arcs are out of the file while it loads
    and back in the tree, unchanged, before anything reads it."""
    root = _parse(tmp_pcb)
    masked = [n for n in root.children if not n.is_atom and n.name == "arc" and raw_geometry.child(n, "layer") is None]
    if not masked:
        return write_layer.load_pcb(tmp_pcb)
    ids = {id(n) for n in masked}
    root.children[:] = [c for c in root.children if id(c) not in ids]
    write_layer.save(root, tmp_pcb)
    board = write_layer.load_pcb(tmp_pcb)
    for node in masked:
        board._sexp.append(node)
    return board


def _build_inner(
    src: Path,
    sch: Path,
    entry: dict,
    tmp: Path,
    netlist_exporter: NetlistExporter | None,
) -> dict:
    """The write step: copy the project into ``tmp``, re-plan against the copy, add the
    footprints and nets, save through the write layer. Returns what the verify step needs."""

    tmp_pcb = checkpoint.copy_project(
        src, tmp, outputs=(f"{src.parent.name}_imported", f"{src.parent.name}_prepared"),
        skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES,
    )
    own = src.with_suffix(".kicad_sch")
    # issue 928: the proposal's schematic is read; the project's own sheet from the copy, any other where it lies
    tmp_sch = tmp / own.name if _norm(sch) == _norm(own) else sch
    # Plan against the copy so netlist, library files and board are one consistent snapshot.
    plan = _plan(
        tmp_pcb, tmp_sch, entry["staging_origin"], entry["columns"], entry["spacing"],
        None, netlist_exporter,
        **{k: entry[k] for k in ("replace_footprints", "replace_locked", "remove_conflicting_copper", "align") if k in entry},
    )
    if plan["unresolved"]:
        raise checkpoint.Failed("error", _unresolved_reason(plan["unresolved"]), unresolved=plan["unresolved"])
    if plan["plan_hash"] != entry["plan_hash"]:
        raise checkpoint.Failed(
            "error",
            "the footprint libraries, netlist or staging changed since the proposal was made: "
            "re-run propose_schematic_import",
            note="nothing was written; the proposal is stale and its revision_token is spent",
            stale=True,
        )
    if plan["net_class_changes"] and not entry.get("allow_orphaned_net_rules"):
        raise checkpoint.Failed("error", _class_refusal(plan["net_class_changes"]))
    gone = {c["uuid"] for c in plan.get("conflicting_copper", [])}
    swapped = _swap_all(tmp_pcb, plan["swaps"], gone)  # raw, saved, before kicad_tools reads its pads
    for ref in set(swapped["kept"]) & set(plan["sheet_links"]):  # synced below: _sheets_problem checks these against the netlist
        for key in _SHEET_KEYS:
            swapped["kept"][ref]["raw"].pop(key)
    board = _load_model(tmp_pcb)
    before = _tag_counts(board._sexp)
    before_facts = {**_footprint_facts(board._sexp), **swapped["facts"]}
    before_props = _property_snapshot(board._sexp)
    before_sheets = _sheet_snapshot(board._sexp)
    present = _board_refs(board._sexp)
    ox, oy = board._board_origin
    for spec in plan["footprints"]:
        x, y = spec["staging_at"]
        # add_footprint_from_file takes board-relative coordinates; the raw (at) is verified below.
        board.add_footprint_from_file(spec["file"], spec["reference"], x - ox, y - oy, value=spec["value"])
        node = board.get_footprint(spec["reference"])._sexp_node  # the node the API just appended
        if node is None or node.name not in ("footprint", "module") or _reference_of(node) != spec["reference"]:
            raise RuntimeError(f"unexpected tree after adding {spec['reference']}")
        # (x - ox) + ox is not always x in floats (10.001 -> 10.001000000000005, issue 341):
        # write the planned page position itself, which is already on 1 um.
        at = node.find("at")
        write_layer.set_number(at, 0, x)
        write_layer.set_number(at, 1, y)
        # EasyEDA-converted libraries still use the legacy "module" token, which
        # kicad_tools' net writer (find_all("footprint")) would skip.
        node.name = "footprint"
        _apply_symbol_link(node, spec)
        node.set_value(0, spec["library_id"])  # nickname as KiCad's update-from-schematic writes it
        footprint_page_form.to_page(node)  # zones and points to page coordinates (issue 939)
    sync = {
        "targets": _field_targets(plan, entry.get("update_fields", False)),
        "remove_extra": entry.get("remove_extra_fields", False),
        "before_props": before_props,
    }
    plan["flag_differences"] = _flag_differences(plan, sync["targets"])
    if entry.get("update_fields", False):
        plan["field_changes"] = _field_changes(board._sexp, plan, sync["targets"], sync["remove_extra"])
    else:
        plan["field_differences"] = _not_written_fields(board._sexp, plan)
    _sync_fields(board._sexp, plan, sync["targets"], sync["remove_extra"])
    _sync_sheets(board._sexp, plan["sheet_links"])
    kept_back = _held_nodes(board._sexp, plan)
    held_nets = [(pad, copy.deepcopy(raw_geometry.child(pad, "net"))) for pad in kept_back]
    stats = board.assign_nets_from_netlist(plan["netlist"])
    for pad, net in held_nets:  # issue 928: a held pad keeps the (net ...) it had
        now = raw_geometry.child(pad, "net")
        pad.children[pad.children.index(now)] = net
    _set_pin_data(board._sexp, plan["netlist"])
    _rename_copper(board._sexp, plan["net_map"])
    _remove_stale_nets(board._sexp, plan)
    if write_layer.drops_net_declarations(board._sexp):
        _drop_net_numbers(board._sexp)
    if stats["missing_pads"] or stats["missing_footprints"]:
        raise checkpoint.Failed(
            "error",
            "netlist pins with no matching footprint pad: "
            f"pads {stats['missing_pads']}, footprints {stats['missing_footprints']}",
        )
    write_layer.save_pcb(board, tmp_pcb)
    return {"pcb": tmp_pcb, "plan": plan, "before": before, "present": present, "before_facts": before_facts, "src": src, "sync": sync,
            "before_sheets": before_sheets,
            "swapped": swapped["kept"], "gone": gone, "timeout": entry.get("time_limit_s"),
            "accepted": set(entry.get("accept_broken_by", ()))}


_PIN_TOKENS = ("pinfunction", "pintype")
# KiCad 10.0 pcb_io_kicad_sexpr.cpp writes these pad children, in this order, before (pinfunction)
_PIN_ANCHORS = ("layers", "remove_unused_layers", "keep_end_layers", "zone_layer_connections",
                "roundrect_rratio", "chamfer_ratio", "chamfer", "net")


def _pin_data(netlist: Any) -> dict[tuple[str, str], tuple[str, str]]:
    """(reference, pin) -> (pin function, pin type) of every netlist node, as kicad-cli wrote them."""
    return {
        (node.reference, str(node.pin)): (node.pin_function or "", node.pin_type or "")
        for net in netlist.nets for node in net.nodes
    }


def _pad_pin_values(pad: Any, values: tuple[str, str]) -> tuple[str, str]:
    """KiCad 10.0 ``updateComponentPadConnections`` clears the pin function of a pad on no copper
    layer (``if( !net.IsValid() || !pad->IsOnCopperLayer() )``); its pin type stays."""
    return values if raw_geometry.is_on_copper(pad) else ("", values[1])


def _set_pin_data(root: Any, netlist: Any) -> None:
    """Write ``(pinfunction ...)``/``(pintype ...)`` on every pad of every netlist component from its
    node, and clear them on a pad with no node, as KiCad 10.0's
    ``BOARD_NETLIST_UPDATER::updateComponentPadConnections`` does (no option gate). Like KiCad's
    writer an empty value is omitted, and the tokens follow ``(net ...)``. Pin names keep a raw '/'
    (only net names escape it as {slash})."""
    from kicad_tools.sexp import SExp

    pins = _pin_data(netlist)
    refs = {c.reference for c in netlist.components} | {r for r, _ in pins}
    for fp in root.children:
        if fp.name != "footprint" or _reference_of(fp) not in refs:
            continue
        ref = _reference_of(fp)
        for pad in fp.children:
            if pad.name != "pad" or not pad.values:
                continue
            values = _pad_pin_values(pad, pins.get((ref, str(pad.values[0])), ("", "")))
            # always re-placed right after the anchor: kicad_tools' net writer re-appends (net ...)
            # at the pad's end, so keeping the old position would not be idempotent
            pad.children[:] = [c for c in pad.children if c.name not in _PIN_TOKENS]
            anchors = [i for i, c in enumerate(pad.children) if c.name in _PIN_ANCHORS]
            at = anchors[-1] + 1 if anchors else len(pad.children)
            pad.children[at:at] = [
                SExp.list(key, write_layer.string(v)) for key, v in zip(_PIN_TOKENS, values, strict=True) if v
            ]


def _pin_data_problem(fresh: Any, netlist: Any) -> tuple[str, str, Any, Any] | None:
    """The first pad of a netlist component whose raw pin tokens differ from the netlist."""
    pins = _pin_data(netlist)
    refs = {c.reference for c in netlist.components} | {r for r, _ in pins}
    for fp in fresh.children:
        if fp.name != "footprint" or _reference_of(fp) not in refs:
            continue
        ref = _reference_of(fp)
        for pad in fp.children:
            if pad.name != "pad" or not pad.values:
                continue
            want = [v or None for v in _pad_pin_values(pad, pins.get((ref, str(pad.values[0])), ("", "")))]
            got = [[str(c.values[0]) if c.values else "" for c in pad.children if c.name == k] for k in _PIN_TOKENS]
            if got != [[w] if w else [] for w in want]:
                return (
                    f"{ref}.{pad.values[0]}: pin function/type is {got}, kicad-cli netlist says {want}",
                    f"pad {ref}.{pad.values[0]} pinfunction/pintype", want, got,
                )
    return None


# --- symbol fields and flags (issues 346, 493) -----------------------------------
# KiCad 10.0 BOARD_NETLIST_UPDATER::updateFootprintParameters (pcbnew/netlist_reader/
# board_netlist_updater.cpp), gated by m_updateFields / m_removeExtraFields.

_MANDATORY = ("Reference", "Value", "Footprint", "Datasheet", "Description")
_SKIPPED = ("Reference", "Value", "Footprint", "Component Class")  # KiCad erases these names from the netlist fields
_ATTR_ORDER = ("smd", "through_hole", "board_only", "exclude_from_pos_files", "exclude_from_bom",
               "allow_missing_courtyard", "dnp", "allow_soldermask_bridges")  # pcb_io_kicad_sexpr.cpp


def _field_targets(plan: dict, update_fields: bool) -> set[str]:
    """New footprints always get the fields; existing ones only with ``update_fields``."""
    new = {f["reference"] for f in plan["footprints"]}
    held = set(plan.get("variant_held", ()))
    return (new | set(plan["already_present"])) - held if update_fields else new


_FAB_STOCK = {"fab_text_size_h": 1.0, "fab_text_size_v": 1.0, "fab_text_thickness": 0.15, "fab_text_italic": False,
              "fab_text_upright": False}


def _fab_text_defaults(pcb_path: Path) -> dict:
    """The board setup's Fab text defaults (``.kicad_pro`` board.design_settings.defaults), which
    KiCad's ``StyleFromSettings`` gives a new field; KiCad's stock values where the project has none.
    An unreadable or malformed project file blocks: unknown is never guessed."""
    from kicad_tools.core import project_file

    pro = pcb_path.with_suffix(".kicad_pro")
    if not pro.is_file():
        return dict(_FAB_STOCK)
    try:
        defaults = project_file.load_project(pro).get("board", {}).get("design_settings", {}).get("defaults", {})
    except Exception as exc:  # noqa: BLE001
        raise _Blocked(f"the project file cannot be read for the Fab text defaults: {exc}") from exc
    out = {}
    for key, stock in _FAB_STOCK.items():
        value = defaults.get(key, stock)
        ok = isinstance(value, bool) if isinstance(stock, bool) else (
            isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value <= 100)
        if not ok:
            raise _Blocked(f"the project's {key} is {value!r}, not a usable value")
        out[key] = value
    return out


def _field_collisions(plan: dict, targets: set[str]) -> list[str]:
    """``ref: name`` of every symbol field that would land on a mandatory footprint field under
    another spelling, or on Reference/Value, which the import does not set from fields."""
    folded = {m.casefold() for m in _MANDATORY}
    out = []
    for ref in sorted(targets, key=_natural_key):
        for name in plan["symbol_fields"].get(ref, {}).get("fields", {}):
            if name.casefold() in folded and name not in ("Footprint", "Datasheet", "Description"):
                out.append(f"{ref}: {name!r}")
    return out


def _variant_note(plan: dict) -> dict:
    """Issue 428: parts with design variants get their base fields, as KiCad 10's
    BOARD_NETLIST_UPDATER::updateFootprintParameters does for a footprint whose FPID is the base one
    (it uses a variant's fields only when the board footprint carries that variant's footprint). A variant
    part on any other footprint is held (``variant_held``): no fields, no swap, and it leaves
    ``footprint_mismatches``, even when that footprint is plainly wrong rather than a variant's.
    Variant overrides belong to confirm_assembly_variants."""
    held = plan.get("variant_held", [])
    refs = sorted((r for r, s in plan["symbol_fields"].items() if s.get("variants")), key=_natural_key)
    if not refs:
        return {}
    return {"variant_refs": refs, "variant_held": held, "variant_note": (
        "these parts have design variants: the board's (variant ...) nodes are kept unchanged and their variant "
        "overrides come from confirm_assembly_variants. A part whose board footprint is the base footprint gets "
        "its base fields (with update_fields); a part listed in variant_held has another footprint on the board, "
        "which may be a variant's, so the import neither writes its fields nor replaces it")}


def _wanted_fields(plan: dict, ref: str) -> dict[str, str]:
    sym = plan["symbol_fields"].get(ref, {})
    out = {k: v for k, v in sym.get("fields", {}).items() if k not in _SKIPPED}
    if sym.get("value") is not None:  # issue 404: KiCad's update sets Value from the netlist's (value ...)
        out["Value"] = sym["value"]
    return out


def _same_field(name: str, have: str, want: str) -> bool:
    if name == "Datasheet" and {have, want} <= {"", "~"}:  # KiCad treats '' and '~' as no datasheet
        return True
    return have == want


def _props(fp: Any) -> list[Any]:
    return [c for c in fp.children if c.name == "property" and c.values]


def _prop_rest(prop: Any) -> str:
    """Everything of a ``(property name value ...)`` but its value: position, layer, hide, effects."""
    private = property_parts(prop)[2]  # a private field: (property private name value ...); the flag counts as rest
    return " ".join(["private"] * private + [write_layer.serialise(c, compact=True) for c in prop.children[2 + private:]])


def _property_snapshot(root: Any) -> dict[str, list[tuple[str, str, str]]]:
    out: dict[str, list[tuple[str, str, str]]] = {}
    for fp in root.children:
        if fp.name == "footprint":
            out[_reference_of(fp)] = [
                (*property_parts(p)[:2], _prop_rest(p)) for p in _props(fp)
            ]
    return out


def _new_property(fp: Any, name: str, value: str, text: dict | None = None) -> Any:
    """A new field the way KiCad's update adds one: hidden, on the Fab layer of the footprint's
    side, at the footprint's position (local 0 0) with its orientation, styled by
    ``StyleFromSettings(settings, true)``: the board setup's Fab text size, thickness, italic and upright,
    mirrored on the back side."""
    from kicad_tools.sexp import SExp

    num = write_layer.number
    layer = fp.find("layer")
    side = "B" if layer is not None and layer.values and str(layer.values[0]).startswith("B.") else "F"
    at = fp.find("at")
    angle = float(at.values[2]) if at is not None and len(at.values) > 2 else 0
    text = text or _FAB_STOCK
    font = SExp.list(
        "font", SExp.list("size", num(text["fab_text_size_h"]), num(text["fab_text_size_v"])),
        SExp.list("thickness", num(text["fab_text_thickness"])),
    )
    if text["fab_text_italic"]:
        font.append(SExp.list("italic", write_layer.symbol("yes")))
    effects = SExp.list("effects", font)
    if side == "B":
        effects.append(SExp.list("justify", write_layer.symbol("mirror")))
    # pcb_io_kicad_sexpr.cpp: a footprint text that is not keep-upright is written (unlocked yes)
    unlocked = [] if text["fab_text_upright"] else [SExp.list("unlocked", write_layer.symbol("yes"))]
    return SExp.list(
        "property", write_layer.string(name), write_layer.string(value),
        SExp.list("at", num(0), num(0), num(angle)), *unlocked,
        SExp.list("layer", write_layer.string(f"{side}.Fab")),
        SExp.list("hide", write_layer.symbol("yes")),
        effects,
    )


def _attr_flags(fp: Any) -> list[str]:
    attr = fp.find("attr")
    return [str(v) for v in attr.values] if attr is not None else []


def _flag_differences(plan: dict, targets: set[str]) -> list[dict]:
    """Every synced flag in which a footprint (a new one: its library file) differs from its symbol. ``schematic``
    None: the symbol does not state the flag the footprint has. ``written``: the confirm writes the schematic's."""
    rows = []
    for ref, flags in plan["board_flags"]:
        sym = plan["symbol_fields"].get(ref)
        for flag in _SYNCED_FLAGS if sym is not None else ():
            want, have = sym.get(flag), flag in flags
            if have != bool(want):
                rows.append({"reference": ref, "flag": flag, "board": have, "schematic": want,
                             "written": want is not None and ref in targets})
    return sorted(rows, key=lambda r: (_natural_key(r["reference"]), _ATTR_ORDER.index(r["flag"])))


def _field_changes(root: Any, plan: dict, targets: set[str], remove_extra: bool) -> list[dict]:
    """The fields ``_sync_fields`` will change on the footprints already on the board, read before it runs."""
    rows = []
    for fp in root.children:
        ref = _reference_of(fp) if fp.name == "footprint" else None
        if ref not in targets or ref not in plan["symbol_fields"] or ref not in plan["already_present"]:
            continue
        want = _wanted_fields(plan, ref)
        have = {name: value for name, value, _private in map(property_parts, _props(fp))}
        for name, value in want.items():
            if name in have:
                changed = not _same_field(name, have[name], value)
            else:
                changed = bool(value) or name not in ("Datasheet", "Description")
            if changed:
                rows.append({"reference": ref, "field": name, "board": have.get(name), "schematic": value})
        if remove_extra:
            rows += [{"reference": ref, "field": n, "board": v, "schematic": None}
                     for n, v in have.items() if n not in want and n not in _MANDATORY]
    return sorted(rows, key=lambda r: (_natural_key(r["reference"]), r["field"]))


def _sync_fields(root: Any, plan: dict, targets: set[str], remove_extra: bool) -> None:
    """Set each target footprint's fields and ``_SYNCED_FLAGS`` from its symbol; a flag the symbol
    does not state (None) stays as it is. An existing property keeps its position, layer, hide and effects (only its value changes)."""
    from kicad_tools.sexp import SExp

    for fp in root.children:
        ref = _reference_of(fp) if fp.name == "footprint" else None
        if ref not in targets or ref not in plan["symbol_fields"]:
            continue
        want = _wanted_fields(plan, ref)
        have = {property_parts(p)[0]: p for p in _props(fp)}
        for name, value in want.items():
            prop = have.get(name)
            if prop is not None:
                _name, current, private = property_parts(prop)
                if not _same_field(name, current, value):
                    write_layer.set_string(prop, 1 + private, value)  # the flag shifts the value one atom
            elif value or name not in ("Datasheet", "Description"):  # an empty mandatory one is KiCad's default
                last = max((i for i, c in enumerate(fp.children) if c.name == "property"), default=None)
                at = last + 1 if last is not None else len(fp.children)
                fp.children[at:at] = [_new_property(fp, name, value, plan.get("fab_text"))]
        if remove_extra:
            fp.children[:] = [
                c for c in fp.children
                if not (c.name == "property" and c.values and property_parts(c)[0] not in want
                        and property_parts(c)[0] not in _MANDATORY)
            ]
        sym = plan["symbol_fields"][ref]
        flags = _attr_flags(fp)
        stated = {f: sym[f] for f in _SYNCED_FLAGS if sym.get(f) is not None}
        wanted = [f for f in flags if f not in stated] + [f for f, on in stated.items() if on]
        if set(wanted) == set(flags):
            continue
        ordered = sorted(wanted, key=lambda f: _ATTR_ORDER.index(f) if f in _ATTR_ORDER else len(_ATTR_ORDER))
        attr = fp.find("attr")
        if attr is None:
            attr = SExp.list("attr")
            fp.children.append(attr)
        attr.children[:] = [write_layer.symbol(f) for f in ordered]
        if not ordered:
            fp.children.remove(attr)


def _fields_problem(fresh: Any, plan: dict, sync: dict) -> tuple[str, str, Any, Any] | None:
    """The first footprint whose raw properties or synced flags differ from what the sync promised:
    a target's field values equal the netlist, its earlier properties keep everything but the value,
    an extra one is gone only with remove_extra; every other footprint's properties are unchanged."""
    targets, before = sync["targets"], sync["before_props"]
    after = _property_snapshot(fresh)
    for fp in fresh.children:
        if fp.name != "footprint":
            continue
        ref = _reference_of(fp)
        was, now = before.get(ref), after.get(ref, [])
        flags = _attr_flags(fp)
        stated = plan["symbol_fields"].get(ref, {}) if ref in targets else {}
        for flag in _SYNCED_FLAGS:  # a flag that is not synced or not stated stays as the footprint had it
            want_flag = stated.get(flag)
            allowed = {want_flag} if want_flag is not None else {flag in f for r, f in plan.get("board_flags", ()) if r == ref}
            if allowed and (flag in flags) not in allowed:
                source = "the schematic says" if want_flag is not None else "it is not synced and was"
                return (
                    f"{ref}: attribute {flag} is {flag in flags}, {source} {next(iter(allowed))}",
                    f"footprint:{ref} (attr ...)", next(iter(allowed)), flag in flags,
                )
        if ref not in targets or ref not in plan["symbol_fields"]:
            if was is not None and now != was:
                return f"{ref}: properties changed although fields were not synced", f"footprint:{ref} properties", was, now
            continue
        want = _wanted_fields(plan, ref)
        have = {name: (value, rest) for name, value, rest in now}
        for name, value in want.items():
            got = have.get(name)
            empty_default = name in ("Datasheet", "Description") and value in ("", "~")
            if (got is None and not empty_default) or (got is not None and not _same_field(name, got[0], value)):
                return (
                    f"{ref}: raw property {name!r} is {got and got[0]!r}, kicad-cli netlist says {value!r}",
                    f"footprint:{ref} property {name}", value, got and got[0],
                )
        for name, _value, rest in was or []:
            if name in have:
                if have[name][1] != rest:
                    return (
                        f"{ref}: property {name!r} changed besides its value",
                        f"footprint:{ref} property {name}", rest, have[name][1],
                    )
            elif not (sync["remove_extra"] and name not in want and name not in _MANDATORY):
                return f"{ref}: property {name!r} was removed", f"footprint:{ref} property {name}", name, None
        earlier = {name for name, _v, _r in was or []}
        for prop in _props(fp):
            layer = prop.find("layer")
            back = layer is not None and layer.values and str(layer.values[0]).startswith("B.")
            justify = prop.find("justify")
            mirrored = justify is not None and "mirror" in [str(v) for v in justify.values]
            pname = property_parts(prop)[0]
            if pname not in earlier and back and not mirrored:
                return (
                    f"{ref}: new back-side property {pname!r} is not mirrored",
                    f"footprint:{ref} property {pname}", "justify mirror", None,
                )
        if sync["remove_extra"]:
            extra = sorted(n for n in have if n not in want and n not in _MANDATORY)
            if extra:
                return f"{ref}: extra properties {extra} were not removed", f"footprint:{ref} properties", [], extra
    return None


def _uuid_nets(root: Any) -> dict[str, str]:
    """uuid -> net name of every pad, segment, arc, via and zone, read from the raw board. A uuid that items of different
    nets share names no net and is left out (issue 606)."""
    net_of: dict[str, str] = {}
    table = net_table(root)  # a track's (net N) names no net without it
    for n in root.children:
        for item in [n, *n.children] if n.name == "footprint" else [n]:
            uid = item.find("uuid") if item.name in ("pad", "segment", "arc", "via", "zone") else None
            net = item.find("net") if uid is not None else None
            if uid is not None and uid.values and net is not None and net.values:
                net_of[str(uid.values[0])] = net_node_name(net, table)
    unclear = uuids_on_several_nets(root, table)
    return {uid: net for uid, net in net_of.items() if drc_compare._as_one(uid) not in unclear}


def _pad_labels(root: Any, pads: set[tuple[str, str]], refs: set[str]) -> dict[str, str]:
    """uuid -> "REF.PAD" of every pad in ``pads`` and every pad of a footprint in ``refs``. Raises when another pad has the
    uuid of one of them: it would be left out of the open-link count too (issue 606)."""
    out: dict[str, str] = {}
    others: dict[str, str] = {}
    for fp in root.children:
        if fp.name != "footprint":
            continue
        ref = _reference_of(fp)
        for pad in fp.children:
            uid = pad.find("uuid") if pad.name == "pad" and pad.values else None
            if uid is not None and uid.values:
                mine = ref in refs or (ref, str(pad.values[0])) in pads
                (out if mine else others)[str(uid.values[0])] = f"{ref}.{pad.values[0]}"
    foreign = {drc_compare._as_one(uid): pad for uid, pad in others.items()}
    if both := sorted(uid for uid in out if drc_compare._as_one(uid) in foreign):
        raise ValueError(f"pads {out[both[0]]} and {foreign[drc_compare._as_one(both[0])]} share the uuid {both[0]}, so the open links of one cannot be "
                         "told from the other's")
    return out


def _item_uuids(v: dict) -> list[str]:
    return [str(i["uuid"]) for i in v["items"]]


def _drc_problem(
    src: Path, new: Path, fresh: Any, added: set[str], renetted: set[tuple[str, str]],
    net_map: dict[str, str] | None = None,
    *,
    parity: bool = False,
    timeout: float | None = None,
    cleared: set[str] | None = None,
    unconnected: list[dict] | None = None,
    swapped: set[str] | None = None,
    accepted: set[str] | None = None,
    routing: list[dict] | None = None,
    gone: set[str] | None = None,
) -> tuple[tuple[str, str, Any, Any] | None, list[dict]]:
    """The common check of issue 343, as ``(problem, excluded)``: kicad-cli DRC of the source and of the
    revision, each with its zones refilled in memory (issue 432), shows no error-level violation that the source does not have (compared one by one by type and
    item uuids, ``drc_compare``), no net with more unconnected items than the source and none that opened while another closed (``net_groups``). The unconnected items are
    counted on copies of both boards (their stored fill, not refilled: the copies differ only at pads that
    have no net in either) whose pads of an added footprint (staged parts are unrouted) and
    the renetted pads passed in (those whose board net is not in ``net_map``; their copper stays on
    the old net) have no net (issue 359: kicad-cli reports a spanning tree, so an edge to such a pad
    can stand for a break between existing pads); ``excluded`` lists each unconnected item of the
    revision that includes such a pad, with its pads. A net renamed by ``net_map`` (issue 347) is
    counted before under its new name, and a net that ``k`` source nets join may have ``k - 1`` more (the ratsnest edges that join
    them). With ``parity`` (a footprint swap, issue 348) both runs pass ``--schematic-parity`` and its
    error-level entries count as violations too. A net in ``cleared`` lost copper on purpose
    (``remove_conflicting_copper``, issue 431): it may have more unconnected items, and every unconnected
    item of the revision on it is appended to ``unconnected``.

    Issue 822: the pads of a ``swapped`` footprint are left out like those of an added one (removed from both copies: a
    netless pad on its old track would read as foreign copper). That hides what such a pad alone joined, so
    ``_broken_problem`` compares the pads of the real boards as well, when a pad that was there is swapped or renetted.
    ``routing`` takes the revision's unconnected items on the nets of an added, swapped or renetted pad.
    Anything unreadable raises, which refuses the confirm."""
    cleared = cleared or set()
    swapped = swapped or set()
    net_map = net_map or {}
    before_root = _parse(src)
    labels = _pad_labels(fresh, renetted, added | swapped) | _pad_labels(before_root, renetted, swapped)
    removed = set(_pad_labels(fresh, set(), swapped)) | set(_pad_labels(before_root, set(), swapped))
    if any(not raw_geometry.direct_uuid(pad) for root in (before_root, fresh) for fp in root.children
           if fp.name == "footprint" and _reference_of(fp) in swapped for pad in fp.children if pad.name == "pad"):
        raise ValueError("a pad of a swapped footprint has no uuid, so its open items cannot be told from the others")

    def errors(report: dict, pcb: Path, root: Any) -> dict:
        found = report["violations"] + (report["schematic_parity"] if parity else [])
        return drc_compare.judged_run(report | {"violations": found, "schematic_parity": []}, pcb, root, by_uuid=True)

    def run(p: Path) -> dict:
        # issue 432: refilled in memory, so a stored fill that still has the old pad outline is not a new violation
        return kicad_cli.run_drc(p, refill_zones=True, schematic_parity=parity, timeout=timeout)

    before, after = run(src), run(new)
    grown = drc_compare.new_findings(errors(before, src, before_root), errors(after, new, fresh), new.name)
    if grown:
        sure = [v for v in grown if not v.get("shared_uuid")]  # the others may be old
        kind, uuids = min((v["type"], sorted(set(_item_uuids(v)))) for v in sure or grown)
        if not sure:
            return (drc_compare.new_finding_reason(grown), f"DRC {kind}", "absent", uuids), []
        return (f"new error-level DRC violation {kind!r}", f"DRC {kind}", "absent", uuids), []

    excluded: list[dict] = []
    root0, root1 = before_root, fresh
    # also with copies without the project below: needs_routing and the pad comparison read these two reports (issue 822)
    for report in (before, after):
        net_groups.refuse_ignored(report, new.name)
    if labels:  # issue 359: kicad-cli's edges form a spanning tree, so a new break can hide behind an edge to a new pad
        with tempfile.TemporaryDirectory(dir=new.parent, prefix="existing_pads_") as d:
            plain0, root0 = _drc_without_pads(src, set(labels), Path(d) / "before", timeout, removed)
            plain1, root1 = _drc_without_pads(new, set(labels), Path(d) / "after", timeout, removed)
    else:
        plain0, plain1 = before, after
    for report, board in ((after, new), (plain0, src), (plain1, new)):
        drc_compare.refuse_cut_lists(report, board, kinds=("unconnected_items",))

    def per_net(report: dict, root: Any, record: bool, rename: dict[str, str], plain: bool = False) -> Counter:
        net_of = _uuid_nets(root)
        out: Counter = Counter()
        for v in report["unconnected_items"]:
            uuids = _item_uuids(v)
            mine = sorted({labels[u] for u in uuids if u in labels})
            if mine and plain:  # the copy left these pads without a net: one listed means it did not
                raise ValueError(f"a pad left without a net still has an unconnected item: {mine}")
            if mine:
                if record:
                    excluded.append({"pads": mine, "description": v.get("description", "")})
                continue
            nets = {net_of.get(u) for u in uuids} - {None}
            if len(nets) != 1:
                raise ValueError(f"unconnected item with unreadable net: {v.get('description')}")
            net = nets.pop()
            out[rename.get(net, net)] += 1
        return out

    def groups(report: dict, root: Any, board: Path, nets: set[str]) -> dict[str, net_groups.NetGroups]:
        counts = per_net(report, root, False, {}, True)
        return net_groups.groups_of(root, {n: counts[n] for n in nets}, refill=None if labels else board)

    per_net(after, fresh, True, {})  # only to list drc_excluded
    if cleared and unconnected is not None:
        net_of = _uuid_nets(fresh)
        for v in after["unconnected_items"]:
            nets = sorted({net_of.get(u) for u in _item_uuids(v)} - {None})
            if set(nets) & cleared:
                unconnected.append({"nets": nets, "description": v.get("description", ""), "items": _item_uuids(v)})
    u0, u1 = per_net(plain0, before_root, False, net_map, True), per_net(plain1, fresh, False, {}, True)
    pads0, pads1 = _pad_nets(before_root), _pad_nets(fresh)
    joined = Counter(net_map.values())
    for to in joined:  # one more cluster only when the new net keeps one of its own pads
        joined[to] += any(nets == {to} and pads1.get(k) == {to} for k, nets in pads0.items())
    for net in sorted(set(u1) - cleared):
        if u1[net] > u0[net] + max(joined[net] - 1, 0):
            return (f"net {net!r} has more unconnected items", f"DRC unconnected {net}", u0[net], u1[net]), excluded
    if still := {n for n in u1 if u1[n]} - cleared:  # as many as before may still hide one that opened (issue 610)
        old = {n for n in _named_nets(before_root) if net_map.get(n, n) in still}
        known = net_groups.renamed(groups(plain0, root0, src, old), net_map)
        for found in net_groups.opened(known, groups(plain1, root1, new, still))[:1]:
            return (f"net {found['net']!r}: {found['text']}", f"DRC unconnected {found['net']}", found["before"], found["after"]), excluded
    losses: list[dict] = []
    if swapped or renetted:  # an added part alone cannot take a connection away: it lies off the board
        with tempfile.TemporaryDirectory(prefix="without_copper_") as d:
            base, base_root, base_report = src, before_root, before
            if gone:  # what the listed copper alone joined is the loss the caller asked for; any other loss counts
                base = checkpoint.copy_project(src, Path(d) / "base", skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES)
                base_root = _parse(base)
                _drop_copper(base_root, gone)
                write_layer.save(base_root, base)
                base_report = run(base)
                net_groups.refuse_ignored(base_report, new.name)
            problem = _broken_problem(base, new, base_root, fresh, base_report, after, net_map, added | swapped, renetted,
                                      swapped, accepted or set(), losses)
        if problem:
            return problem, excluded
    if routing is not None:
        routing += _needs_routing(fresh, after, labels, cleared) + losses
    return None, excluded


def _links(report: dict, root: Any) -> Counter:
    """Unconnected items per net of a report on the board ``root``."""
    net_of = _uuid_nets(root)
    out: Counter = Counter()
    for v in report["unconnected_items"]:
        nets = {net_of.get(u) for u in _item_uuids(v)} - {None}
        if len(nets) != 1:
            raise ValueError(f"unconnected item with unreadable net: {v.get('description')}")
        out[nets.pop()] += 1
    return out


def _broken_problem(
    src: Path, new: Path, before_root: Any, fresh: Any, before: dict, after: dict, net_map: dict[str, str],
    changed_refs: set[str], renetted: set[tuple[str, str]], swapped: set[str], accepted: set[str], losses: list[dict],
) -> tuple[str, str, Any, Any] | None:
    """Issue 822: every two pads that were joined before and that the import neither added, swapped nor renetted are still
    joined, told pad by pad from the joined copper of the source and of the revision (``net_groups``). A net on which that
    cannot be told refuses. A loss is taken only where every changed pad its group held is of a part in ``accepted``, and
    there is one; it goes to ``losses``. ``src`` and its board and report are the source without the copper the caller
    had removed."""
    drc_compare.refuse_cut_lists(before, src, kinds=("unconnected_items",))
    drc_compare.refuse_cut_lists(after, new, kinds=("unconnected_items",))
    count0, count1 = _links(before, before_root), _links(after, fresh)
    changed = {(_reference_of(fp), str(pad.values[0])) for root in (before_root, fresh) for fp in root.children
               if fp.name == "footprint" and _reference_of(fp) in changed_refs
               for pad in fp.children if pad.name == "pad" and pad.values} | renetted
    skip = {f"{ref} pad {number or '(no number)'}" for ref, number in changed}
    # pad by pad, not by (reference, number): several pads of a footprint may share a number
    kept = [net_name(pad) for fp in before_root.children if fp.name == "footprint" for pad in fp.children
            if pad.name == "pad" and pad.values and (_reference_of(fp), str(pad.values[0])) not in changed]
    for net in sorted(count1):
        old = {n for n in _named_nets(before_root) if net_map.get(n, n) == net}
        if sum(1 for name in kept if name in old) < 2:
            continue  # no two pads that could have come apart
        was = net_groups.renamed(net_groups.groups_of(before_root, {n: count0[n] for n in old}, refill=src), net_map)[net]
        now = net_groups.groups_of(fresh, {net: count1[net]}, refill=new)[net]
        if count1[net] <= was.links and not was.foreign and not now.foreign and was.content == now.content:
            continue  # the same copper as before
        splits, why = net_groups.split_pads(was, now, skip)
        if why:
            return (f"net {net!r}: whether its pads stayed joined cannot be told: {why}",
                    f"DRC unconnected {net}", was.links, now.links)
        for parts, held in splits:
            refs = sorted({label.split(" pad ")[0] for label in held}, key=_natural_key)
            if refs and set(refs) <= accepted:
                losses.append({"net": net, "no_longer_joined": parts, "was_joined_through": held})
                continue
            apart = " and ".join(", ".join(part) for part in parts)
            through = f" (they were joined in a group that held {', '.join(held)})" if held else ""
            hint = (f"; propose again with accept_broken_by={refs} if that is meant" if refs and set(refs) <= swapped else
                    "; join those pads with add_traces first, then run propose_schematic_import again")
            return (f"net {net!r}: pads that were joined are not any more: {apart}{through}{hint}",
                    f"DRC unconnected {net}", "joined", parts)
    return None


def _needs_routing(fresh: Any, report: dict, labels: dict[str, str], cleared: set[str]) -> list[dict]:
    """Issue 822: every unconnected item KiCad reports on the revision on a net that has a pad of ``labels`` (added, swapped
    or renetted) or that lost copper on purpose: the two ends as KiCad names them and the changed pads among them."""
    net_of = _uuid_nets(fresh)
    nets = {net_of[u] for u in labels if net_of.get(u)} | cleared
    out = []
    for v in report["unconnected_items"]:
        uuids = _item_uuids(v)
        on = sorted({net_of.get(u) for u in uuids} - {None})
        if set(on) & nets:
            out.append({"net": on[0], "pads": sorted({labels[u] for u in uuids if u in labels}),
                        "ends": [str(i.get("description", "")) for i in v["items"]]})
    return sorted(out, key=lambda r: (r["net"], r["pads"], r["ends"]))


def _drc_without_pads(
    board: Path, pad_uuids: set[str], out_dir: Path, timeout: float | None = None, removed: set[str] | None = None
) -> tuple[dict, Any]:
    """kicad-cli DRC, and the parsed board it ran on, of a copy of ``board`` (saved through the write layer in ``out_dir``) whose pads in
    ``pad_uuids`` have no net, so its unconnected items per net join only the other pads (issue 359); those in ``removed``
    are not in the copy at all (issue 822)."""
    removed = removed or set()
    root = _parse(board)
    for fp in root.children:
        if fp.name != "footprint":
            continue
        for pad in fp.children:
            uid = pad.find("uuid") if pad.name == "pad" else None
            if uid is not None and uid.values and str(uid.values[0]) in pad_uuids:
                pad.children[:] = [c for c in pad.children if c.name != "net"]
        fp.children[:] = [c for c in fp.children
                          if c.is_atom or c.name != "pad" or raw_geometry.direct_uuid(c) not in removed]
    out_dir.mkdir()  # no project file: unconnected items do not depend on rules, and every severity is reported
    write_layer.save(root, out_dir / board.name)
    return kicad_cli.run_drc(out_dir / board.name, timeout=timeout), root


def _named_nets(root: Any) -> set[str]:
    return set(_uuid_nets(root).values()) | {n for nets in _pad_nets(root).values() for n in nets if n}


def _drop_net_numbers(root: Any) -> None:
    """A KiCad 10 board names pad nets as ``(net "name")``: undo the ``(net N "name")`` pad form that
    ``assign_nets_from_netlist`` writes, so one form remains (issue 239; the table is not saved, issue 226)."""
    for fp in root.find_all("footprint"):
        for pad in fp.find_all("pad"):
            net = pad.find("net")
            if net is not None and len(net.values) == 2:
                net.children[:] = [write_layer.string(net_node_name(net, net_table(root)))]


def _rename_copper(root: Any, net_map: dict[str, str]) -> None:
    """Move every top-level segment, arc, via and zone on an old net of ``net_map`` to its new net
    (issue 347), through the node list: ``(net N ...)`` takes the new net's number from the table the
    netlist assignment left, ``(net "name")`` and ``(net_name ...)`` the new name."""
    if not net_map:
        return
    number = {name: num for num, name in net_table(root).items()}
    for n, old in _copper_items(root, set(net_map)):
        new = net_map[old]
        net = n.find("net")
        if net is not None and net.values and isinstance(net.values[0], str):
            write_layer.set_string(net, 0, new)
        elif net is not None and net.values:
            if new not in number:
                raise checkpoint.Failed("error", f"net {new!r} has no number in the net table: nothing was written")
            write_layer.set_number(net, 0, number[new])
            if len(net.values) > 1:
                write_layer.set_string(net, 1, new)
        nn = n.find("net_name")
        if nn is not None and nn.values:
            write_layer.set_string(nn, 0, new)


def _renamed_problem(fresh: Any, plan: dict) -> tuple[str, str, Any, Any] | None:
    """The first top-level copper item still on an old net of the plan's map (issue 347)."""
    try:
        left = _copper_on_nets(fresh, set(plan.get("net_map", {})))
    except RawGeometryError as exc:  # unreadable is a refusal, never a pass (P9)
        return f"the copper nets cannot be read: {exc}", "renamed copper", "readable nets", str(exc)
    if left:
        return f"copper still on a renamed net: {left[0]}", "renamed copper", "the new net", left[0]
    return None


def _remove_stale_nets(root: Any, plan: dict) -> None:
    """Drop the top-level ``(net N "name")`` declarations the plan proved unused (issue 69), by
    identity, through the node list (the write layer's low-level path)."""
    gone = {(num, name) for name, num in plan["stale_nets"].items()}
    drop = [
        n for n in root.children
        if n.name == "net" and len(n.values) > 1 and (_net_number(n), str(n.values[1])) in gone
    ]
    if len(drop) != len(gone):
        raise checkpoint.Failed(
            "error", f"expected to remove {len(gone)} orphaned net declaration(s) and found {len(drop)}: nothing was written"
        )
    ids = {id(n) for n in drop}
    root.children[:] = [c for c in root.children if id(c) not in ids]


def _dangling_net_reference(fresh: Any) -> str | None:
    """The first top-level copper item whose ``(net N)`` names a number the net table no longer declares."""
    known = {_net_number(n) for n in fresh.children if n.name == "net"} | {0}
    for n in fresh.children:
        if n.name in ("segment", "arc", "via", "zone"):
            ref = n.find("net")
            # (net "name") (KiCad 10) cannot dangle: it names no number
            if ref is not None and len(ref.values) == 1 and not isinstance(ref.values[0], str) and _net_number(ref) not in known:
                return f"{n.name} refers to net {ref.values[0]}"
    return None


# --- footprint swap (issue 348) ---------------------------------------------------------
# What KiCad's BOARD::ExchangeFootprint keeps when "update PCB from schematic" replaces a footprint, ported
# as behaviour: position, orientation, side, locked state, the footprint uuid, path, sheetname, sheetfile,
# component class and the fields; the matched pads keep their uuid. Everything else (pads, graphics, zones,
# attributes but the per-instance flags, 3D models, clearance settings, descr, tags) comes from the library.
# Pad nets then come from the netlist (assign_nets_from_netlist), never copied by pad number; path, sheetname and sheetfile
# of a part with a symbol are then set from the netlist too (_sync_sheets).
_SWAP_KEEP = ("layer", "uuid", "at", "locked", "placed", "path", "sheetname", "sheetfile", "component_classes", "property", "units")
_SWAP_LIB_SKIP = ("version", "generator", "generator_version", "layer", "uuid", "at", "locked", "placed", "property", "tedit", "group")

def _swap_lib_ok() -> frozenset[str]:
    """What a swap may copy from a library footprint; zones, dimensions and images are stored
    board-absolute in a .kicad_pcb and are refused (lazy: footprint_library_diff imports this module)."""
    from boardproof import footprint_library_diff as fld

    return (fld._GRAPHICS - {"zone", "dimension", "image"}) | fld._SETTINGS | fld._IGNORED | {"tedit", "group", "embedded_files"}


_SWAP_RAW = ("at", "layer", "uuid", "path", "sheetname", "sheetfile", "locked")


def _is_field_text(c: Any) -> bool:  # KiCad 7 form of the Reference and Value fields
    return c.name == "fp_text" and bool(c.values) and str(c.values[0]) in ("reference", "value")


def _swap_footprint(fp: Any, spec: dict, lib: Any) -> None:
    """Exchange ``fp``'s library body for ``lib``'s, in place (the node keeps its place in the board)."""
    from boardproof import footprint_library_diff as fld
    from boardproof import footprint_library_update as flu

    _shift_at(fp, spec)  # issue 433: the aligned (at ...); every later step reads it from here
    at = fp.find("at")
    pos = (float(at.values[0]), float(at.values[1]))
    frame = float(at.values[2]) if len(at.values) > 2 else 0.0
    old_uuid: dict[str, list[Any]] = {}
    for p in fp.children:
        if not p.is_atom and p.name == "pad" and p.values and p.find("uuid") is not None:
            old_uuid.setdefault(str(p.values[0]), []).append(p.find("uuid"))
    new_count = Counter(str(p.values[0]) for p in lib.children if not p.is_atom and p.name == "pad" and p.values)
    instance = [str(c.value) for a in fp.children if not a.is_atom and a.name == "attr" for c in a.children
                if c.is_atom and str(c.value) in fld._INSTANCE_FLAGS]
    head = [c for c in fp.children if c.is_atom or c.name in _SWAP_KEEP or _is_field_text(c)]
    body: list[Any] = []
    for c in lib.children:
        if c.is_atom or c.name in _SWAP_LIB_SKIP or _is_field_text(c):
            continue
        if c.name == "pad":
            new = flu.board_pad(c, frame, pos)
            number = str(new.values[0]) if new.values else ""
            olds = old_uuid.get(number, [])
            if len(olds) == 1 and new_count[number] == 1:  # a one-to-one match keeps its uuid, as KiCad does
                new.append(copy.deepcopy(olds[0]))
            else:
                flu._fresh_uuid(new)
        elif c.name == "attr":
            flags = [str(v.value) for v in c.children if v.is_atom and str(v.value) not in fld._INSTANCE_FLAGS]
            new = write_layer.SExp.list("attr", *[write_layer.symbol(f) for f in [*flags, *instance]])
        else:
            new = copy.deepcopy(c)
            flu._to_board(new, frame, pos)
            if flu._is_graphic(new) or new.name == "zone":
                flu._fresh_uuid(new)
        body.append(new)
    if instance and not any(n.name == "attr" for n in body):
        body.insert(0, write_layer.SExp.list("attr", *[write_layer.symbol(f) for f in instance]))
    fp.children[:] = head + body
    write_layer.set_string(fp, 0, spec["schematic"])
    for prop in fp.children:
        if not prop.is_atom and prop.name == "property" and property_parts(prop)[0] == "Footprint":
            write_layer.set_string(prop, 1 + property_parts(prop)[2], spec["schematic"])


def _raw_tokens(fp: Any) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for name in _SWAP_RAW:  # direct children only: a pad's own (uuid) may come before the footprint's
        nodes = [c for c in fp.children if not c.is_atom and c.name == name]
        out[name] = " ".join(write_layer.serialise(n, compact=True) for n in nodes) or None
    return out


def _lib_pads(file: str) -> list[str]:
    return sorted(str(p.values[0]) for p in write_layer.load(file).children if p.name == "pad" and p.values)


def _drop_copper(root: Any, gone: set[str]) -> None:
    """Remove the top-level tracks, arcs and vias with a uuid in ``gone`` (issue 431; dangling_copper's removal)."""
    drop = {id(n) for n in root.children if not n.is_atom and n.name in _COPPER_ITEMS and raw_geometry.direct_uuid(n) in gone}
    if len(drop) != len(gone):
        raise checkpoint.Failed("error", f"expected to remove {len(gone)} copper item(s) and found {len(drop)}: nothing was written")
    root.children[:] = [c for c in root.children if id(c) not in drop]


def _swap_all(pcb: Path, swaps: list[dict], gone: set[str] | None = None) -> dict:
    """Apply every planned swap on the raw board and save it through the write layer. Returns the facts and
    the raw kept tokens from before, for the self-check."""
    out: dict = {"facts": {}, "kept": {}}
    if not swaps:
        return out
    root = write_layer.load(pcb)
    facts = _footprint_facts(root)
    for spec in swaps:
        ref = spec["reference"]
        fps = [n for n in root.children if n.name == "footprint" and _reference_of(n) == ref]
        if len(fps) != 1:
            raise checkpoint.Failed("error", f"{ref}: held by {len(fps)} footprints, nothing was written")
        expected = copy.deepcopy(fps[0])
        _shift_at(expected, spec)  # the self-checks compare against the aligned (at ...)
        out["facts"][ref] = {**facts[ref], "at": [float(v) for v in expected.find("at").values[:2]]}
        out["kept"][ref] = {"raw": _raw_tokens(expected), "schematic": spec["schematic"], "pads": _lib_pads(spec["file"])}
        _swap_footprint(fps[0], spec, write_layer.load(spec["file"]))
    if gone:
        _drop_copper(root, gone)
    write_layer.save(root, pcb)
    return out


def _swap_problem(fresh: Any, kept: dict, gone: set[str] | None = None) -> tuple[str, str, Any, Any] | None:
    """Each swapped footprint, read raw: its kept tokens (at, layer, uuid, locked; the sheet ones and the path only without a symbol, see ``_sheets_problem``) unchanged
    and the library's pad numbers; no copper planned for removal is left (issue 431)."""
    left = sorted(raw_geometry.direct_uuid(n) for n in fresh.children
                  if not n.is_atom and n.name in _COPPER_ITEMS and raw_geometry.direct_uuid(n) in (gone or set()))
    if left:
        return "conflicting copper planned for removal is still on the board", "copper removal", [], left
    for ref, want in sorted(kept.items()):
        fps = [n for n in fresh.children if n.name == "footprint" and _reference_of(n) == ref]
        if len(fps) != 1:
            return f"{ref}: {len(fps)} footprints after the swap", f"footprint:{ref}", 1, len(fps)
        got = _raw_tokens(fps[0])
        for name in _SWAP_RAW:
            if name in want["raw"] and got[name] != want["raw"][name]:
                return f"{ref}: raw ({name} ...) changed by the swap", f"footprint:{ref} ({name} ...)", want["raw"][name], got[name]
        pads = sorted(str(p.values[0]) for p in fps[0].children if not p.is_atom and p.name == "pad" and p.values)
        if pads != want["pads"]:
            return f"{ref}: pads differ from {want['schematic']}", f"footprint:{ref} pads", want["pads"], pads
    return None


def _swap_net_problem(tmp_pcb: Path, refs: set[str]) -> tuple[str, str, Any, Any] | None:
    """Issue 432: KiCad gives a track that touches only one pad that pad's net on load, so a foreign track under a
    swapped footprint's new pad is no short in DRC but a different net than the file says. Every item touching a
    swapped footprint's pads (or not proven clear of them) must keep its written net in a kicad-cli save."""
    from boardproof import net_propagation

    if not refs:
        return None
    root = write_layer.load(tmp_pcb)
    pads = [p for f in raw_geometry.read_footprints(root, refs) for p in f.pads if p.carries_copper]
    layers = [n for n, _ in raw_geometry.board_copper_layers(root) or ()]
    ids = {raw_geometry.direct_uuid(n) for n in root.children
           if not n.is_atom and n.name in _COPPER_ITEMS and any(_touches(n, p, layers) is not False for p in pads)}
    check = net_propagation.check_written(tmp_pcb, ids - {None})
    if check["ok"]:
        return None
    return (f"copper at a swapped footprint takes another net in KiCad: {check['reason']}", "net propagation",
            "the written net", check["net_differences"])


def _verify_revision(tmp: Path, state: dict) -> dict:
    """Verify from a fresh parse of the saved file, never the in-memory tree."""
    tmp_pcb: Path = state["pcb"]
    try:
        fresh = _parse(tmp_pcb)
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(
            f"CRITICAL: imported file failed to re-parse: {exc}",
            [checkpoint.mismatch(tmp_pcb.name, "board", "a board that parses", str(exc))],
        ) from exc
    problem = _verify(fresh, state["before"], state["present"], state["plan"], state["before_facts"])
    problem = problem or _pin_data_problem(fresh, state["plan"]["netlist"])
    problem = problem or _fields_problem(fresh, state["plan"], state["sync"])
    problem = problem or _sheets_problem(fresh, state["plan"], state["before_sheets"])
    problem = problem or _renamed_problem(fresh, state["plan"])
    problem = problem or _swap_problem(fresh, state.get("swapped", {}), state.get("gone"))
    problem = problem or _swap_net_problem(tmp_pcb, {s["reference"] for s in state["plan"]["swaps"]})
    problem = problem or _split_net_problem(tmp_pcb, state["src"], state["plan"])
    excluded: list[dict] = []
    unconnected: list[dict] = []
    routing: list[dict] = []
    if not problem:
        added = {f["reference"] for f in state["plan"]["footprints"]}
        net_map = state["plan"].get("net_map", {})
        # a renetted pad whose copper moves with it is compared, not left out (issue 347)
        renetted = {(r["reference"], str(r["pad"])) for r in state["plan"]["renetted"] if r["board_net"] not in net_map}
        try:
            problem, excluded = _drc_problem(
                state["src"], tmp_pcb, fresh, added, renetted, net_map, parity=bool(state["plan"]["swaps"]),
                timeout=state.get("timeout"),
                cleared={c["net"] for c in state["plan"].get("conflicting_copper", [])}, unconnected=unconnected,
                swapped={w["reference"] for w in state["plan"]["swaps"]}, accepted=state.get("accepted"), routing=routing,
                gone=state.get("gone"),
            )
        except checkpoint.Failed:
            raise  # a list KiCad cut: incomplete, with its own reason
        except Exception as exc:  # noqa: BLE001 - unreadable means refuse, never pass (P9)
            problem = (f"the DRC check could not be read: {exc}", "kicad-cli DRC", "a readable report", str(exc))
    if problem:
        reason, item, expected, actual = problem
        raise checkpoint.NotVerified(
            f"CRITICAL: {reason}", [checkpoint.mismatch(tmp_pcb.name, item, expected, actual)]
        )
    return {"plan": state["plan"], "drc_excluded": excluded, "unconnected_after_removal": unconnected, "needs_routing": routing}


def _confirm_lists(plan: dict, detail: bool) -> dict:
    """The lists of a confirm answer (issue 261): ``footprints_added`` and ``nets`` are cut to the first 20
    without ``detail`` (``*_count`` says how many), ``already_present`` is counted only; mismatches, orphans,
    renetted and the removed stale nets stay full. The verification already ran on the full plan."""
    added = [{k: f[k] for k in ("reference", "library_id", "source", "staging_at")} for f in plan["footprints"]]
    nets = plan["nets"]
    out: dict[str, Any] = {
        **output_detail.listing("footprints_added", added, detail),
        **output_detail.counted("already_present", plan["already_present"], detail),
    }
    for key in ("footprint_mismatches", "orphans", "renetted"):
        out.update(output_detail.listing(key, plan[key], True))
    out.update(output_detail.listing("stale_nets_removed", sorted(plan["stale_nets"]), True))
    out.update(_not_linked_listing(plan))
    out.update(_issue_lists(plan))
    out.update(_difference_listing(plan, detail))
    out.update(_change_listing(plan, detail))
    out.update(_swap_listing(plan))
    out.update(staging=plan["staging"], nets=nets if detail else dict(list(nets.items())[: output_detail.LIMIT]), net_count=len(nets))
    if not detail and len(nets) > output_detail.LIMIT:
        out["nets_truncated"] = True
    if not detail:
        out["detail_note"] = "already_present is counted only. " + output_detail.DETAIL_NOTE
    return out


@drc_compare.names_checks_off(links=True)
def confirm_schematic_import(
    pcb_path: str | Path,
    revision_token: str,
    *,
    netlist_exporter: NetlistExporter | None = None,
    detail: bool = False,
    time_limit_s: float | None = None,
) -> dict:
    """Apply a proposal: build the revision, reload it fresh, verify footprints,
    raw positions and every pad net against the kicad-cli netlist, then rename
    it into place. Any unresolved footprint fails the whole confirm and nothing
    is written. The token is consumed only by success, by detected source
    drift or by a stale plan (the re-plan's hash differs); every other failure leaves it usable.
    ``time_limit_s`` limits each kicad-cli DRC run, clamped as in verify_board (issue 399)."""
    from boardproof.verify_board import time_limit

    limit, limit_note = time_limit(time_limit_s)
    src = Path(pcb_path)
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    sch = Path(entry["sch"])
    out_dir = Path(entry["out_dir"])
    problem = _output_dir_problem(src, out_dir)
    if problem:
        return {"status": "error", "reason": problem}

    built = _build_revision(src, sch, {**entry, "time_limit_s": limit}, out_dir, netlist_exporter)
    if built["status"] != "built":
        if built.get("stale"):  # the proposal can no longer match: spend it, re-propose
            _PENDING.spend(revision_token)
        return built
    _PENDING.spend(revision_token)
    plan = built["plan"]
    todo = built["needs_routing"]
    unfinished = (f"NOT FINISHED: somebody has to route what needs_routing lists ({len(todo)} entries); " if todo else "")
    kept = plan["pads_not_in_netlist"]
    if kept:
        unfinished += (f"NOT AS THE SCHEMATIC: {len(kept)} pad(s), listed in pads_not_in_netlist, keep a net that the netlist "
                       "does not give them; KiCad's Update PCB from Schematic would clear it; ")
    result = {
        "status": "imported",
        **({"attention": _first_lines(plan)} if plan["zones_to_refill"] or plan["pads_held"] else {}),
        "apply_revision": built["apply_revision"],
        "output_pcb": str(out_dir / src.name),
        **_confirm_lists(plan, detail),
        **output_detail.listing("needs_routing", todo, True),
        "drc_excluded": {"count": len(built["drc_excluded"]), "items": built["drc_excluded"]},
        "verified": (
            "reloaded from disk: footprint set, raw positions, the net of every pad the kicad-cli netlist names, its "
            "pinfunction and pintype equal that netlist (added and swapped footprints have no other net"
            + ("; the pads in pads_not_in_netlist keep a net it does not give them" if kept else "")
            + ("; the pads in pads_held keep their old net" if plan["pads_held"] else "") + "); the synced footprints' Value, field values, dnp, exclude_from_bom and (where the sheets state it) exclude_from_pos_files equal the netlist, "
            "their other properties changed only in value; the sheet name, sheet file and path of every footprint with a symbol equal the netlist (but those in sheet_values_kept), "
            "the others and the rule areas are unchanged; kicad-cli DRC before and after: no new error, and "
            + ("the unconnected items and accepted losses that needs_routing lists" if todo else "no new unconnected item")
        ),
        "note": (
            _first_lines(plan) + unfinished +
            ("" if _norm(sch) == _norm(src.with_suffix(".kicad_sch")) else
             f"The schematic read is not the board's own: the revision holds the project's {src.with_suffix('.kicad_sch').name} "
             "unchanged, so a check of the revision compares it with that sheet. ") +
            "footprints are staged, not placed; placement, rules and outline are separate steps. "
            "This is not a routing or done claim: only verify_board produces one."
        ),
        **({"notes": [limit_note]} if limit_note else {}),
    }
    from boardproof import field_check

    if not plan.get("remove_conflicting_copper"):
        return field_check.board_notice(result, str(out_dir / src.name))
    from boardproof import net_propagation

    items = built["unconnected_after_removal"]
    result["unconnected_after_removal"] = {"count": len(items), "items": items}
    # issue 429: KiCad's net for the revision's copper, checked after the write that removed copper
    return field_check.board_notice(net_propagation.with_net_check(result, src, out_dir / src.name), str(out_dir / src.name))
