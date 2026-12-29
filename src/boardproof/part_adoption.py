"""Adopt parts into a project-local library: symbol, footprint and 3D model, with gate checks.

Contract: build ticket 38. ``fetch_part_assets`` (``sourcing/asset_fetch.py``) and
``resolve_jlcpcb_assets`` give the assets of a part somewhere on disk; nothing put them into the
project's own library and fixed the references. This module does, as a checkpointed pair
(docs/ARCHITECTURE.md decision 4; the shared helper in ``boardproof.checkpoint``):

``propose_adopt_parts`` writes nothing. For a LIST of parts it reads every asset, lists what each
part would add and every problem it has, and returns a ``revision_token``. One rejected part
rejects the whole proposal (no token): a half-adopted batch is not a state anyone asked for.
A part may ask for two more checks, ``expected`` dimensions and ``check_model`` (``boardproof.part_checks``).
``confirm_adopt_parts`` builds a NEW project revision beside the source (the source is never
touched): the symbols go into ``<library_dir>/<library_name>.kicad_sym``, the footprints into
``<library_name>.pretty``, the model files into ``<library_name>.3dshapes``, both library tables
gain a ``${KIPRJMOD}``-relative row (``toolsets.library._register_one``), every footprint's
``(model ...)`` path is rewritten to ``${KIPRJMOD}/...`` and every symbol gets the properties
Footprint, Datasheet, LCSC, Source (name and version) and License. The revision is verified from
a fresh reload and moved into place only when every check passes.

What is machine-checked (each per part, fail closed; ``fail`` and ``incomplete`` both keep the
revision out of place):

- ``model_path_project_relative``: the saved footprint's model path starts with ``${KIPRJMOD}/``,
  has no ``..``, no ``$`` variable, no drive, and no symlink escape, and lies in the library's
  ``.3dshapes`` folder inside the project;
- ``model_file_present``: that path resolves, in the revision, to a non-empty file;
- ``mandatory_properties``: Footprint (naming a footprint that exists in a library the project's
  fp-lib-table lists), Datasheet, LCSC (equal to the part's id), Source (with a version) and
  License are set and not empty on the saved symbol;
- ``side_view_render``: ``kicad-cli pcb render --side front`` of a scratch board that carries the
  adopted footprint, once with and once without its model. The model must add a silhouette above
  the board's top face (at least 0.1 mm, or 2 px where the image cannot resolve that) and none
  below the bottom face. A render that cannot run or be read is ``incomplete``, never clean. A
  silhouette that touches the image edge is clipped: its figure is reported as
  ``body_above_board_at_least_mm`` (or ``..._below_...``) with ``..._clipped`` true, never as a
  measurement under ``body_above_board_mm``.
- a footprint without pads is rejected at the proposal (nothing to match the symbol's pins to).

Named limits: the render check sees the HEIGHT profile of the body in the side view only. A model
shifted along the board's plane, rotated about the vertical axis, or mirrored in X or Y still
passes it; the saved ``top`` render and the ``front`` renders in ``adoption_evidence/`` are for a
human to look at, and no verdict rests on them. The model's own geometry (a STEP or WRL file
that is valid but the wrong part) is not judged. The licence text is the caller's claim, not
looked up. A failed or incomplete confirm leaves no evidence images behind (the revision is
removed with them); the result carries the measured figures.

Every position or size read here comes from the raw S-expression (``(at ...)``, ``(size ...)``),
never from ``kicad_tools`` convenience properties (CLAUDE.md hard rule 2); every file is saved
through the write layer (rule 1).
"""

from __future__ import annotations

import math
import os
import re
import shutil
import struct
import subprocess
import tempfile
import time
import zlib
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from kicad_tools.schema import PCB
from kicad_tools.sexp import SExp

from boardproof import checkpoint, part_checks, raw_geometry, sheet_tree, spec_check, write_layer
from boardproof import footprint_courtyard as courtyard
from boardproof import verify_board as gate
from boardproof.toolsets import library as lib

DEFAULT_LIBRARY = "project_parts"
DEFAULT_LIBRARY_DIR = "lib"
MANDATORY = ("Footprint", "Datasheet", "LCSC", "Source", "License")
MODEL_SUFFIXES = (".step", ".stp", ".wrl")
EVIDENCE_DIR = "adoption_evidence"
URI_PREFIX = "${KIPRJMOD}/"
MIN_RISE_MM = 0.1
MAX_SINK_MM = 0.1
# What MAX_SINK_MM measures: how far the model's silhouette reaches below the board's bottom face
# (the render with the model against the bare board). On an SMD part nothing may: a lead below the
# slab means the model is upside down or offset in Z. A footprint with plated thru_hole pads has
# pin tails that legitimately stand out below the bottom face, from 0.3 mm (a radial capacitor) to
# 8 mm (a vertical TO-220), so the depth says nothing there. What tells a tail from a shifted body
# is its width: a tail is narrow (it fits in its pad), a body is wide. For such a footprint the
# widest row of the silhouette below the bottom face may be as wide as the footprint's own thru_hole
# pads laid side by side along the view axis (the union of their X extents) plus TAIL_MARGIN_MM.
# Not caught: a body that sits on the top face and is shifted down by less than the board's thickness
# (it is still inside the slab), and a connector whose plated tabs and pins are so wide that the bound
# exceeds the shifted body (the Molex 9346520x RJ45 shifted 5 mm: widest row 16.3 mm against 17.3 mm).
TAIL_MARGIN_MM = 0.3
TAIL_MARGIN_PX = 2  # anti-aliasing at the edge of a pin; also the number of stray pixels tolerated
THT_BOARD_MIN_MM = 40.0
MIN_RISE_PX = 2
BOARD_THICKNESS_DEFAULT_MM = 1.6
RENDER_TIMEOUT_S = 120
RENDER_WIDTH, RENDER_HEIGHT = 640, 240

_LCSC = re.compile(r"C\d+")
_LIB_NAME = re.compile(r"[A-Za-z0-9_.-]+")
_BAD_FILE_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_VERSION = re.compile(r"\d")
_NOT_SET = ("", "~")

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())

_DRIFT = (
    "the project (or one of the part files the proposal read) changed since the proposal was made: "
    "re-run propose_adopt_parts"
)

# ---------------------------------------------------------------------------- raw readers


def _children(node: SExp, name: str) -> list[SExp]:
    return [c for c in node.children if not c.is_atom and c.name == name]


def _floats(node: SExp | None) -> list[float] | None:
    if node is None:
        return None
    try:
        return [float(v) for v in node.values]
    except (TypeError, ValueError):
        return None


def _properties(symbol: SExp) -> dict[str, str]:
    """``{key: value}`` of the symbol's own ``(property "Key" "Value" ...)`` nodes, last one
    wins as in KiCad."""
    out: dict[str, str] = {}
    for prop in _children(symbol, "property"):
        key, value, _private = sheet_tree.property_parts(prop)
        if prop.get_string(0) is not None:  # a property with no atoms has no key
            out[key] = value
    return out


def _pins(symbol: SExp) -> list[tuple[str, str]]:
    """``(number, name)`` of every pin of the symbol and its unit sub-symbols, sorted."""
    pins: list[tuple[str, str]] = []

    def walk(node: SExp) -> None:
        for child in node.children:
            if child.is_atom:
                continue
            if child.name == "pin":
                number, name = child.find("number"), child.find("name")
                pins.append(
                    (
                        number.get_string(0) if number is not None else "",
                        name.get_string(0) if name is not None else "",
                    )
                )
            elif child.name == "symbol":
                walk(child)

    walk(symbol)
    return sorted((str(n), str(m)) for n, m in pins)


_PAD_TYPES = {"thru_hole", "smd", "connect", "np_thru_hole"}


def _pad_number_and_type(pad: SExp) -> tuple[str, str]:
    """Read by position: KiCad writes ``(pad "<number>" <type> <shape> ...)`` with the number always
    quoted ("" when empty). A raw pad whose first token is a pad type and whose second is not has no
    number (issue 454), so ``(pad smd rect ...)`` is an unnumbered smd pad, never pad number smd."""
    first, second = str(pad.get_string(0)), str(pad.get_string(1))
    if first in _PAD_TYPES and second not in _PAD_TYPES:
        return "", first
    return first, second


def _pad_numbers(footprint: SExp) -> list[str]:
    return sorted(_pad_number_and_type(p)[0] for p in _children(footprint, "pad"))


_SHIELD_PAD = re.compile(r"(SH|SHD|SHLD|SHIELD|SHELL|MH|MP|MT|MOUNT|MOUNTING|MECH|CASE)[_-]?\d*", re.IGNORECASE)


def _pin_records(symbol: SExp) -> list[dict]:
    """Raw ``(pin ...)`` nodes of the symbol and its units: number, name and the ``(alternate ...)``
    names, read from the S-expression."""
    out: list[dict] = []

    def walk(node: SExp) -> None:
        for child in node.children:
            if child.is_atom:
                continue
            if child.name == "pin":
                number, name = child.find("number"), child.find("name")
                out.append(
                    {
                        "number": str(number.get_string(0)) if number is not None else "",
                        "name": str(name.get_string(0)) if name is not None else "",
                        "alternates": [str(a.get_string(0)) for a in _children(child, "alternate")],
                        # KiCad parseSymbolPin: the type is the first token; hidden is (hide yes) or
                        # the bare pre-2024 hide atom
                        "type": str(child.get_string(0)),
                        "hidden": any(c.is_atom and str(c.value) == "hide" for c in child.children)
                        or any(str(h.get_string(0)) == "yes" for h in _children(child, "hide")),
                    }
                )
            elif child.name == "symbol":
                walk(child)

    walk(symbol)
    return out


def _pad_records(footprint: SExp) -> list[tuple[str, str]]:
    """``(number, pad type)`` of every raw ``(pad ...)`` of the footprint."""
    return [_pad_number_and_type(p) for p in _children(footprint, "pad")]


def _pin_pad_comparison(symbol: SExp, footprint: SExp) -> dict:
    """Compare the symbol's pin numbers with the footprint's pad numbers, read from the raw
    ``(pin ...)`` and ``(pad ...)`` nodes. A pad number that several pads share (stacked pads) and a
    pin number that several pins share are one number. Unmatched pads that cannot carry a signal
    (non-plated holes, unnumbered pads) and plated pads with a shield or mounting name are listed as
    mechanical, not as errors; a named plated pad may still carry a signal or ground (confirm warns). ``verdict``: ``match``, ``match_with_mechanical_pads`` or ``mismatch`` (a pin without a
    pad or a numbered pad without a pin)."""
    pins: dict[str, dict] = {}
    for rec in _pin_records(symbol):
        slot = pins.setdefault(rec["number"], {"names": [], "alternates": [], "types": [], "hidden": False})
        if rec["type"] not in slot["types"]:
            slot["types"].append(rec["type"])
        slot["hidden"] = slot["hidden"] or rec["hidden"]
        if rec["name"] not in slot["names"]:
            slot["names"].append(rec["name"])
        for alt in rec["alternates"]:
            if alt not in slot["alternates"]:
                slot["alternates"].append(alt)
    pads: dict[str, list[str]] = {}
    for number, kind in _pad_records(footprint):
        pads.setdefault(number, []).append(kind)

    def carries_copper(number: str) -> bool:
        return number != "" and any(k != "np_thru_hole" for k in pads.get(number, []))

    matched = [
        {"number": n, "name": "/".join(v["names"]), "alternates": v["alternates"],
         "types": sorted(v["types"]), "hidden": v["hidden"], "pads": len(pads[n])}
        for n, v in sorted(pins.items()) if carries_copper(n)
    ]  # fmt: skip
    pins_without_pad = [
        {
            "number": n,
            "name": "/".join(v["names"]),
            "alternates": v["alternates"],
            "types": sorted(v["types"]),
            "hidden": v["hidden"],
            "reason": "the only pad of this number is a non-plated hole" if n in pads and n != "" else "no pad of this number",
        }
        for n, v in sorted(pins.items()) if not carries_copper(n)
    ]  # fmt: skip
    mechanical: list[dict] = []
    pads_without_pin: list[dict] = []
    for number, kinds in sorted(pads.items()):
        if number in pins:  # matched, or reported at the pin (its only pads are non-plated holes)
            continue
        if all(k == "np_thru_hole" for k in kinds):
            kind = "mounting_hole"
        elif number == "":
            kind = "unnumbered_pad"
        elif _SHIELD_PAD.fullmatch(number):
            kind = "shield_or_mounting_pad"
        else:
            pads_without_pin.append({"number": number, "types": sorted(set(kinds)), "count": len(kinds)})
            continue
        mechanical.append({"number": number, "types": sorted(set(kinds)), "count": len(kinds), "kind": kind})
    if pins_without_pad or pads_without_pin:
        verdict = "mismatch"
    elif mechanical:
        verdict = "match_with_mechanical_pads"
    else:
        verdict = "match"
    return {
        "verdict": verdict,
        "compared": "the symbol's pin numbers with the footprint's pad numbers (raw pin and pad nodes)",
        "pin_numbers": len(pins),
        "pad_numbers": len(pads),
        "matched": matched,
        "pins_without_pad": pins_without_pad,
        "pads_without_pin": pads_without_pin,
        "mechanical_pads": mechanical,
        # A hidden power_in pin joins the global net of its name in KiCad; it counts as a pin like any
        # other and is listed so the user sees the implicit connection.
        "hidden_power_pins": [
            {"number": n, "name": "/".join(v["names"])}
            for n, v in sorted(pins.items()) if v["hidden"] and "power_in" in v["types"]
        ],  # fmt: skip
    }


def _model_nodes(footprint: SExp) -> list[SExp]:
    return _children(footprint, "model")


def _tail_intervals_mm(footprint: SExp) -> list[tuple[float, float]] | None:
    """The X ranges, relative to the footprint origin, covered by its plated through-hole pads (merged
    where they overlap), from the raw ``(at x y [angle])`` and ``(size w h)``; ``None`` when the
    footprint has no ``thru_hole`` pad (``np_thru_hole`` mounting holes carry no pin). A pad turned
    by ``angle`` covers ``|w cos| + |h sin|``. X is the front view's horizontal axis. The pin stands in the hole at ``(at)``, so
    the drill offset and other copper of the pad do not count here on purpose."""
    spans: list[tuple[float, float]] = []
    for pad in _children(footprint, "pad"):
        if _pad_number_and_type(pad)[1] != "thru_hole":
            continue
        at, size = _floats(pad.find("at")), _floats(pad.find("size"))
        if not at or len(at) < 2 or not size:
            continue
        angle = math.radians(at[2]) if len(at) > 2 else 0.0
        half = (abs(size[0] * math.cos(angle)) + abs(size[-1] * math.sin(angle))) / 2
        spans.append((at[0] - half, at[0] + half))
    if not spans:
        return None
    spans.sort()
    merged = [spans[0]]
    for start, end in spans[1:]:
        if start > merged[-1][1]:
            merged.append((start, end))
        else:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
    return merged


def _tail_span_mm(footprint: SExp) -> float | None:
    """The total width of ``_tail_intervals_mm`` (``None`` for an SMD footprint)."""
    intervals = _tail_intervals_mm(footprint)
    return None if intervals is None else sum(hi - lo for lo, hi in intervals)


def _board_width_mm(footprint: SExp) -> float:
    """The width of the scratch board ``_scratch_board`` makes around the footprint."""
    # a through-hole part gets a wider board, which lowers the render's scale. Measured (issue 160):
    # tails up to about 8 mm read the same on 20 and 40 mm, but a 9.5 mm tail is cut off at the image
    # edge on 20 mm (incomplete) and measured on 40 mm; a 0.3 mm tail reads 0.24 on 20 and 0.32 on 40
    smallest = THT_BOARD_MIN_MM if _tail_intervals_mm(footprint) is not None else 20.0
    return max(smallest, math.ceil(2 * _pad_extent(footprint)[0] + 10))


def _model_uri(footprint: SExp) -> str | None:
    nodes = _model_nodes(footprint)
    return nodes[0].get_string(0) if len(nodes) == 1 else None


def _pad_extent(footprint: SExp) -> tuple[float, float]:
    """Largest ``|x|`` and ``|y|`` reach of the pads' copper from the footprint origin (``raw_geometry.pad_ring``: drill offset,
    primitives, trapezoid and every layer included). Raises ``RawGeometryError`` for copper that is not measured."""
    corners = [p for pad in _children(footprint, "pad")
               for p in raw_geometry.pad_ring(raw_geometry.read_pad(pad, (0.0, 0.0), 0.0, "the footprint", None))]
    return max((abs(x) for x, _y in corners), default=0.0), max((abs(y) for _x, y in corners), default=0.0)


# ---------------------------------------------------------------------------- planning


def _clean_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _one_line_problem(label: str, value: str) -> str | None:
    try:
        write_layer.string(value)
    except write_layer.InvalidStringError as exc:
        return f"{label}: {exc}"
    if "\n" in value or "\r" in value:
        return f"{label} holds a line break: it must be one line"
    return None


def _library_names_problem(library_name: Any, library_dir: Any) -> str | None:
    if not isinstance(library_name, str) or not _LIB_NAME.fullmatch(library_name) or library_name in (".", ".."):
        return f"library_name {library_name!r} must be letters, digits, '_', '-' or '.'"
    if not isinstance(library_dir, str) or not library_dir or library_dir.startswith(("/", "\\")):
        return f"library_dir {library_dir!r} must be a folder path relative to the project"
    parts = library_dir.replace("\\", "/").split("/")
    if any(p in ("", ".", "..") or not _LIB_NAME.fullmatch(p) for p in parts):
        return f"library_dir {library_dir!r} must be relative, without '..', and use letters, digits, '_', '-' or '.'"
    return None


def _library_paths(project_dir: Path, library_name: str, library_dir: str) -> dict[str, Path]:
    base = project_dir / Path(*library_dir.replace("\\", "/").split("/"))
    return {
        "symbols": base / f"{library_name}.kicad_sym",
        "footprints": base / f"{library_name}.pretty",
        "models": base / f"{library_name}.3dshapes",
    }


def _one_symbol(path: Path) -> tuple[SExp, SExp] | str:
    try:
        root = write_layer.load(path)
    except Exception as exc:  # noqa: BLE001
        return f"symbol file {path.name} cannot be read: {exc}"
    if root.name != "kicad_symbol_lib":
        return f"{path.name} is not a symbol library (root is ({root.name} ...))"
    symbols = _children(root, "symbol")
    if len(symbols) != 1:
        return f"{path.name} holds {len(symbols)} symbols: pass a file with exactly one"
    return root, symbols[0]


def _one_footprint(path: Path) -> tuple[SExp, str] | str:
    try:
        root = write_layer.load(path)
    except Exception as exc:  # noqa: BLE001
        return f"footprint file {path.name} cannot be read: {exc}"
    if root.name not in ("footprint", "module"):
        return f"{path.name} is not a footprint (root is ({root.name} ...))"
    raw = root.get_string(0)
    # A footprint file carries the bare name; easyeda2kicad writes `<library>:<name>` there. The
    # prefix names the library it came from, never part of a file name: it is dropped here and the
    # change is stated in the proposal (``normalised``).
    name = _bare_footprint_name(raw)
    if not name or _BAD_FILE_CHARS.search(name) or name in (".", ".."):
        return f"footprint name {raw!r} cannot be a file name"
    return root, name


def _bare_footprint_name(raw: str | None) -> str | None:
    if raw and ":" in raw:
        return raw.partition(":")[2]
    return raw


def _pick_model(directory: Path, footprint: SExp) -> Path | str:
    candidates = sorted(p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in MODEL_SUFFIXES)
    if not candidates:
        return f"{directory.name} holds no 3D model ({', '.join(MODEL_SUFFIXES)})"
    named = _model_uri(footprint)
    if named:
        base = re.split(r"[\\/]", named)[-1]
        match = [p for p in candidates if p.name == base]
        if match:
            return match[0]
    if len(candidates) == 1:
        return candidates[0]
    return f"{directory.name} holds {len(candidates)} models and the footprint names none of them: pass model_path"


def _existing_symbols(sym_file: Path) -> dict[str, dict[str, str]] | str:
    """``{symbol name: properties}`` of the library file already in the project, or the reason it
    cannot be read; ``{}`` when there is none."""
    if not sym_file.exists():
        return {}
    try:
        root = write_layer.load(sym_file)
    except Exception as exc:  # noqa: BLE001
        return f"{sym_file.name} in the project cannot be read: {exc}"
    if root.name != "kicad_symbol_lib":
        return f"{sym_file.name} in the project is not a symbol library"
    return {str(s.get_string(0)): _properties(s) for s in _children(root, "symbol")}


def _default_source() -> tuple[str, str] | None:
    """Name and installed version of easyeda2kicad (read from package metadata: the AGPL tool is
    never imported), the source of what ``fetch_part_assets`` produces."""
    try:
        from importlib import metadata

        return "easyeda2kicad", metadata.version("easyeda2kicad")
    except Exception:  # noqa: BLE001
        return None


_PART_KEYS = ("lcsc_id", "symbol_path", "symbol_library_path", "footprint_path", "footprint_dir", "model_path", "model_3d_path", "model_3d_dir",
              "datasheet", "source", "source_version", "license")

# A value of the wrong type used to count as not given, so a call-level licence took its place (issue 638).
_PART_SHAPE = {key: spec_check.may(spec_check.string, null=True) for key in _PART_KEYS} | {
    "expected": spec_check.may(spec_check.anything, null=True),  # part_checks.expected_problem says what is wrong
    "check_model": spec_check.may(spec_check.flag, null=True),
}


def _resolve_model_source(key: str, value: str, project_dir: Path) -> Path | str:
    """Resolve a local model file path or a KiCad variable path (e.g. ``${KICAD10_3DMODEL_DIR}/...``
    or ``${KISYS3DMOD}/...``). Returns the existing file Path or an error string."""
    if "${" in value or "$(" in value:
        from boardproof import model_paths  # here: model_paths reaches toolsets.library, which imports this module
        from boardproof.footprint_proof import _VARIABLE, Unproven

        try:
            resolver = model_paths._Models(project_dir / "_adopt.kicad_pcb", set())
            text = value.replace("\\", "/") if os.sep != "\\" else value
            expanded = _VARIABLE.sub(lambda m: resolver._variable(m[1] if m[1] is not None else m[2]), text)
            if "$" in expanded:
                return f"{key} {value!r} holds a $ variable form that cannot be resolved"
            path = Path(expanded)
            if not path.is_absolute():
                return f"{key} {value!r} does not resolve to an absolute file path ({expanded!r})"
        except Unproven as exc:
            return f"{key} {value!r} cannot be resolved: {exc}"
        except Exception as exc:  # noqa: BLE001 - fail closed on resolver errors
            return f"{key} {value!r} cannot be resolved: {type(exc).__name__}: {exc}"
    else:
        path = Path(value)
    if not path.is_file():
        return f"{key} {value!r} is not an existing file"
    return path


def _plan_part(
    spec: Any,
    index: int,
    project_dir: Path,
    paths: dict[str, Path],
    existing: dict[str, dict[str, str]],
    defaults: dict[str, str | None],
) -> dict:
    """The plan of one part: ``status`` ``ready``, ``already_adopted`` or ``rejected`` with the
    ``problems``; everything read from the files."""
    problems: list[str] = []
    entry: dict = {"index": index, "lcsc_id": None, "status": "rejected", "problems": problems}
    if not isinstance(spec, dict):
        problems.append("a part is an object with lcsc_id, symbol_path, footprint_path or footprint_dir, and a model")
        return entry
    if (bad := spec_check.problem(spec, _PART_SHAPE, f"parts[{index}]")) is not None:
        problems.append(bad)
    expected = spec.get("expected")
    if expected is not None and (bad := part_checks.expected_problem(expected, f"parts[{index}].expected")) is not None:
        problems.append(bad)
        expected = None
    lcsc = _clean_text(spec.get("lcsc_id"))
    entry["lcsc_id"] = lcsc
    if lcsc is None or not _LCSC.fullmatch(lcsc):
        problems.append(f"lcsc_id {spec.get('lcsc_id')!r} is not an LCSC part number ('C' and digits)")

    def path_of(*keys: str, kind: str) -> Path | None:
        for key in keys:
            value = spec.get(key)
            if value is None:
                continue
            path = Path(str(value))
            ok = path.is_file() if kind == "file" else path.is_dir()
            if not ok:
                problems.append(f"{key} {value!r} is not an existing {kind}")
                return None
            if kind == "file":
                checkpoint.mark_file(path)  # before it is read
            return path
        return None

    symbol_path = path_of("symbol_path", "symbol_library_path", kind="file")
    if symbol_path is None and not any("symbol_" in p and "path" in p for p in problems):
        problems.append("symbol_path is required")
    fp_path = path_of("footprint_path", kind="file")
    if fp_path is None and spec.get("footprint_path") is None:
        fp_dir = path_of("footprint_dir", kind="dir")
        if fp_dir is not None:
            found = sorted(fp_dir.glob("*.kicad_mod"))
            if len(found) == 1:
                fp_path = found[0]
                checkpoint.mark_file(fp_path)
            else:
                problems.append(f"footprint_dir holds {len(found)} .kicad_mod files: pass footprint_path")
        elif spec.get("footprint_dir") is None:
            problems.append("footprint_path or footprint_dir is required")

    sym_found = _one_symbol(symbol_path) if symbol_path is not None else None
    fp_found = _one_footprint(fp_path) if fp_path is not None else None
    if isinstance(sym_found, str):
        problems.append(sym_found)
        sym_found = None
    if isinstance(fp_found, str):
        problems.append(fp_found)
        fp_found = None

    model_path: Path | None = None
    for key in ("model_path", "model_3d_path"):
        value = spec.get(key)
        if value is None:
            continue
        resolved = _resolve_model_source(key, str(value), project_dir)
        if isinstance(resolved, str):
            problems.append(resolved)
        else:
            model_path = resolved
        break
    if model_path is None and spec.get("model_path") is None and spec.get("model_3d_path") is None:
        model_dir = path_of("model_3d_dir", kind="dir")
        if model_dir is not None and fp_found is not None:
            picked = _pick_model(model_dir, fp_found[0])
            if isinstance(picked, str):
                problems.append(picked)
            else:
                model_path = picked
        elif spec.get("model_3d_dir") is None:
            problems.append(
                "a 3D model is required: model_path (a local file or ${KICAD*_3DMODEL_DIR}/...) or model_3d_dir "
                "(a part without one is not adopted)"
            )
    if model_path is not None:
        checkpoint.mark_file(model_path)  # before it is read
    if model_path is not None and model_path.suffix.lower() not in MODEL_SUFFIXES:
        problems.append(f"model {model_path.name} is not one of {', '.join(MODEL_SUFFIXES)}")
        model_path = None
    if model_path is not None and model_path.stat().st_size == 0:
        problems.append(f"model {model_path.name} is empty")
        model_path = None
    if model_path is not None and _BAD_FILE_CHARS.search(model_path.name):
        problems.append(f"model file name {model_path.name!r} cannot be used")
        model_path = None

    # Mandatory properties: Footprint is derived at confirm; the others must be given or read.
    props: dict[str, str] = {}
    source_props = _properties(sym_found[1]) if sym_found else {}
    datasheet = _clean_text(spec.get("datasheet")) or _clean_text(source_props.get("Datasheet"))
    if datasheet in _NOT_SET:
        datasheet = None
    source = _clean_text(spec.get("source")) or defaults["source"]
    version = _clean_text(spec.get("source_version")) or defaults["source_version"]
    license_ = _clean_text(spec.get("license")) or defaults["license"]
    if datasheet is None:
        problems.append("Datasheet is missing: pass datasheet (a URL), the symbol has none")
    if source is None:
        problems.append("Source is missing: pass source")
    if version is None or not _VERSION.search(version):
        problems.append("Source needs a version (source_version, containing a digit or a commit id with one)")
    if license_ is None:
        problems.append("License is missing: pass license (the part's library licence, as the user states it)")
    if lcsc and datasheet and source and version and license_:
        props = {"Datasheet": datasheet, "LCSC": lcsc, "Source": f"{source} {version}", "License": license_}
        for key, value in props.items():
            if (bad := _one_line_problem(key, value)) is not None:
                problems.append(bad)

    if sym_found and fp_found:
        symbol_name = str(sym_found[1].get_string(0))
        footprint_name = fp_found[1]
        if (bad := _one_line_problem("symbol name", symbol_name)) is not None:
            problems.append(bad)
        entry.update(symbol=symbol_name, footprint=footprint_name)
        normalised: list[str] = []
        raw_name = fp_found[0].get_string(0)
        if raw_name != footprint_name:
            normalised.append(
                f"footprint name {raw_name!r} is saved as {footprint_name!r} (the library prefix is dropped)"
            )
        if fp_found[0].name == "module":
            normalised.append(
                "the footprint file is in the old (module ...) format: it is kept as it is, and the "
                "write layer's kicad-cli check accepts it"
            )
        source_ref = _properties(sym_found[1]).get("Footprint", "")
        if source_ref not in _NOT_SET:
            normalised.append(
                f"the symbol's Footprint {source_ref!r} is replaced by '<library>:{footprint_name}', "
                "the library this call adopts into"
            )
        entry["normalised"] = normalised
        fp_file = paths["footprints"] / f"{footprint_name}.kicad_mod"
        if symbol_name in existing:
            if lcsc and existing[symbol_name].get("LCSC") == lcsc:
                entry["status"] = "already_adopted"
                not_done = {"result": "not_checked", "reason": "the part is already in the library; the library's "
                            "footprint and model were not compared"}
                if expected is not None:
                    entry["dimension_check"] = not_done
                if spec.get("check_model") is True:
                    entry["model_check"] = not_done
                return entry
            problems.append(f"the library already has a symbol {symbol_name!r} for another part: nothing is overwritten")
        if fp_file.exists():
            problems.append(f"{fp_file.name} already exists in {paths['footprints'].name}: nothing is overwritten")
        if not _pins(sym_found[1]):
            problems.append("the symbol has no pins")
        comparison = _pin_pad_comparison(sym_found[1], fp_found[0])
        entry["pin_pad_check"] = comparison
        if not _pad_numbers(fp_found[0]):
            problems.append(
                f"the footprint {footprint_name!r} has no pads: the symbol's pins cannot be matched to anything"
            )
        elif comparison["pins_without_pad"]:
            listing = ", ".join(f"{p['number']} ({p['name']})" for p in comparison["pins_without_pad"])
            problems.append(
                f"symbol pins without a copper pad in the footprint {footprint_name!r}: {listing}"
            )
        if len(_model_nodes(fp_found[0])) > 1:
            problems.append("the footprint carries more than one (model ...): pass a footprint with one")
        try:
            fit = courtyard.check(fp_found[0])
        except Exception as exc:  # noqa: BLE001 - an unmeasurable footprint is not adopted
            problems.append(f"the footprint's pads and courtyard cannot be measured: {exc}")
        else:
            if not fit["encloses"]:
                entry["courtyard_check"] = {"severity": "error", **fit}
                normalised.append(
                    f"ERROR in the source: {courtyard.describe(fit)} (pads reach {fit['pads_box']}); the courtyard is "
                    f"set to {fit['will_be_set_to']} (pads plus {courtyard.MARGIN_MM} mm, never smaller than the old one)"
                )
    if model_path is not None:
        target = paths["models"] / model_path.name
        if target.exists() and target.read_bytes() != model_path.read_bytes():
            problems.append(f"{target.name} already exists in {paths['models'].name} with other content")
        entry["model"] = model_path.name
        if sym_found and fp_found and len(_model_nodes(fp_found[0])) <= 1:
            old_model_uri = _model_uri(fp_found[0])
            new_model_uri = f"{URI_PREFIX}{paths['models'].relative_to(project_dir).as_posix()}/{model_path.name}"
            if old_model_uri is None:
                entry["normalised"].append(
                    f"the footprint has no (model ...) node: adding {new_model_uri!r} for supplied model {model_path.name!r}"
                )
            elif old_model_uri != new_model_uri:
                entry["normalised"].append(
                    f"the footprint's model path {old_model_uri!r} is rewritten to {new_model_uri!r}"
                )
    if fp_found and expected is not None:
        found = entry["dimension_check"] = part_checks.check_dimensions(fp_found[0], expected)
        if found["result"] == "mismatch":
            problems.append(f"the footprint differs from the expected dimensions: {part_checks.dimension_mismatches(found)}")
    if fp_found and model_path is not None and spec.get("check_model") is True:
        seen = entry["model_check"] = part_checks.check_model(fp_path, model_path)
        if seen["result"] == "fail":
            problems.append(f"the 3D model does not fit the footprint: {part_checks.model_failures(seen)}")
    if problems:
        return entry
    entry.update(
        status="ready",
        properties=props,
        # absolute: confirm reads these paths again, and a relative one would follow the working directory
        sources={"symbol": str(symbol_path.resolve()), "footprint": str(fp_path.resolve()), "model": str(model_path.resolve())},
    )
    return entry


def _plan(project_dir: Path, parts: Any, library_name: Any, library_dir: Any, defaults: dict) -> dict | str:
    bad = _library_names_problem(library_name, library_dir)
    if bad:
        return bad
    if not isinstance(parts, list) or not parts:
        return "parts must be a non-empty list of part objects"
    paths = _library_paths(project_dir, library_name, library_dir)
    existing = _existing_symbols(paths["symbols"])
    if isinstance(existing, str):
        return existing
    planned = [_plan_part(spec, i, project_dir, paths, existing, defaults) for i, spec in enumerate(parts)]
    seen: Counter = Counter(p["lcsc_id"] for p in planned if p["lcsc_id"])
    for p in planned:
        if p["lcsc_id"] and seen[p["lcsc_id"]] > 1 and p["status"] != "rejected":
            p["status"] = "rejected"
            p["problems"].append(f"{p['lcsc_id']} is listed more than once in this call")
    for key in ("symbol", "footprint"):
        names = Counter(p[key] for p in planned if p.get(key))
        for p in planned:
            if p.get(key) and names[p[key]] > 1 and p["status"] == "ready":
                p["status"] = "rejected"
                p["problems"].append(f"another part in this call has the same {key} name {p[key]!r}")
    return {"paths": paths, "parts": planned}


def _default_output_dir(pcb_path: Path) -> Path:
    return checkpoint.default_output_dir(pcb_path, "_adopted")


def _public(part: dict) -> dict:
    return {k: v for k, v in part.items() if k not in ("sources", "index")} | {"position": part["index"]}


def _pin_pad_warned(check: dict) -> bool:
    """A pad without a pin, or a plated pad mechanical by its shield or mounting name only: the
    PIN/PAD warnings confirm_adopt_parts refuses to pass without acknowledge_pin_pad."""
    return bool(check["pads_without_pin"]) or any(
        m["kind"] == "shield_or_mounting_pad" for m in check["mechanical_pads"]
    )


@checkpoint.reads_before_issue
def propose_adopt_parts(
    pcb_path: str | Path,
    parts: list[dict],
    library_name: str = DEFAULT_LIBRARY,
    library_dir: str = DEFAULT_LIBRARY_DIR,
    license: str | None = None,  # noqa: A002  (the tool's argument name)
    source: str | None = None,
    source_version: str | None = None,
    output_dir: str | Path | None = None,
) -> dict:
    """Dry run. Reads every part's files and lists what would be adopted; writes nothing. One
    rejected part means no token."""
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    default_source = _default_source()
    defaults = {
        "license": _clean_text(license),
        "source": _clean_text(source) or (default_source[0] if default_source and not source_version else None),
        "source_version": _clean_text(source_version)
        or (default_source[1] if default_source and not _clean_text(source) else None),
    }
    plan = _plan(src.parent, parts, library_name, library_dir, defaults)
    if isinstance(plan, str):
        return {"status": "error", "reason": plan}
    planned = plan["parts"]
    report = [_public(p) for p in planned]
    rejected = [p for p in planned if p["status"] == "rejected"]
    ready = [p for p in planned if p["status"] == "ready"]
    base = {"library": {"name": library_name, "dir": library_dir}, "parts": report}
    not_checked = sorted({
        str(p["lcsc_id"]) for p in planned for key in ("dimension_check", "model_check")
        if p.get(key, {}).get("result") == "not_checked"
    })  # fmt: skip
    if not_checked:
        base["asked_but_not_checked"] = not_checked
    if rejected:
        return {
            "status": "blocked",
            **base,
            "revision_token": None,
            "reason": f"{len(rejected)} of {len(planned)} part(s) cannot be adopted (see each part's problems); "
            "nothing is proposed, so nothing half-adopts. Fix them or leave them out, then propose again",
        }
    if not ready:
        return {"status": "nothing_to_do", **base, "revision_token": None}
    out_dir = Path(output_dir) if output_dir else _default_output_dir(src)
    problem = checkpoint.output_dir_problem(src, out_dir, what="the adopted project")
    if problem:
        return {"status": "error", "reason": problem}
    sources = [Path(p["sources"][k]) for p in ready for k in ("symbol", "footprint", "model")]
    payload = {
        "out_dir": str(out_dir),
        "library_name": library_name,
        "library_dir": library_dir,
        "parts": [
            {k: p[k] for k in ("lcsc_id", "symbol", "footprint", "model", "properties", "sources", "normalised")} for p in ready
        ],
        "ack_required": sorted({str(p["lcsc_id"]) for p in ready if _pin_pad_warned(p["pin_pad_check"])}),
    }
    try:
        token = _PENDING.issue(src, payload, extra_files=sources)
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    verdicts = {p["index"]: p["pin_pad_check"]["verdict"] for p in ready if "pin_pad_check" in p}
    unpinned = sorted(
        str(p["lcsc_id"]) for p in ready if p.get("pin_pad_check", {}).get("pads_without_pin")
    )
    pin_pad_note = ""
    if unpinned:
        pin_pad_note = (
            f" PIN/PAD MISMATCH: {', '.join(unpinned)} have footprint pads with no symbol pin (see each part's "
            "pin_pad_check.pads_without_pin): that pad can never be connected in the netlist. Show the list to "
            "the user and confirm only if those pads are meant to stay open or are shield pads."
        )
    if payload["ack_required"]:
        pin_pad_note += (
            f" confirm_adopt_parts refuses until acknowledge_pin_pad names {', '.join(payload['ack_required'])}: "
            "pass it only after the user has seen each part's pin_pad_check."
        )
    return {
        "status": "proposed",
        **base,
        "pin_pad_verdict": "mismatch" if unpinned else (
            "match_with_mechanical_pads" if "match_with_mechanical_pads" in verdicts.values() else "match"
        ),
        "pin_pad_acknowledgement_required": payload["ack_required"],
        "output_pcb": str(out_dir / src.name),
        "revision_token": token,
        "note": (
            "creates a new project revision with the library added; the original is untouched. "
            "confirm_adopt_parts checks the model path, the model file, the mandatory properties and a "
            "side-view render before it moves the revision into place. Call it with this revision_token."
            + pin_pad_note
            + (f" NOT CHECKED (asked for, not measured, so not confirmed as right): {', '.join(not_checked)}; "
               "see each part's dimension_check and model_check." if not_checked else "")
        ),
    }


# ---------------------------------------------------------------------------- the render check


class _Unreadable(Exception):
    pass


def _read_png_alpha_rows(path: Path) -> list[bytes]:
    """For each row of an 8-bit RGBA PNG: one byte per pixel, 1 where alpha is above zero. Raises
    ``_Unreadable`` for anything else (palette, 16-bit, interlaced, no alpha channel)."""
    data = path.read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise _Unreadable("not a PNG file")
    pos, header, idat = 8, None, []
    while pos + 8 <= len(data):
        length, kind = struct.unpack(">I4s", data[pos : pos + 8])
        body = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if kind == b"IHDR":
            header = struct.unpack(">IIBBBBB", body)
        elif kind == b"IDAT":
            idat.append(body)
        elif kind == b"IEND":
            break
    if header is None or not idat:
        raise _Unreadable("PNG without header or data")
    width, height, depth, color, _compression, _filter, interlace = header
    if (depth, color, interlace) != (8, 6, 0):
        raise _Unreadable(f"PNG is not 8-bit RGBA without interlacing (depth {depth}, colour type {color})")
    stride = width * 4
    try:
        raw = zlib.decompress(b"".join(idat))
    except zlib.error as exc:
        raise _Unreadable(f"PNG data does not decompress: {exc}") from exc
    if len(raw) != height * (stride + 1):
        raise _Unreadable("PNG data has the wrong size")
    previous = bytearray(stride)
    rows: list[bytes] = []
    for y in range(height):
        offset = y * (stride + 1)
        kind_byte = raw[offset]
        line = bytearray(raw[offset + 1 : offset + 1 + stride])
        if kind_byte == 1:
            for i in range(4, stride):
                line[i] = (line[i] + line[i - 4]) & 255
        elif kind_byte == 2:
            for i in range(stride):
                line[i] = (line[i] + previous[i]) & 255
        elif kind_byte == 3:
            for i in range(stride):
                left = line[i - 4] if i >= 4 else 0
                line[i] = (line[i] + ((left + previous[i]) >> 1)) & 255
        elif kind_byte == 4:
            for i in range(stride):
                a = line[i - 4] if i >= 4 else 0
                b = previous[i]
                c = previous[i - 4] if i >= 4 else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pred = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                line[i] = (line[i] + pred) & 255
        elif kind_byte != 0:
            raise _Unreadable(f"PNG filter type {kind_byte} is unknown")
        rows.append(bytes(1 if a else 0 for a in line[3::4]))
        previous = line
    return rows


def _silhouette(path: Path) -> tuple[int, int]:
    """First and last row (from the top) with any opaque pixel. A render with no transparent
    background (the whole image opaque) cannot be measured and raises ``_Unreadable``."""
    return _silhouette_rows(path)[:2]


def _silhouette_rows(path: Path) -> tuple[int, int, int, list[bytes]]:
    """``(first row, last row, image height, opaque-pixel flags per row)``; same refusals as ``_silhouette``."""
    rows = _read_png_alpha_rows(path)
    filled = [i for i, r in enumerate(rows) if any(r)]
    if not filled:
        raise _Unreadable("the render is empty")
    if filled[0] == 0 and filled[-1] == len(rows) - 1 and len(filled) == len(rows):
        raise _Unreadable("the render has no transparent background, so the silhouette cannot be measured")
    return filled[0], filled[-1], len(rows), rows


def kicad_cli_render(board: Path, png: Path, side: str) -> dict:
    """``kicad-cli pcb render --side <side>`` on a transparent background. ``{"status": "ok"}``
    or ``{"status": "incomplete", "reason"}``; the exit code and the file decide, never the text
    (kicad-cli prints in the user's language)."""
    try:
        from boardproof.kicad_cli import find_kicad_cli

        cli = find_kicad_cli()
    except Exception as exc:  # noqa: BLE001
        return {"status": "incomplete", "reason": f"kicad-cli not found: {exc}"}
    cmd = [
        str(cli), "pcb", "render", "--side", side, "--background", "transparent", "--quality", "basic",
        "--width", str(RENDER_WIDTH), "--height", str(RENDER_HEIGHT), "-o", str(png), str(board),
    ]  # fmt: skip
    try:
        done = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", check=False, timeout=RENDER_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"status": "incomplete", "reason": f"kicad-cli pcb render did not finish: {exc}"}
    if done.returncode != 0 or not png.is_file() or png.stat().st_size == 0:
        return {"status": "incomplete", "reason": f"kicad-cli pcb render exited {done.returncode} with no image"}
    return {"status": "ok"}


def _raw_board_thickness(board_root: SExp) -> float:
    general = board_root.find("general")
    thickness = _floats(general.find("thickness")) if general is not None else None
    return thickness[0] if thickness else BOARD_THICKNESS_DEFAULT_MM


def _upgraded_footprint(footprint_file: Path) -> SExp:
    """The footprint of an old ``(module ...)`` file, or of any file with an arc without ``mid``, in the current format. Embedded in a current
    board as it is, an old ``(fp_arc (start) (end) (angle))`` fails kicad-cli's parse ("Expected
    'mid'") and kicad-cli 10.0.7 then crashes with 0xC0000005 (issue 80); ``kicad-cli fp upgrade``
    on a scratch copy rewrites the arcs. The adopted file itself is never touched."""
    from boardproof.kicad_cli import find_kicad_cli

    cli = find_kicad_cli()
    with tempfile.TemporaryDirectory(prefix="boardproof_fp_upgrade_") as tmp:
        pretty = Path(tmp) / "scratch.pretty"
        pretty.mkdir()
        copy = pretty / footprint_file.name
        shutil.copyfile(footprint_file, copy)
        done = subprocess.run(
            [str(cli), "fp", "upgrade", "--force", str(pretty)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=False, timeout=RENDER_TIMEOUT_S,
        )  # fmt: skip
        if done.returncode != 0:
            raise RuntimeError(f"kicad-cli fp upgrade exited {done.returncode} on {footprint_file.name}")
        return write_layer.load(copy)


def _scratch_board(project: Path, footprint_file: Path, name: str, *, with_model: bool) -> tuple[Path, float]:
    """A blank board in the project's own folder (so ``${KIPRJMOD}`` is the project) carrying the
    adopted footprint at its middle, saved by the write layer; returns it and its thickness read
    from the raw ``(general (thickness ...))``."""
    footprint = write_layer.load(footprint_file)
    if footprint.name == "module" or any(a.find("mid") is None for a in _children(footprint, "fp_arc")):
        footprint = _upgraded_footprint(footprint_file)  # an old arc also sits in KiCad 6 style files
    if not with_model:
        for node in _model_nodes(footprint):
            footprint.remove(node)
    reach_x, reach_y = _pad_extent(footprint)
    width = _board_width_mm(footprint)
    height = max(20.0, math.ceil(2 * reach_y + 10))
    board = PCB.create(width=width, height=height, center=False)
    at = SExp.list("at")
    at.append(write_layer.number(width / 2))
    at.append(write_layer.number(height / 2))
    if footprint.find("layer") is not None:
        footprint.insert_after("layer", at)
    else:
        footprint.append(at)
    board._sexp.append(footprint)
    target = project / name
    write_layer.save_pcb(board, target)
    return target, _raw_board_thickness(write_layer.load(target))


def _render_check(
    project: Path, lcsc: str, footprint_file: Path, render: Callable[[Path, Path, str], dict]
) -> tuple[dict, dict]:
    """``(check, evidence)`` of the side-view render of one part."""
    evidence_dir = project / EVIDENCE_DIR
    evidence_dir.mkdir(exist_ok=True)
    front = evidence_dir / f"{lcsc}_front.png"
    baseline = evidence_dir / f"{lcsc}_front_without_model.png"
    top = evidence_dir / f"{lcsc}_top.png"
    check = {"check": "side_view_render", "status": "incomplete", "detail": ""}
    rel = f"{EVIDENCE_DIR}/"  # relative to the revision: confirm_adopt_parts makes them absolute
    evidence: dict = {
        "front": rel + front.name,
        "front_without_model": rel + baseline.name,
        "top": rel + top.name,
    }
    try:
        tail_span_mm = _tail_span_mm(write_layer.load(footprint_file))
        with_board, thickness = _scratch_board(project, footprint_file, f".adopt_{lcsc}_with.kicad_pcb", with_model=True)
        bare_board, _ = _scratch_board(project, footprint_file, f".adopt_{lcsc}_without.kicad_pcb", with_model=False)
        from boardproof import model_paths  # here: model_paths reaches toolsets.library, which imports this module

        models = evidence["model_paths"] = model_paths.check_board(with_board)
        if not models["all_resolved"]:  # kicad-cli may leave the model out or draw another file's shape, and exit 0
            entries = [e for kind in ("may_be_replaced", "unresolved", "not_checked") for e in models.get(kind, [])]
            check["detail"] = "side view not rendered, KiCad may not find the model: " + (
                "; ".join(f"{e['path']!r}: {e['reason']}" for e in entries) or str(models.get("reason")))
            return check, evidence
        for board, png, side in ((with_board, front, "front"), (bare_board, baseline, "front")):
            result = render(board, png, side)
            if result.get("status") != "ok":
                check["detail"] = f"the {png.name} render could not be made: {result.get('reason')}"
                return check, evidence
        top_result = render(with_board, top, "top")  # evidence for a human only
        if top_result.get("status") != "ok":
            evidence["top"] = None
            evidence["top_note"] = f"not made: {top_result.get('reason')}"
        try:
            with_top, with_bottom, with_height, with_widths = _silhouette_rows(front)
            bare_top, bare_bottom, _, _ = _silhouette_rows(baseline)
        except _Unreadable as exc:
            check["detail"] = f"the render cannot be measured: {exc}"
            return check, evidence
    except raw_geometry.RawGeometryError as exc:
        check["detail"] = f"side view not rendered: how far the footprint reaches is not known: {exc}"
        return check, evidence
    except Exception as exc:  # noqa: BLE001  (a check that cannot run says so)
        check["detail"] = (
            f"side view could not be rendered: the scratch board for the render could not be made "
            f"({type(exc).__name__}: {exc}); this is a kicad-cli failure on the scratch board, not a verdict "
            "on the model file"
        )
        return check, evidence
    finally:
        for path in project.glob(f".adopt_{lcsc}_*"):  # the boards and the .kicad_prl kicad-cli leaves
            path.unlink(missing_ok=True)
    slab_px = bare_bottom - bare_top + 1
    px_per_mm = slab_px / thickness if thickness > 0 else 0.0
    rise_px, sink_px = bare_top - with_top, with_bottom - bare_bottom
    if px_per_mm <= 0 or slab_px < 3:
        check["detail"] = f"the board slab is {slab_px} px high in the render: too small to measure"
        return check, evidence
    rise_mm, sink_mm = rise_px / px_per_mm, sink_px / px_per_mm
    need_mm = max(MIN_RISE_MM, MIN_RISE_PX / px_per_mm)
    # A silhouette that touches the image edge is cut off there: the figure is then a lower
    # bound, reported under another key and worded "at least", never as a measurement.
    rise_clipped, sink_clipped = with_top == 0, with_bottom == with_height - 1
    evidence["body_above_board_clipped"] = rise_clipped
    evidence["body_below_board_clipped"] = sink_clipped
    evidence["body_above_board_at_least_mm" if rise_clipped else "body_above_board_mm"] = round(rise_mm, 3)
    evidence["body_below_board_at_least_mm" if sink_clipped else "body_below_board_mm"] = round(sink_mm, 3)
    rise_text = f"{'at least ' if rise_clipped else ''}{rise_mm:.2f} mm"
    sink_text = f"{'at least ' if sink_clipped else ''}{sink_mm:.2f} mm"
    clip_note = (
        " (the render is clipped at the image edge, so the figure is a lower bound, not a measurement)"
        if rise_clipped or sink_clipped
        else ""
    )
    cut_off = (
        "the render is cut off at the image edge, so the {what} is only a lower bound and the check cannot "
        "decide: use a taller render or look at the saved images"
    )
    wide_detail = None
    if tail_span_mm is not None:
        # A pin tail is narrow, a shifted body is wide: below the bottom face the silhouette may be
        # no wider than the footprint's through-hole pads laid side by side (plus a margin).
        below = [sum(flags) for flags in with_widths[bare_bottom + 1 :]]
        widest_px = max(below, default=0)
        bound_mm = tail_span_mm + TAIL_MARGIN_MM
        bound_px = bound_mm * px_per_mm + TAIL_MARGIN_PX
        evidence["widest_row_below_board_mm"] = round(widest_px / px_per_mm, 3)
        evidence["tail_width_bound_mm"] = round(bound_mm, 3)
        if widest_px > bound_px:
            row = bare_bottom + 1 + below.index(widest_px)
            wide_detail = (
                f"the model is {widest_px / px_per_mm:.2f} mm wide at {(row - bare_bottom) / px_per_mm:.2f} mm "
                f"below the board's bottom face{clip_note}, wider than the {bound_mm:.2f} mm that the "
                f"footprint's through-hole pads cover side by side ({tail_span_mm:.2f} mm plus "
                f"{TAIL_MARGIN_MM:.1f} mm): a pin tail is narrow, so this is a body mounted offset in Z (or "
                "not the part of this footprint)"
            )
    if tail_span_mm is None and sink_mm > max(MAX_SINK_MM, MIN_RISE_PX / px_per_mm):
        # a lower bound that already exceeds the limit is a valid fail
        check.update(
            status="fail",
            detail=f"the model reaches {sink_text} below the board's bottom face{clip_note}, more than the "
            f"{MAX_SINK_MM:.1f} mm an SMD footprint allows: it is mounted upside down or offset in Z",
        )
    elif wide_detail is not None:
        check.update(status="fail", detail=wide_detail)
    elif sink_clipped:
        # within the limit as a lower bound only: the true sink may exceed it
        check.update(
            status="incomplete",
            detail=f"the model reaches at least {sink_mm:.2f} mm below the bottom face"
            + ("" if tail_span_mm is None else ", narrow as far as the render shows (pin tails)")
            + "; "
            + cut_off.format(what="sink"),
        )
    elif rise_mm < need_mm and rise_clipped:
        check.update(
            status="incomplete",
            detail=f"the model adds at least {rise_mm:.2f} mm above the top face, less than the {need_mm:.2f} mm "
            "needed; " + cut_off.format(what="rise"),
        )
    elif rise_mm < need_mm:
        check.update(
            status="fail",
            detail=f"the model adds {rise_text} above the board's top face, less than the {need_mm:.2f} mm "
            f"needed{clip_note}: it is missing, not loaded, flat, or sunk into the board",
        )
    else:
        # a clipped rise that already meets the needed height passes: a lower bound suffices
        check.update(
            status="pass",
            detail=f"the model rises {rise_text} above the top face and {sink_text} below the bottom face"
            f"{clip_note} (height profile only: sideways shift and rotation are for the human to judge in the "
            "renders)",
        )
    return check, evidence


# ---------------------------------------------------------------------------- building


def _set_property(symbol: SExp, key: str, value: str) -> None:
    """Set property ``key`` to the string ``value`` on a symbol node: replace the value of the
    existing one, else add a hidden one after the last property."""
    for prop in _children(symbol, "property"):
        if prop.get_string(0) == key:
            write_layer.set_string(prop, 1, value)
            return
    prop = SExp.list("property")
    prop.append(write_layer.string(key))
    prop.append(write_layer.string(value))
    at = SExp.list("at", 0, 0, 0)
    font = SExp.list("font", SExp.list("size", 1.27, 1.27))
    effects = SExp.list("effects", font, SExp.list("hide", write_layer.symbol("yes")))
    prop.append(at)
    prop.append(effects)
    existing = _children(symbol, "property")
    last = next((i for i, c in enumerate(symbol.children) if existing and c is existing[-1]), None)
    symbol.insert(len(symbol.children) if last is None else last + 1, prop)


def _registered(project: Path, path: Path, kind: str, nickname: str) -> str:
    result = lib._register_one(project, path, kind, nickname)
    if result.get("status") not in ("ok", "already_present"):
        raise checkpoint.Failed(
            "error", f"the {kind} library table was not changed: {result.get('reason')}", table_result=result
        )
    if result.get("disabled"):
        raise checkpoint.Failed(
            "error", f"the library row {result['nickname']!r} is disabled in the project's table: enable it first"
        )
    return str(result["nickname"])


def _write(src: Path, tmp: Path, payload: dict) -> dict:
    """Copy the project into ``tmp``, add the library files, rewrite the model paths, set the
    properties and register the library in both tables. Returns what ``_verify`` compares."""
    tmp_pcb = checkpoint.copy_project(src, tmp, max_bytes=gate._MAX_COPY_BYTES)
    paths = _library_paths(tmp, payload["library_name"], payload["library_dir"])
    paths["footprints"].mkdir(parents=True, exist_ok=True)
    paths["models"].mkdir(parents=True, exist_ok=True)
    sym_nick = _registered(tmp, paths["symbols"], "sym", payload["library_name"])
    fp_nick = _registered(tmp, paths["footprints"], "fp", payload["library_name"])
    rel = paths["models"].relative_to(tmp).as_posix()

    first_root: SExp | None = None
    sym_root = write_layer.load(paths["symbols"]) if paths["symbols"].exists() else None
    expected: list[dict] = []
    for part in payload["parts"]:
        sym_src = _one_symbol(Path(part["sources"]["symbol"]))
        fp_src = _one_footprint(Path(part["sources"]["footprint"]))
        if isinstance(sym_src, str) or isinstance(fp_src, str):
            raise checkpoint.Failed("error", f"a part file changed since the proposal: {sym_src if isinstance(sym_src, str) else fp_src}")
        src_root, symbol = sym_src
        fp_root, fp_name = fp_src
        first_root = first_root or src_root
        model_name = part["model"]
        shutil.copyfile(part["sources"]["model"], paths["models"] / model_name)
        uri = f"{URI_PREFIX}{rel}/{model_name}"
        nodes = _model_nodes(fp_root)
        if nodes:
            write_layer.set_string(nodes[0], 0, uri)
        else:
            model = SExp.list("model")
            model.append(write_layer.string(uri))
            model.append(SExp.list("offset", SExp.list("xyz", 0, 0, 0)))
            model.append(SExp.list("scale", SExp.list("xyz", 1, 1, 1)))
            model.append(SExp.list("rotate", SExp.list("xyz", 0, 0, 0)))
            fp_root.append(model)
        if fp_root.get_string(0) != fp_name:
            write_layer.set_string(fp_root, 0, fp_name)
        courtyard.fix(fp_root)
        write_layer.save(fp_root, paths["footprints"] / f"{fp_name}.kicad_mod")
        props = {"Footprint": f"{fp_nick}:{fp_name}", **part["properties"]}
        before = _properties(symbol)
        for key, value in props.items():
            _set_property(symbol, key, value)
        if sym_root is None:
            sym_root = SExp.list(
                "kicad_symbol_lib", *[c for c in src_root.children if c.is_atom or c.name != "symbol"]
            )
        sym_root.append(symbol)
        expected.append(
            {
                "lcsc_id": part["lcsc_id"],
                "symbol": part["symbol"],
                "footprint": fp_name,
                "model_uri": uri,
                "model_file": paths["models"] / model_name,
                "model_source": part["sources"]["model"],
                "normalised": part.get("normalised", []),
                "properties": props,
                "other_properties": {k: v for k, v in before.items() if k not in props},
                "pins": _pins(symbol),
                "pads": _pad_numbers(fp_root),
            }
        )
    assert sym_root is not None
    write_layer.save(sym_root, paths["symbols"])
    return {
        "tmp": tmp,
        "pcb": tmp_pcb,
        "paths": paths,
        "sym_nick": sym_nick,
        "fp_nick": fp_nick,
        "library_dir": payload["library_dir"],
        "library_name": payload["library_name"],
        "expected": expected,
    }


def _sha(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def _expand(uri: str, project: Path) -> Path | None:
    """The file a ``${KIPRJMOD}/...`` path names inside ``project``; None for any other shape
    (including variables, traversal, null bytes, or symlinks that leave ``project``)."""
    if not uri.startswith(URI_PREFIX):
        return None
    rest = uri[len(URI_PREFIX) :]
    if not rest or "\x00" in rest or "$" in rest:
        return None
    parts = rest.replace("\\", "/").split("/")
    if any(p in ("", ".", "..") or ":" in p for p in parts):
        return None
    candidate = project.joinpath(*parts)
    if not candidate.resolve().is_relative_to(project.resolve()):
        return None
    return candidate


def _verify(state: dict, render: Callable[[Path, Path, str], dict]) -> dict:
    """From a fresh reload of the saved files: first the self-check (what was written is what
    was intended: ``NotVerified``), then the gate checks of every part (``Failed``)."""
    tmp: Path = state["tmp"]
    paths = state["paths"]
    mismatches: list[dict] = []
    try:
        reloaded = write_layer.load(paths["symbols"])
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(
            f"the saved symbol library does not reload: {exc}",
            [checkpoint.mismatch(paths["symbols"].name, "symbol library", "a library that parses", str(exc))],
        ) from exc
    symbols = {str(s.get_string(0)): s for s in _children(reloaded, "symbol")}
    for want in state["expected"]:
        name = want["symbol"]
        symbol = symbols.get(name)
        if symbol is None:
            mismatches.append(checkpoint.mismatch(paths["symbols"].name, f"symbol {name}", "present", "missing"))
            continue
        have = _properties(symbol)
        for key, value in want["properties"].items():
            if have.get(key) != value:
                mismatches.append(checkpoint.mismatch(paths["symbols"].name, f"{name} property {key}", value, have.get(key)))
        for key, value in want["other_properties"].items():
            if have.get(key) != value:
                mismatches.append(checkpoint.mismatch(paths["symbols"].name, f"{name} property {key} (unchanged)", value, have.get(key)))
        if _pins(symbol) != want["pins"]:
            mismatches.append(checkpoint.mismatch(paths["symbols"].name, f"{name} pins", want["pins"], _pins(symbol)))
        fp_file = paths["footprints"] / f"{want['footprint']}.kicad_mod"
        try:
            fp_root = write_layer.load(fp_file)
        except Exception as exc:  # noqa: BLE001
            mismatches.append(checkpoint.mismatch(fp_file.name, "footprint", "a file that parses", str(exc)))
            continue
        if _model_uri(fp_root) != want["model_uri"]:
            mismatches.append(checkpoint.mismatch(fp_file.name, "model path", want["model_uri"], _model_uri(fp_root)))
        if _pad_numbers(fp_root) != want["pads"]:
            mismatches.append(checkpoint.mismatch(fp_file.name, "pad numbers", want["pads"], _pad_numbers(fp_root)))
        model_file: Path = want["model_file"]
        if not model_file.is_file() or _sha(model_file) != _sha(Path(want["model_source"])):
            mismatches.append(checkpoint.mismatch(model_file.name, "model file bytes", "equal to the source model", "missing or different"))
    if mismatches:
        raise checkpoint.NotVerified(
            "CRITICAL: the saved library is not what was intended", mismatches
        )

    nicks = {"fp": state["fp_nick"], "sym": state["sym_nick"]}
    table_problems: list[str] = []
    for kind, nick in nicks.items():
        table = tmp / lib._TABLE_FILENAME[kind]
        try:
            rows = {e["name"]: e["uri"] for e in lib._parse_table(table, kind)}
        except lib._TableUnreadable as exc:
            table_problems.append(f"{table.name} does not parse: {exc.problem}")
            continue
        if nick not in rows or not str(rows[nick]).startswith(URI_PREFIX):
            table_problems.append(f"{table.name} has no ${{KIPRJMOD}}-relative row {nick!r}")
    if table_problems:
        raise checkpoint.NotVerified(
            "CRITICAL: a library table is not what was intended",
            [checkpoint.mismatch("lib tables", "row", "present, project-relative", "; ".join(table_problems))],
        )

    parts_out: list[dict] = []
    for want in state["expected"]:
        symbol = symbols[want["symbol"]]
        fp_file = paths["footprints"] / f"{want['footprint']}.kicad_mod"
        fp_root = write_layer.load(fp_file)
        checks: list[dict] = []

        uri = _model_uri(fp_root) or ""
        target = _expand(uri, tmp)
        in_models = (
            target is not None
            and not target.is_symlink()
            and target.resolve().parent == paths["models"].resolve()
        )
        checks.append(
            {
                "check": "model_path_project_relative",
                "status": "pass" if in_models else "fail",
                "detail": uri if in_models else f"model path {uri!r} is not a ${{KIPRJMOD}}/... path inside {paths['models'].name}",
            }
        )
        present = target is not None and target.is_file() and target.stat().st_size > 0
        checks.append(
            {
                "check": "model_file_present",
                "status": "pass" if present else "fail",
                "detail": f"{want['model_file'].name} is in the revision" if present else f"no non-empty file at {uri!r}",
            }
        )
        have = _properties(symbol)
        missing = [k for k in MANDATORY if have.get(k, "") in _NOT_SET]
        footprint_ref = have.get("Footprint", "")
        nick, _, fp_name = footprint_ref.partition(":")
        if not missing and (nick != state["fp_nick"] or not (paths["footprints"] / f"{fp_name}.kicad_mod").is_file()):
            missing.append("Footprint (names no footprint in the project's library)")
        if have.get("LCSC") != want["lcsc_id"]:
            missing.append("LCSC (differs from the part's id)")
        if not _VERSION.search(have.get("Source", "")) or " " not in have.get("Source", "").strip():
            missing.append("Source (name and version)")
        checks.append(
            {
                "check": "mandatory_properties",
                "status": "fail" if missing else "pass",
                "detail": f"not set or not valid: {missing}" if missing else f"{', '.join(MANDATORY)} are set",
            }
        )
        comparison = _pin_pad_comparison(symbol, fp_root)
        if comparison["pins_without_pad"]:
            pin_pad_status, pin_pad_detail = "fail", "symbol pins without a copper pad: " + ", ".join(
                p["number"] for p in comparison["pins_without_pad"]
            )
        elif comparison["pads_without_pin"]:
            pin_pad_status, pin_pad_detail = "warn", (
                "footprint pads with no symbol pin (they cannot be connected): "
                + ", ".join(p["number"] for p in comparison["pads_without_pin"])
            )
        elif named := [p["number"] for p in comparison["mechanical_pads"] if p["kind"] == "shield_or_mounting_pad"]:
            # only the name says mechanical; these pads are plated and may carry a signal or ground
            pin_pad_status, pin_pad_detail = "warn", (
                "plated pads with no symbol pin, treated as mechanical by their shield or mounting name only "
                "(check the datasheet): " + ", ".join(named)
            )
        else:
            pin_pad_status, pin_pad_detail = "pass", f"verdict {comparison['verdict']}"
        checks.append({"check": "pin_pad_numbers", "status": pin_pad_status, "detail": pin_pad_detail})
        try:
            fit = courtyard.check(fp_root)
            fit_status = "pass" if fit["encloses"] else "fail"
            fit_detail = (
                f"the courtyard {fit['courtyard_box']} encloses every pad (they reach {fit['pads_box']})"
                if fit["encloses"]
                else courtyard.describe(fit)
            )
        except Exception as exc:  # noqa: BLE001
            fit_status, fit_detail = "incomplete", f"the courtyard could not be measured: {exc}"
        checks.append({"check": "courtyard_encloses_pads", "status": fit_status, "detail": fit_detail})
        render_check, evidence = _render_check(tmp, want["lcsc_id"], fp_file, render)
        checks.append(render_check)
        parts_out.append(
            {
                "lcsc_id": want["lcsc_id"],
                "symbol": f"{state['sym_nick']}:{want['symbol']}",
                "footprint": f"{state['fp_nick']}:{want['footprint']}",
                "model": uri,
                "normalised": want["normalised"],
                "checks": checks,
                "pin_pad_check": comparison,
                "evidence": evidence,
            }
        )
        if _tail_intervals_mm(fp_root) is not None:
            parts_out[-1]["note"] = (
                "through-hole part: its pin tails may stand below the board, so the model's Z offset was judged "
                "against the board slab only (a body shifted down by less than the board's thickness goes undetected by this check): "
                "look at the side-view renders in evidence"
            )
    failed = [(p["lcsc_id"], c) for p in parts_out for c in p["checks"] if c["status"] == "fail"]
    unrun = [(p["lcsc_id"], c) for p in parts_out for c in p["checks"] if c["status"] == "incomplete"]
    if failed or unrun:
        status = "failed" if failed else "incomplete"
        listing = [{"lcsc_id": i, "check": c["check"], "status": c["status"], "detail": c["detail"]} for i, c in failed + unrun]
        raise checkpoint.Failed(
            status,
            f"{len(failed)} check(s) failed and {len(unrun)} could not run: no revision was made",
            parts=parts_out,
            problems=listing,
            note=(
                "nothing was moved into place and the source project is untouched. A failed check names what "
                "to fix in the part's files, then propose again; an incomplete check could not run (it is "
                "never counted as clean), so fix what it names and call confirm_adopt_parts again."
            ),
        )
    return {
        "parts": parts_out,
        "libraries": {
            "symbols": f"{state['sym_nick']} ({paths['symbols'].relative_to(tmp).as_posix()})",
            "footprints": f"{state['fp_nick']} ({paths['footprints'].relative_to(tmp).as_posix()})",
            "models": paths["models"].relative_to(tmp).as_posix(),
        },
        "evidence_dir": EVIDENCE_DIR,
    }


def confirm_adopt_parts(
    pcb_path: str | Path,
    revision_token: str,
    render: Callable[[Path, Path, str], dict] | None = None,
    acknowledge_pin_pad: list[str] | None = None,
) -> dict:
    """Apply a proposal. ``render`` is for the module's own tests: no registered tool forwards it.
    A part with a PIN/PAD warning is adopted only when ``acknowledge_pin_pad`` names its LCSC id."""
    src = Path(pcb_path)
    payload, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    required = payload.get("ack_required", [])
    missing = sorted(set(required) - {str(a) for a in acknowledge_pin_pad or []})
    if missing:
        return {
            "status": "needs_acknowledgement",
            "pin_pad_acknowledgement_required": missing,
            "reason": f"PIN/PAD warning on {', '.join(missing)} (see the proposal's pin_pad_check): show it to the "
            "user, then retry with acknowledge_pin_pad naming those parts; " + checkpoint.KEPT_NOTE,
        }
    out_dir = Path(payload["out_dir"])
    problem = checkpoint.output_dir_problem(src, out_dir, what="the adopted project")
    if problem:
        return {"status": "error", "reason": problem}
    renderer = render or kicad_cli_render
    built = checkpoint.build_revision(
        out_dir,
        source_pcb=src,
        write=lambda tmp: _write(src, tmp, payload),
        verify=lambda tmp, state: _verify(state, renderer),
        success="adopted",
        before_verified="adopting the parts failed before a revision was verified",
    )
    if built["status"] != "adopted":
        return built
    _PENDING.spend(revision_token)
    for part in built["parts"]:
        for key in ("front", "front_without_model", "top"):
            if part["evidence"].get(key):
                part["evidence"][key] = str(out_dir / part["evidence"][key])
    warned = [str(p["lcsc_id"]) for p in built["parts"] if p["pin_pad_check"]["pads_without_pin"]]
    warning = ""
    if warned:
        warning = (
            f" PIN/PAD WARNING: {', '.join(warned)} have footprint pads with no symbol pin (check pin_pad_numbers, "
            "pin_pad_check.pads_without_pin): those pads cannot be connected. Tell the user."
        )
    named = {
        str(p["lcsc_id"]): [
            m["number"] for m in p["pin_pad_check"]["mechanical_pads"] if m["kind"] == "shield_or_mounting_pad"
        ]
        for p in built["parts"]
    }
    named = {k: v for k, v in named.items() if v}
    if named:
        warning = (warning or " PIN/PAD WARNING:") + (
            " " + "; ".join(f"{k}: {', '.join(v)}" for k, v in named.items())
            + " are plated pads with no symbol pin that count as mechanical by shield or mounting name only "
            "(check the datasheet). Tell the user."
        )
    return {
        **built,
        "output_pcb": str(out_dir / src.name),
        "output_dir": str(out_dir),
        "pin_pad_acknowledged": required,
        "pin_pad_verdict": "mismatch" if warned else (
            "match_with_mechanical_pads"
            if any(p["pin_pad_check"]["verdict"] == "match_with_mechanical_pads" for p in built["parts"])
            else "match"
        ),
        "note": (
            "every machine check passed on the saved files. Open the renders in evidence_dir: they show the "
            "model's height profile and a top view, and a sideways shift or rotation of the model is for you "
            "to judge there, not checked here." + warning
        ),
    }
