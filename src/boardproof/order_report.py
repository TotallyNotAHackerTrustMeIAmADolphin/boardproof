"""The report the owner opens beside the order files (issue 810).

One self-contained HTML page, ``NAME``, in the output folder: board and revision, time, the verdict of the main check, every
sentence of ``tell_the_owner`` as ``owner_report`` made it (no second list), what was not checked, a picture of each side and
the SHA-256 of the board file and of every order file. A report of an export without the checks says in its first line that
nothing was checked. ``check`` compares the fingerprints with the files on disk.

The sentences stand in three groups, what stands against an order first (``KINDS``), each under a short headline; long lists are folded. The page loads nothing:
the style is inside, the pictures are data, and a content policy refuses the rest. Every text is escaped. No sentence is
ever edited: one that holds a folder of this machine is left out as a whole, with its headline kept.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from boardproof import kicad_cli, owner_report, title_block, write_layer

NAME = "boardproof_report.html"
NOTE = ("This report is for the owner of the board, not for the assistant: tell them where it is and that they open it with "
        "a double click.")
NOTHING_CHECKED = ("Nothing was checked: these order files were written without any check of the board. Ask your assistant to "
                   "run the checks before an order and open the report that this run writes.")
SWITCHED_OFF = ("Nothing was checked: the checks were switched off for this export by the call that wrote the files. Ask your "
                "assistant to run the checks before an order and open the report that this run writes.")
NO_GO_AHEAD = "An empty or short list is no go-ahead for an order."
WITHHELD = "This point holds a folder of this computer and is left out here; ask your assistant for it."
FIX, DECIDE, UNCHECKED = "Stands against an order", "Small, or for you to judge", "Not known"
_GROUPS = {owner_report.STANDS: FIX, owner_report.SMALL: DECIDE, owner_report.UNKNOWN_SIDE: UNCHECKED}
# The headline of each kind of sentence (``owner_report.Said.kind``); the group is its side (``owner_report.sentence_side``).
_HEADLINES: dict[str, str] = {
    "unconnected": "Connections are missing",
    "violations": "Design rule errors",
    "file_nets": "Wrong nets in file",
    "stale_fill": "Copper pour out of date",
    "parity": "Board and schematic differ",
    "edge_on": "Copper on board edge",
    "edge_close": "Copper near board edge",
    "edge_within": "Copper barely near edge",
    "net_names": "Net names differ",
    "warnings": "Further KiCad warnings",
    "switched_off": "KiCad checks switched off",
    "turned_down": "KiCad checks turned down",
    "rules_lower": "Custom rules lower checks",
    "narrow": "Tracks narrower than planned",
    "loosened": "Design rules were loosened",
    "looser": "Rules looser than fab",
    "edge_maybe": "Copper perhaps near edge",
    "own:via_in_pad": "Holes under solder paste",
    "own:footprint_zone_against_library": "Keepouts away from parts",
    "own:testpoint_distance": "Test points too close",
    "own:tuning_profile_track_geometries": "Controlled impedance tracks",
    "not_certified": "No pass is possible",
    "gate_stands": "Main check not passed",
    "not_graded": "Board could not be graded",
    "parity_not_compared": "Schematic was not compared",
    "lowered_unread": "Switched-off checks unknown",
    "width_unchecked": "Track widths not checked",
    "loosening_unknown": "Rule changes not compared",
    "own_missing": "Own checks did not run",
    "own_unread": "Own check not complete",
    "own_gaps": "Further checks not complete",
    "guarded": "A check failed",
    "gate_not_run": "Main check did not run",
    "fab_unchecked": "Fab limits not checked",
    "fab_unproven": "Fab limits not proven",
    "fab_outside": "Beyond fab limits",
    "fab_web": "Thin solder mask strips",
    "fab_not_measured": "Fab limits not proven",
    "fab_unpublished": "Fab limits not checked",
    "edge_unmeasured": "Some copper not measured",
    "no_part_check": "Part numbers not compared",
    "not_certified_unpinned": "No pass is possible",
}
# The headlines of an item's sentences: (with findings or warnings, when it could not be completed).
_ITEM_HEADLINES = {
    "schematic_check": ("Schematic check findings", "Schematic check not complete"),
    "vias_in_pads": ("Holes in solder pads", "Solder pads not checked"),
    "bom_fields": ("Gaps in parts list", "Parts list not checked"),
    "silkscreen_minimums": ("Small silkscreen texts", "Silkscreen texts not checked"),
    "decoupling_distance": ("Capacitors far from parts", "Capacitors not checked"),
    "copper_to_edge": ("Copper near board edge", "Board edge not checked"),
    "fab_limits": ("Beyond fab limits", "Fab limits not checked"),
    "revision_marking": ("Revision marking differs", "Revision not checked"),
    "order_files": ("Check the order files", "Order files not complete"),
    "order_files_match": ("Order files differ", "Order files not compared"),
    "part_review": ("Parts to look at", "Parts not all compared"),
    "polarity": ("Polarised parts to check", "Polarised parts not all judged"),
}
_UNKNOWN_HEAD = "Further finding"


def _headed(kind: str | None) -> tuple[str, str]:
    """(group, headline) of a sentence; one of an unknown kind, or without one, stands against the order."""
    group = _GROUPS[owner_report.sentence_side(kind)]
    text = str(kind).removeprefix("minor:").removeprefix("stands:")  # moved to another group: the headline stays
    if text.startswith("item:"):
        _, name, how, *_ = [*text.split(":"), "", ""]
        heads = _ITEM_HEADLINES.get(name)
        return group, heads[how == "unrun"] if heads else _UNKNOWN_HEAD
    return group, _HEADLINES.get(text, _UNKNOWN_HEAD)


KINDS: dict[str, tuple[str, str]] = {kind: _headed(kind) for kind in [*_HEADLINES, *(
    f"item:{name}:{how}:{end}" for name in _ITEM_HEADLINES for how in ("found", "unrun")
    for end in (owner_report.STANDS, owner_report.SMALL, owner_report.UNKNOWN_SIDE))]}
_NAMES = re.compile(r"((?:[^\s,;:()]+, ){8,})[^\s,;:()]+")  # a long run of names inside one sentence
_FINGERPRINT = re.compile(r'<script type="application/json" id="boardproof-fingerprint">(.*?)</script>', re.DOTALL)
# silkscreen (top, bottom) and board outline of KiCad's default theme, in colours that show on white
_ON_WHITE = ((b"#F2EDA1", b"#1A7A3C"), (b"#E8B2A7", b"#1A7A3C"), (b"#D0D2CD", b"#222222"))
_SIDES = (("Top side", "F.Cu,F.SilkS,Edge.Cuts", False), ("Bottom side, seen from below", "B.Cu,B.SilkS,Edge.Cuts", True))


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def remove_older(output_dir: Path) -> str | None:
    """Remove the report of an earlier run before new order files are written. None, or why it could not be removed."""
    if output_dir.exists() and not output_dir.is_dir():
        return "output_dir is not a folder, so no order file was written"
    try:
        (output_dir / NAME).unlink(missing_ok=True)
    except OSError as exc:
        return (f"the older report {NAME} in the output folder could not be removed ({type(exc).__name__}), so no order "
                "file was written: it would stand beside files it does not describe")
    return None


# --------------------------------------------------------------------------- no folder of this machine


def _known(folders: Iterable[str | Path | None]) -> list[str]:
    """The full paths of ``folders``, of the temporary folder and of the home folder; never a relative form."""
    found: set[str] = set()
    for folder in [*folders, tempfile.gettempdir(), Path.home()]:
        if folder is None or str(folder) == "":
            continue
        for form in (Path(folder).absolute(), Path(folder).resolve()):
            if len(form.parts) > 1:
                found |= {str(form), form.as_posix()}
    return sorted(found)


def holds_folder(text: str, folders: list[str]) -> bool:
    return any(re.search(re.escape(folder) + r"(?![\w.-])", text) for folder in folders)


def folded(sentence: str) -> str:
    """``sentence`` with each long run of names cut to its first five and the number of the others."""
    def cut(match: re.Match) -> str:
        run = match.group(0)
        names = run.rstrip(".").split(", ")
        return f"{', '.join(names[:5])} and {len(names) - 5} more{'.' if run.endswith('.') else ''}"

    return _NAMES.sub(cut, sentence)


def _walk(folder: Path) -> Iterable[Path]:
    """Every file under ``folder``, linked folders included, each folder once."""
    seen: set[str] = set()
    for directory, dirs, names in os.walk(folder, followlinks=True):
        real = os.path.realpath(directory)
        if real in seen:
            dirs[:] = []
            continue
        seen.add(real)
        dirs.sort()
        yield from (Path(directory) / name for name in sorted(names))


def _order_files(folder: Path) -> list[Path]:
    from boardproof.pre_order_check import _ORDER_SUFFIX  # lazy: it imports this module

    return [path for path in _walk(folder) if _ORDER_SUFFIX.search(path.name)]


# --------------------------------------------------------------------------- the pictures and the title


def _pictures(copy: Path, scratch: Path) -> list[tuple[str, str | None]]:
    out: list[tuple[str, str | None]] = []
    for number, (title, layers, mirror) in enumerate(_SIDES):
        target = scratch / f"side{number}.svg"
        args = ["pcb", "export", "svg", "--mode-single", "--fit-page-to-board", "--exclude-drawing-sheet", "--layers", layers,
                *(["--mirror"] if mirror else []), "-o", str(target), str(copy)]
        try:
            done = kicad_cli._run(args)
            if done.returncode != 0:
                raise OSError("kicad-cli failed")
            svg = target.read_bytes()
            for pale, seen in _ON_WHITE:  # KiCad's theme is made for a dark screen
                svg = svg.replace(pale, seen)
            out.append((title, "data:image/svg+xml;base64," + base64.b64encode(svg).decode("ascii")))
        except Exception:  # noqa: BLE001 - said in the page, never at the cost of the report
            out.append((title, None))
    return out


def _board_facts(copy: Path) -> dict[str, str]:
    fields = title_block.read_fields(write_layer.load(copy), copy.name)
    return {key: str(fields.get(key, "")) for key in ("title", "rev", "date")}


# --------------------------------------------------------------------------- the page


@dataclass
class Content:
    """What one report says. ``entries`` None: no check ran."""

    verdict: str | None = None
    entries: list[str] | None = None  # the sentences of the answer
    told: list[list] = field(default_factory=list)  # [kind, sentence, sentence in full] of the same list
    not_checked: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)  # what went wrong while the order files were made
    notices: list[str] = field(default_factory=list)
    first: str | None = None  # the first line, where the standard one would not be true


_VERDICTS = {
    "PASS": "PASS. The main check found no missing connection and no broken design rule. It does not say that the board is "
            "fit to be ordered.",
    "FAIL": "FAIL. The main check found faults.",
    "INCOMPLETE": "INCOMPLETE. The main check could not finish its proof, so it says nothing good about the board.",
}


def _told(content: Content) -> list[list]:
    if len(content.told) == len(content.entries or []):
        return content.told
    plain = [str(e).replace("[cut here; see the lists of the answer]", "[cut here]") for e in content.entries or []]
    return [[getattr(e, "kind", None), text, text] for e, text in zip(content.entries or [], plain, strict=True)]


def _said_already(problem: str, told: list[list], folders: list[str]) -> bool:
    """Whether a sentence that the page shows says ``problem``, the names behind its count included: "U1" is not said by
    "U10", and a sentence that is left out says nothing."""
    core = problem.rstrip(".")
    wanted = [re.compile(re.escape(t) + r"(?![\w-]|, )") for t in (core, core.split(" are ", 1)[-1])]
    shown = [(a, b) for _, a, b in told if not (holds_folder(a, folders) or holds_folder(b, folders))]
    return any(pattern.search(text) for pattern in wanted for row in shown for text in row)


def _page(name: str, facts: dict[str, str] | None, when: str, content: Content, pictures: list[tuple[str, str | None]],
          files: list[dict[str, str]], board_sha: str | None, others: list[str], folders: list[str]) -> str:
    def e(text: str) -> str:
        return html.escape(WITHHELD if holds_folder(text, folders) else text, quote=True)

    def point(sentence: str, full: str) -> str:
        if holds_folder(sentence, folders) or holds_folder(full, folders):
            return f"<p>{html.escape(WITHHELD)}</p>"
        shown = folded(sentence)
        whole = [t for t in dict.fromkeys((sentence, full)) if t != shown]
        more = "".join(f"<p>{e(t)}</p>" for t in whole)
        return f"<p>{e(shown)}</p>" + (f'<details><summary>Show all of it</summary>{more}</details>' if more else "")

    checked = content.entries is not None
    told = _told(content)
    groups = {group: [row for row in told if _headed(row[0])[0] == group] for group in (FIX, DECIDE, UNCHECKED)}
    out = ['<!DOCTYPE html>', '<html lang="en">', '<head>', '<meta charset="utf-8">',
           '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; img-src data:; style-src \'unsafe-inline\'">',
           '<meta name="viewport" content="width=device-width, initial-scale=1">',
           f'<title>Report for {e(name)}</title>',
           '<style>body{font-family:sans-serif;max-width:72em;margin:1.5em auto;padding:0 1em;line-height:1.45}'
           '.first{font-weight:bold;font-size:1.1em;border:2px solid #a00;padding:.6em .8em}'
           '.counts{display:flex;gap:1em;flex-wrap:wrap;padding:0;list-style:none}'
           '.counts li{border:1px solid #999;padding:.4em .9em}.counts b{font-size:1.5em;margin-right:.4em}'
           'h3{margin:1em 0 0;font-size:1.05em}p{margin:.3em 0}details{color:#444;font-size:.92em}summary{cursor:pointer}'
           'img{width:100%;height:auto;border:1px solid #999}td,th{text-align:left;padding:.2em .6em;vertical-align:top}'
           'code{word-break:break-all}.plainlist li::first-letter{text-transform:uppercase}</style>',
           '</head>', '<body>']
    first = content.first or (NOTHING_CHECKED if not checked else "Read every point below before you order this board.")
    out.append(f'<p class="first">{e(first)}</p>')
    out.append(f'<h1>{e(name)}</h1>')
    if facts is None:
        out.append('<p>Title and revision could not be read from the board.</p>')
    else:
        out.append(f'<p>Title: {e(facts["title"] or "(none stated)")}. Revision: {e(facts["rev"] or "(none stated)")}. '
                   f'Date on the board: {e(facts["date"] or "(none stated)")}.</p>')
    out.append(f'<p>Report written: {e(when)}</p>')
    if not checked:
        said_result = "Not run."
    else:
        said_result = _VERDICTS.get(content.verdict or "", f"{content.verdict or 'Not run or failed'}. This is no pass.")
    out.append(f'<p><b>Result of the main check:</b> {e(said_result)}</p>')
    for notice in content.notices:
        out.append(f'<p class="first">{e(notice)}</p>')
    if others:
        out.append('<p class="first">Other order files in this folder were not written by this run and were not checked. Do not '
                   f'send them with this order: {e(", ".join(others))}</p>')
    if checked:
        out.append('<ul class="counts">' + "".join(f'<li><b>{len(rows)}</b>{e(group)}</li>' for group, rows in groups.items())
                   + f'</ul><p>{e(NO_GO_AHEAD)}</p>')
        for group, rows in groups.items():
            out.append(f'<h2>{e(group)} ({len(rows)})</h2>')
            for kind, sentence, full in rows:
                out.append(f'<h3>{e(_headed(kind)[1])}</h3>{point(sentence, full)}')
    problems = [p for p in content.problems if not _said_already(p, told, folders)]
    if problems:
        out.append('<h2>Problems while the order files were made</h2>')
        out += [point(p, p) for p in problems]
    out.append('<h2>What was not checked</h2><ul class="plainlist">')
    missing = content.not_checked if checked else ["Everything: no check of the board was run."]
    out += [f'<li>{e(t)}</li>' for t in missing]
    out.append('</ul><h2>Pictures</h2>')
    for title, data in pictures:
        out.append(f'<h3>{e(title)}</h3>')
        out.append(f'<img alt="{e(title)}" src="{data}">' if data else '<p>This picture could not be made.</p>')
    out.append('<h2>Which files this report is for</h2><p>It holds only for files with exactly these fingerprints (SHA-256). '
               'A change of the schematic, the project settings or the design rules does not show in them. To see whether the '
               'files are still the same, ask your assistant to check this report.</p><table><tr><th>File</th><th>Fingerprint</th></tr>')
    rows = [(f"{name} (board)", board_sha or "none: the board changed or could not be read")]
    rows += [(f["name"], f["sha256"] or "none: not readable") for f in files]
    out += [f'<tr><td>{e(n)}</td><td><code>{html.escape(s)}</code></td></tr>' for n, s in rows]
    out.append('</table>')
    if not files:
        out.append('<p>No order file was written.</p>')
    data = json.dumps({"board": {"name": name, "sha256": board_sha}, "files": files}).replace("<", "\\u003c")
    out.append(f'<script type="application/json" id="boardproof-fingerprint">{data}</script>')
    out += ['</body>', '</html>', '']
    return "\n".join(out)


def _hash_or_none(path: Path) -> str | None:
    try:
        return sha256(path)
    except OSError:
        return None


def publish(pcb_path: str | Path, output_dir: str | Path, *, board_sha: str | None, files: Iterable[str | Path],
          content: Content, folders: Iterable[str | Path | None] = ()) -> Path:
    """Write the report into ``output_dir`` and return its path. ``board_sha``: the board's hash from before the checks and
    the export; when the board has another hash now, the report says so and names none. Raises OSError when it cannot
    be written, and then leaves no report."""
    pcb, out = Path(pcb_path), Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    target = out / NAME
    target.unlink(missing_ok=True)
    known = _known([pcb.parent, out, *folders])
    written = {Path(f).resolve() for f in files}
    others = [Path(os.path.relpath(f, out)).as_posix() for f in _order_files(out) if f.resolve() not in written]
    rows = []
    files = [Path(f) for f in files]
    for path in sorted(set(files)):
        rows.append({"name": Path(os.path.relpath(path, out)).as_posix(), "sha256": _hash_or_none(path)})
    with tempfile.TemporaryDirectory(prefix="boardproof-report-") as scratch_name:
        scratch = Path(scratch_name)
        copy = scratch / pcb.name
        try:
            shutil.copyfile(pcb, copy)
            now = sha256(copy)
        except OSError:
            now = None
        if now is None or now != board_sha:
            content.notices.append("The board file changed or could not be read while this ran, so what stands here may not "
                                   "belong to it. Run the checks again.")
            board_sha = None
        try:
            facts = _board_facts(copy)
        except Exception:  # noqa: BLE001 - said in the page
            facts = None
        pictures = _pictures(copy, scratch) if now is not None else [(title, None) for title, _, _ in _SIDES]
    when = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    text = _page(pcb.name, facts, when, content, pictures, rows, board_sha, others, known)
    handle, temp = tempfile.mkstemp(prefix=".report-", suffix=".tmp", dir=out)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", errors="replace", newline="\n") as stream:
            stream.write(text)
        os.chmod(temp, 0o644)  # mkstemp makes the file for its owner only
        os.replace(temp, target)
    finally:
        Path(temp).unlink(missing_ok=True)
    return target


# --------------------------------------------------------------------------- the check of a report


def _incomplete(reason: str) -> dict[str, Any]:
    return {"status": "incomplete", "reason": reason}


def check(pcb_path: str | Path, output_dir: str | Path) -> dict[str, Any]:
    """Whether the report in ``output_dir`` is for this board file and these order files: ``matches``, ``does_not_match``
    with each file by name, or ``incomplete``. Writes nothing."""
    pcb, out = Path(pcb_path), Path(output_dir)
    try:
        found = _FINGERPRINT.findall((out / NAME).read_text(encoding="utf-8"))
        if len(found) != 1:
            return _incomplete(f"{NAME} holds no single list of fingerprints: it is not a report this tool can check")
        data = json.loads(found[0])
        board = data["board"]
        recorded = [(str(board["name"]), pcb, board["sha256"])]
        for row in data["files"]:
            name = str(row["name"])
            if Path(name).is_absolute() or ".." in Path(name).parts:
                return _incomplete(f"{NAME} names a file outside the output folder")
            recorded.append((name, out / name, row["sha256"]))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return _incomplete(f"no readable report {NAME} in the output folder ({type(exc).__name__})")
    rows = []
    for name, path, wanted in recorded:
        if path is pcb and pcb.name != name:
            rows.append({"file": name, "result": "does not match", "why": f"the report is for another board than {pcb.name}"})
            continue
        if not wanted:
            rows.append({"file": name, "result": "does not match", "why": "the report holds no fingerprint for it"})
        elif not path.is_file():
            rows.append({"file": name, "result": "does not match", "why": "the file is missing"})
        elif _hash_or_none(path) != wanted:
            rows.append({"file": name, "result": "does not match", "why": "the file is not the one of the report"})
        else:
            rows.append({"file": name, "result": "matches"})
    covered = {path.resolve() for _, path, _ in recorded}
    for path in _order_files(out):
        if path.resolve() not in covered:
            rows.append({"file": path.relative_to(out).as_posix(), "result": "does not match",
                         "why": "the report does not cover this file"})
    if len(recorded) == 1:
        rows.append({"file": NAME, "result": "does not match", "why": "the report covers no order file"})
    status = "matches" if all(r["result"] == "matches" for r in rows) else "does_not_match"
    return {"status": status, "files": rows,
            "note": "matches says only that these are the files the report was written for, not that the board is good."}
