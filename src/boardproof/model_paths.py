"""Which 3D model paths of a board KiCad finds, and which it does not (issue 648).

``kicad-cli pcb render`` says nothing about a model it cannot find: exit 0, no line that names it. It leaves the
model out, or, for a ``.wrl`` or ``.wrz`` path only, draws a STEP file of the same name from another folder, with that
file's own origin. ``check_board`` reads every ``(model "...")`` of a board and names the paths that do not resolve.

The rules are those of KiCad 10.0.9 (``filename_resolver.cpp``, ``common.cpp``, ``3d_cache.cpp``,
``model_substitution_helpers.cpp``), each rendered with kicad-cli before it was written down here. Path variables are
expanded by ``footprint_proof.ProvenResolver``; what it cannot prove (a variable nobody defines, a project text variable of
the same name, two sources that differ, settings that cannot be read) is ``not_checked`` with its reason, never resolved.
Only the path is judged: the content of a model file is not read, so a file that exists but holds no model counts as
resolved. A hidden model is not drawn and is only counted. Read-only.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from boardproof import fab_assembly, output_detail, raw_geometry, write_layer
from boardproof.footprint_proof import _VARIABLE, ProvenResolver, Unproven, _collapsed

_EMBEDDED = "kicad-embed://"
_OLDER = (re.compile(r"KICAD\d+_(3DMODEL_DIR)|.*KISYS3DMOD.*"), re.compile(r"KICAD\d+_(3RD_PARTY)"))
# the variables KiCad defines itself whose folders it also searches for a STEP file of the same name
_SEARCHED = ("3DMODEL_DIR", "3RD_PARTY", "SYMBOL_DIR", "TEMPLATE_DIR", "DESIGN_BLOCK_DIR")
_WRL = (".wrl", ".wrz")
_STEP = (".step.gz", ".stp.gz", ".step", ".stp", ".stpz", ".iges", ".igs")
# the endings drawn in a render, letter by letter: on Linux m.Step is not, nor are m.STP.GZ and m.STEP.GZ, although KiCad's
# loader names those two; x3d is left out: not measured
_LOADED = ("stp", "STP", "stpZ", "stpz", "STPZ", "step", "STEP", "stp.gz", "step.gz", "igs", "IGS", "iges", "IGES",
           "wrl", "WRL", "wrz", "WRZ")
_NAME = re.compile(r"[A-Za-z0-9_]+")  # of a path variable; KiCad also reads ":" and other letters, but not "-", "." or a space
# KiCad takes these from the project before it looks at the environment or its settings
_PROJECT_NAMES = {"PROJECTNAME", "CURRENT_DATE", "CURRENT_TIME_HH_MM_SS", "CURRENT_TIME_LOCALE", "VCSHASH", "VCSSHORTHASH"}
_MAX_SEARCHED = 200_000  # files and folders looked at for STEP files of the same name

NOT_READ = ("Only the path is checked: a model file, or the data of an embedded one, that is there but is damaged, cannot be read or is "
            "another part counts as resolved.")
UNRELIABLE = (
    "A 3D picture of this board is not reliable: the paths of {n} of its {total} visible 3D models do not resolve or could not be checked. "
    "kicad-cli reports success and does not name them: it leaves such a model out or, for a .wrl path, draws a STEP "
    "file of the same name from another folder, which can sit in the wrong place. A 2D plot is not affected."
)


class _Missing(Exception):
    """KiCad finds no file for the path; the text says where it looked."""


class _Empty(_Missing):
    """The file is there and holds nothing: KiCad draws nothing and looks for no replacement."""


class _NotLoaded(Unproven):
    """The file is there, but its ending is not one KiCad is known to load; KiCad looks for no replacement."""


def _loadable(name: str) -> None:
    if not name.endswith(tuple(f".{ending}" for ending in _LOADED)):
        raise _NotLoaded(f"KiCad is not known to load a model file with the ending of {name!r} (upper and lower case count)")


def _stem(name: str) -> str:
    """The file name as KiCad compares it for a replacement: one 3D extension off, lower case, ``-`` and space as ``_``."""
    low = name.lower()
    for ext in (*_STEP, *_WRL):
        if low.endswith(ext) and len(low) > len(ext):
            low = low[: -len(ext)]
            break
    return low.replace("-", "_").replace(" ", "_")


class _Models(ProvenResolver):
    def __init__(self, board: Path, embedded: set[str]) -> None:
        super().__init__(board.absolute().parent, [board])
        self.embedded = embedded  # names of the board's embedded files that hold data
        self.text_variables = self._text_variables()
        self.settings = self._configured()
        self._steps: dict[str, list[str]] | None = None
        self.search_gaps: list[str] = []

    def _variable(self, name: str) -> str:
        if not _NAME.fullmatch(name):
            raise Unproven(f"this check reads only A-Z, a-z, 0-9 and _ in the name of a path variable, not {name!r}, which KiCad may read otherwise")
        if name in _PROJECT_NAMES:
            raise Unproven(f"{name} is a variable KiCad fills from the project itself")
        if name not in self.text_variables and name not in os.environ and name not in self.settings:
            for older in _OLDER:
                match = older.fullmatch(name)
                if match:
                    name = f"KICAD{self.major}_{match[1] or '3DMODEL_DIR'}"
                    break
        value = super()._variable(name)
        if name == f"KICAD{self.major}_3DMODEL_DIR" and name not in os.environ and name not in self.settings and not os.path.isdir(value):
            raise Unproven(f"{name} is not set and KiCad's own 3D model folder {value} does not exist (are the 3D models installed?)")
        return value

    def find(self, text: str, library: str, embedded: set[str]) -> None:
        """Returns when KiCad finds a file for the model path ``text``; else ``_Missing`` or ``Unproven``."""
        for spelling in self.project_dirs:
            self.project_dir = spelling
            self._find(text, library, embedded)

    def _find(self, text: str, library: str, embedded: set[str]) -> None:
        if not text:
            raise _Missing("the path is empty")
        if os.sep != "\\":
            text = text.replace("\\", "/")
        elif "%" in text:
            raise Unproven("the path holds a %, which KiCad reads as a variable on Windows")
        expanded = _VARIABLE.sub(lambda m: self._variable(m[1] if m[1] is not None else m[2]), text)
        if "$" in expanded:
            raise Unproven("the path holds a $ in a form this check does not read")
        if expanded.startswith(_EMBEDDED):
            if expanded[len(_EMBEDDED):] not in embedded | self.embedded:
                raise _Missing("neither the footprint nor the board holds the data of an embedded file of that name")
            return _loadable(expanded)
        absolute = os.path.isabs(expanded)
        if text.startswith(("${", "$(")):
            if not absolute:
                raise Unproven("the variable does not hold an absolute path")
            return self._file([expanded], "there is no such file")
        if absolute and os.path.isfile(expanded):
            return self._file([expanded], "")
        in_project = f"{self.project_dir}/{expanded}"  # KiCad joins the texts, so also behind a leading slash
        if not absolute and os.path.isfile(expanded) and not (
                os.path.isfile(in_project) and os.path.samefile(expanded, in_project)):
            raise Unproven("a file of that name lies in the working directory of this process, which KiCad looks at first")
        if os.path.isfile(in_project):
            return self._file([in_project], "")
        if absolute:
            raise _Missing("there is no such file")
        if re.match(r"[A-Za-z]:[\\/]", expanded):
            raise _Missing("there is no such file on this machine (an absolute Windows path)")
        alias = re.match(r":?([^:]+):(.+)", expanded)
        if alias:
            return self._file([f"{self._alias(alias[1])}/{alias[2]}"], "there is no such file under the folder of that name")
        folder = self._library_folder(library)
        if folder and os.path.isfile(f"{folder}/{expanded}"):
            return self._file([f"{folder}/{expanded}"], "")
        return self._file([f"{self._variable(f'KICAD{self.major}_3DMODEL_DIR')}/{expanded}"],
                          "there is no such file in the project folder, the footprint's library folder or KiCad's 3D model folder")

    def _alias(self, name: str) -> str:
        """The folder of the old form ``NAME:path``: KiCad knows the names of its settings and its own variables, but not
        those of a footprint folder, of ``KICAD_PTEMPLATES`` or with an address (``://``) as value."""
        if name not in self.settings and name != f"KICAD{self.major}_3DMODEL_DIR":
            raise Unproven(f"the path starts with the name {name!r}, which is not a path variable of KiCad's settings")
        value = self._variable(name)
        if re.fullmatch(r"KICAD.*_FOOTPRINT_DIR|KICAD_PTEMPLATES", name) or "://" in value:
            raise Unproven(f"KiCad does not look for models under the name {name!r}")
        return value

    def _library_folder(self, nick: str) -> str | None:
        """The folder of the footprint's library; None when no table declares the nickname."""
        if not nick:
            return None
        for table in (self.project_dir / "fp-lib-table", self.config / "fp-lib-table"):
            entry = self._declared(table, nick, required=False)
            if entry is not None:
                return str(self._path(entry[1], f"the uri of library {nick!r}"))
        return None

    @staticmethod
    def _file(places: list[str], missing: str) -> None:
        for place in places:
            if os.path.isfile(place):
                file = _collapsed(place, "the path")
                if os.path.getsize(file) == 0:
                    raise _Empty(f"the file {file} is empty")
                return _loadable(file.name)
        raise _Missing(f"{missing} ({', '.join(places)})")

    def replacements(self, text: str) -> list[str]:
        """The STEP files kicad-cli may draw for the ``.wrl`` path ``text`` it does not find: those of the same folder
        name when there are any, else every one of that name (KiCad takes the first its search meets)."""
        if self._steps is None:
            self._steps = self._catalog()
        parts = re.split(r"[\\/]" if os.sep == "\\" else "/", text)  # here KiCad does not swap a backslash
        found = self._steps.get(_stem(parts[-1]), [])
        folder = parts[-2].lower() if len(parts) > 1 else ""
        return [f for f in found if Path(f).parent.name.lower() == folder] or found

    def _catalog(self) -> dict[str, list[str]]:
        """The STEP files of every folder KiCad searches, by ``_stem``. It skips what is hidden, and so does this. A link
        to a folder, which KiCad follows, is not followed but named as a gap."""
        roots = {str(self.project_dirs[0])}
        try:
            common = json.loads((self.config / "kicad_common.json").read_text(encoding="utf-8"))
            roots.update(os.path.realpath(folder) for folder in (common.get("system") or {}).get("extra_3d_search_dirs") or [])
        except FileNotFoundError:
            pass
        except Exception:  # noqa: BLE001 - a folder may be named there
            self.search_gaps.append("the extra 3D search folders of KiCad's settings")
        for name in sorted({*self.settings, *(f"KICAD{self.major}_{s}" for s in _SEARCHED), "KICAD_USER_TEMPLATE_DIR"}):
            if re.fullmatch(r"KICAD.*_FOOTPRINT_DIR", name) or name == "KIPRJMOD":
                continue
            try:
                roots.add(os.path.realpath(self._path("${" + name + "}", name)))
            except Unproven:
                self.search_gaps.append(name)
        steps: dict[str, list[str]] = {}
        seen: set[str] = set()
        looked = 0
        for root in sorted(roots):
            for folder, dirs, files in os.walk(root):
                if folder in seen:  # a root inside another root
                    dirs.clear()
                    continue
                seen.add(folder)
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                self.search_gaps += [f"the linked folder {os.path.join(folder, d)}" for d in dirs if os.path.islink(os.path.join(folder, d))]
                looked += 1 + len(files)
                if looked > _MAX_SEARCHED:
                    self.search_gaps.append(f"everything after the first {_MAX_SEARCHED} files")
                    return steps
                for file in files:
                    if file.lower().endswith(_STEP) and not file.startswith("."):
                        steps.setdefault(_stem(file), []).append(os.path.join(folder, file))
        return steps


def _embedded(node: Any) -> set[str]:
    """The names of the embedded files of a footprint or board that hold their data (a bare name is not drawn)."""
    return {str(file.find("name").get_string(0)) for table in node.find_children("embedded_files")
            for file in table.find_children("file") if file.find("name") is not None and file.find("data") is not None}


def _hidden(model: Any) -> bool:
    for child in model.children[1:]:
        if child.is_atom and str(child.value) == "hide":
            return True
        if not child.is_atom and child.name == "hide":
            return not child.children or str(child.children[0].value) in ("yes", "true")
    return False


_FIDUCIAL = {"pad_prop_fiducial_glob", "pad_prop_fiducial_loc"}
_NOT_BOUGHT = {"exclude_from_bom", "exclude_from_pos_files"}


def _needs_no_model(node: Any, lib_id: str) -> bool:
    """Whether the footprint is proven to be a net tie, mounting hole, fiducial, test point or a drawing without pads that
    is not bought. The kind alone is no proof (a bought shunt or antenna can have net-tie pads), so the board's own marks
    must say so as well. Holes, ties and fiducials need only the parts-list mark: a schematic sync leaves only that one."""
    marked = fab_assembly._attributes(node)
    if "exclude_from_bom" not in marked:
        return False
    pads = node.find_children("pad")
    numbers = {str(pad.get_string(0) or "") for pad in pads}
    if numbers == {""} and all(
            _FIDUCIAL & {str(a) for prop in pad.find_children("property") for a in fab_assembly._atoms(prop)} for pad in pads):
        return True
    if fab_assembly._bare_kind(node, lib_id, frozenset({"exclude_from_bom"})):
        return True
    return _NOT_BOUGHT <= marked and (not pads or (len(numbers) == 1 and "testpoint" in lib_id.lower()))


def footprints_without_model(root: Any) -> list[dict[str, str]]:
    """``{reference, footprint}`` of the footprints of the board ``root`` that name no 3D model that is drawn: none, only
    hidden ones, or an empty path (issue 934). Left out only where the board proves both the kind and that nothing is bought:
    a net tie, mounting hole (``fab_assembly``) or fiducial (unnumbered pads that all carry KiCad's fiducial pad property)
    excluded from the parts list; a test point (a TestPoint footprint with one pad number) or a footprint without pads
    excluded from parts list and position files."""
    rows = []
    for node in (*root.find_children("footprint"), *root.find_children("module")):
        if any(model.get_string(0) and not _hidden(model) for model in node.find_children("model")):
            continue
        lib_id = str(node.get_string(0) or "")
        if not _needs_no_model(node, lib_id):
            rows.append({"reference": raw_geometry.reference_of(node) or "(no reference)", "footprint": lib_id})
    return sorted(rows, key=lambda r: r["reference"])


def check_board(pcb_path: str | Path, detail: bool = False, board_root: Any = None) -> dict[str, Any]:
    """Every 3D model path of the board, resolved as KiCad does. ``all_resolved`` is true only when each visible model
    has a file, and says nothing of the footprints that name none (``footprints_without_model``). Every other path is in one list, with its footprints and the reason: ``may_be_replaced`` (a ``.wrl`` path
    for which kicad-cli may draw one of ``files``; ``state`` says whether the path is unresolved or not checked),
    ``unresolved`` (no file: left out) or ``not_checked``. ``warning`` is present whenever ``all_resolved`` is false.
    Never raises for a board that cannot be read: ``status`` is then ``incomplete``.
    ``board_root``: a tree of ``pcb_path`` already read; it is only read."""
    board = Path(pcb_path)
    try:
        root = write_layer.load(board) if board_root is None else board_root
        uses: dict[tuple, list[str]] = {}
        hidden = 0
        for footprint in (*root.find_children("footprint"), *root.find_children("module")):
            library = str(footprint.get_string(0) or "").rpartition(":")[0]
            own = frozenset(_embedded(footprint))
            name = raw_geometry.reference_of(footprint) or "(no reference)"
            for model in footprint.find_children("model"):
                if _hidden(model):
                    hidden += 1
                    continue
                uses.setdefault((str(model.get_string(0) or ""), library, own), []).append(name)
        embedded = _embedded(root)
        bare = [r["reference"] for r in footprints_without_model(root)]
    except Exception as exc:  # noqa: BLE001 - a board that cannot be read is never one whose models resolve
        return {"status": "incomplete", "all_resolved": False, "board": board.name, "reason": f"the board could not be read: {type(exc).__name__}: {exc}",
                "warning": "The 3D model paths of this board were not checked, so a 3D picture of it is not reliable. A 2D plot is not affected."}

    resolver: _Models | None = None
    refused = ""
    if uses:
        try:
            resolver = _Models(board, embedded)
        except Exception as exc:  # noqa: BLE001 - no kicad-cli, another major version, settings that cannot be read
            refused = str(exc) or type(exc).__name__
    lists: dict[str, dict[tuple[str, str], list[str]]] = {"unresolved": {}, "not_checked": {}}
    present: set[tuple[str, str]] = set()  # paths (with the reason: a relative one depends on the library) whose file is there: KiCad looks for no replacement
    replaced: list[dict[str, Any]] = []
    total = sum(len(names) for names in uses.values())
    bad = 0
    for (text, library, own), names in uses.items():
        try:
            if resolver is None:
                raise Unproven(refused)
            resolver.find(text, library, set(own))
            continue
        except _Missing as exc:
            kind, reason, there = "unresolved", str(exc), isinstance(exc, _Empty)
        except Exception as exc:  # noqa: BLE001 - what cannot be told is not checked, never resolved
            kind, reason, there = "not_checked", str(exc) or type(exc).__name__, isinstance(exc, _NotLoaded)
        if there:
            present.add((text, reason))
        bad += len(names)
        lists[kind].setdefault((text, reason), []).extend(names)

    out: dict[str, Any] = {"status": "ok" if not lists["not_checked"] else "incomplete", "all_resolved": bad == 0,
                           **output_detail.listing("footprints_without_model", bare, detail), "board": board.name,
                           "models": total, "hidden_models": hidden}
    for kind, found in lists.items():
        entries = []
        for (text, reason), names in sorted(found.items()):
            entry = {"path": text, "reason": reason, **output_detail.listing("footprints", sorted(names), detail)}
            files = resolver.replacements(text) if resolver is not None and (text, reason) not in present and text.lower().endswith(_WRL) else []
            if files:
                which = ("kicad-cli may draw this file" if len(files) == 1 and not resolver.search_gaps else
                         "it is not known which file kicad-cli draws" + (", see replacement_search_gaps" if resolver.search_gaps else ""))
                replaced.append({**entry, "state": kind, "which": which, **output_detail.listing("files", files, detail)})
            else:
                entries.append(entry)
        out.update(output_detail.listing(kind, entries, detail))
    out.update(output_detail.listing("may_be_replaced", replaced, detail))
    if resolver is not None and resolver.search_gaps:
        out.update(output_detail.listing("replacement_search_gaps", resolver.search_gaps, detail))
    if bad:
        out["warning"] = UNRELIABLE.format(n=bad, total=total)
    return {**out, "note": NOT_READ}
