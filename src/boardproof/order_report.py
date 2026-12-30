"""The report the owner opens beside the order files (issue 810).

One self-contained HTML page, ``NAME``, in the output folder: board and revision, time, the verdict of the main check, every
sentence of ``tell_the_owner`` as ``owner_report`` made it (no second list), what was not checked, a picture of each side and
the SHA-256 of the board file and of every order file. A report of an export without the checks says in its first line that
nothing was checked. ``check`` compares the fingerprints with the files on disk.

The page loads nothing: the style is inside, the pictures are data, and a content policy refuses the rest. Every text is
escaped, and folders of this machine are taken out of it.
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

from boardproof import kicad_cli, title_block, write_layer

NAME = "boardproof_report.html"
NOTE = ("This report is for the owner of the board, not for the assistant: tell them where it is and that they open it with "
        "a double click.")
NOTHING_CHECKED = ("Nothing was checked: these order files were written without any check of the board. Ask your assistant to "
                   "run the checks before an order and open the report that this run writes.")
SWITCHED_OFF = ("Nothing was checked: the checks were switched off for this export by the call that wrote the files. Ask your "
                "assistant to run the checks before an order and open the report that this run writes.")
NO_GO_AHEAD = "An empty or short list is no go-ahead for an order."
_FINGERPRINT = re.compile(r'<script type="application/json" id="boardproof-fingerprint">(.*?)</script>', re.DOTALL)
_SIDES = (("Top side", "F.Cu,F.SilkS,Edge.Cuts", False), ("Bottom side, seen from below", "B.Cu,B.SilkS,Edge.Cuts", True))


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def remove_older(output_dir: Path) -> str | None:
    """Remove the report of an earlier run before new order files are written. None, or why it could not be removed."""
    try:
        (output_dir / NAME).unlink(missing_ok=True)
    except OSError as exc:
        return (f"the older report {NAME} in the output folder could not be removed ({type(exc).__name__}), so no order "
                "file was written: it would stand beside files it does not describe")
    return None


# --------------------------------------------------------------------------- no folder of this machine


def _known(folders: Iterable[str | Path | None]) -> list[str]:
    found: set[str] = set()
    for folder in [*folders, tempfile.gettempdir(), Path.home(), Path.cwd()]:
        if folder is None or str(folder) == "":
            continue
        for form in (Path(folder), Path(folder).absolute(), Path(folder).resolve()):
            for text in (str(form), form.as_posix()):
                if len(text.strip("/\\.")) > 1:
                    found.add(text)
    return sorted(found, key=len, reverse=True)


# Any other absolute path under a root where files of a person lie. A KiCad net name starts with "/" too, so not every "/".
_ROOTS = re.compile(r"(?<![\w.-])(?:/(?:home|tmp|usr|var|root|Users|opt|mnt|media|private|srv|Volumes|etc|run)/(?:[^/\n'\":;,()]+/)*"
                    r"|[A-Za-z]:[\\/](?:[^\\/\n'\":;,()]+[\\/])*|\\\\[^\\\n]+\\(?:[^\\\n'\":;,()]+\\)*)")


def scrub(text: str, folders: list[str]) -> str:
    """``text`` without the folders of this machine: a file keeps its name."""
    for folder in folders:
        text = re.sub(re.escape(folder) + r"[\\/]", "", text)
        text = re.sub(re.escape(folder) + r"(?![\w.-])", "the folder", text)
    return _ROOTS.sub("", text)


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
            out.append((title, "data:image/svg+xml;base64," + base64.b64encode(target.read_bytes()).decode("ascii")))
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
    entries: list[str] | None = None
    full: list[str] = field(default_factory=list)  # the same sentences, nothing shortened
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


def _page(name: str, facts: dict[str, str] | None, when: str, content: Content, pictures: list[tuple[str, str | None]],
          files: list[dict[str, str]], board_sha: str | None, say: Any) -> str:
    def e(text: str) -> str:
        return html.escape(say(text), quote=True)

    checked = content.entries is not None
    out = ['<!DOCTYPE html>', '<html lang="en">', '<head>', '<meta charset="utf-8">',
           '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; img-src data:; style-src \'unsafe-inline\'">',
           '<meta name="viewport" content="width=device-width, initial-scale=1">',
           f'<title>Report for {e(name)}</title>',
           '<style>body{font-family:sans-serif;max-width:60em;margin:2em auto;padding:0 1em;line-height:1.45}'
           '.first{font-weight:bold;font-size:1.15em;border:2px solid #a00;padding:.8em}'
           'img{max-width:100%;height:auto;border:1px solid #999}td,th{text-align:left;padding:.2em .6em;vertical-align:top}'
           'code{word-break:break-all}.full{color:#444;font-size:.9em}</style>',
           '</head>', '<body>']
    first = content.first or (NOTHING_CHECKED if not checked else "Read every point below before you order this board.")
    out.append(f'<p class="first">{e(first)}</p>')
    out.append(f'<h1>{e(name)}</h1>')
    if facts is None:
        out.append('<p>Title and revision could not be read from the board.</p>')
    else:
        out.append(f'<p>Title: {e(facts["title"] or "(none stated)")}<br>Revision: {e(facts["rev"] or "(none stated)")}<br>'
                   f'Date on the board: {e(facts["date"] or "(none stated)")}</p>')
    out.append(f'<p>Report written: {e(when)}</p>')
    if not checked:
        said_result = "Not run."
    else:
        said_result = _VERDICTS.get(content.verdict or "", f"{content.verdict or 'Not run or failed'}. This is no pass.")
    out.append(f'<h2>Result of the main check</h2><p>{e(said_result)}</p>')
    for notice in content.notices:
        out.append(f'<p class="first">{e(notice)}</p>')
    if content.problems:
        out.append('<h2>Problems while the order files were made</h2><ul>')
        out += [f'<li>{e(p)}</li>' for p in content.problems]
        out.append('</ul>')
    if checked:
        out.append(f'<h2>What you have to be told ({len(content.entries or [])})</h2><p>{e(NO_GO_AHEAD)}</p><ol>')
        more = content.full if len(content.full) == len(content.entries or []) else []
        for number, entry in enumerate(content.entries or []):
            full = more[number] if more and more[number] != entry else None
            out.append(f'<li>{e(entry)}' + (f'<div class="full">In full: {e(full)}</div>' if full else "") + '</li>')
        out.append('</ol>')
        if content.full and not more:
            out.append('<h3>The same points in full</h3><ul>')
            out += [f'<li>{e(t)}</li>' for t in content.full]
            out.append('</ul>')
    out.append('<h2>What was not checked</h2><ul>')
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
    rows = []
    for path in sorted({Path(f) for f in files}):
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
    text = _page(pcb.name, facts, when, content, pictures, rows, board_sha, lambda t: scrub(t, known))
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
    from boardproof.pre_order_check import _ORDER_SUFFIX  # lazy: it imports this module

    covered = {path.resolve() for _, path, _ in recorded}
    for directory, _, names in os.walk(out):
        for name in sorted(names):
            path = Path(directory) / name
            if _ORDER_SUFFIX.search(name) and path.resolve() not in covered:
                rows.append({"file": path.relative_to(out).as_posix(), "result": "does not match",
                             "why": "the report does not cover this file"})
    if len(recorded) == 1:
        rows.append({"file": NAME, "result": "does not match", "why": "the report covers no order file"})
    status = "matches" if all(r["result"] == "matches" for r in rows) else "does_not_match"
    return {"status": status, "files": rows,
            "note": "matches says only that these are the files the report was written for, not that the board is good."}
