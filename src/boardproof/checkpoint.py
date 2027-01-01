"""The checkpoint mechanism, once (build ticket 22; docs/ARCHITECTURE.md decisions 4 and 12).

Propose writes nothing and returns a ``revision_token``; confirm applies exactly that proposal
onto a NEW revision beside the source, verified before it is moved into place. This module holds
what the checkpointed pairs (``input_prep``, ``schematic_import``, ``board_rules``,
``board_outline``, ``silk_minimums``) used to copy among themselves:

- **the revision token** (``Pending.issue``, ``token_project_hash``): ``<composite>-<id>``, the
  project's composite hash (``gate_state``'s gate-field hashing: the board plus every schematic,
  rules, project, library and lib-table file in its directory tree) and a per-proposal id, so
  two proposals on an unchanged project never collide. Every token, this one and those of the
  pairs with a store of their own (``register_token``), ends in ``-c<code fingerprint>``. A confirm
  does not compare the token's hash, the project rename apart; the drift guard (build ticket 40) can read it there.
- **what is drift** (issue 895): a confirm refuses when the hash without ``.kicad_prl`` (KiCad's
  view settings of one user, which no verdict reads) or a file of ``extra_files`` differs from the
  proposal's. A pair whose write depends on that file (``Pending(view_file=...)``: the project
  rename) refuses on a change of it too, and names it.
- **hashed before read** (``reads_before_issue``, ``mark_read``, issue 772): the hash a token of
  ``Pending`` carries is the one taken when the propose function was entered, before it read
  anything, so an edit made in between is drift at the confirm. One exception: when nothing but
  ``.kicad_prl`` differs at issue time (``kicad-cli`` writes it during the planning), the token
  takes the hash of that time, that file included. ``Pending.issue`` refuses without the record. A file of ``extra_files`` that the
  project hash does not cover needs its own digest from before it was read.
- **the pending state** (``Pending``): bounded (``MAX_ENTRIES``) and TTL-limited
  (``TTL_SECONDS``). A token is spent by ``spend`` after a success, or by ``claim`` when it finds
  drift; every other refusal keeps it.
- **why a proposal is gone** (``no_proposal_reason``, issue 723): proposals live in the memory of
  the process and are not stored: a stored record could be put back after its use, so single use
  would not hold. A confirm that finds none says what this process knows about the token and asks
  for a new proposal. The words change nothing about what is refused.
- **the default folder** (``default_output_dir``, issue 695): a proposal without ``output_dir``
  gets a folder name of its own.
- **the new revision** (``output_dir_problem``, ``copy_project``, ``build_revision``): the
  project is copied into a temporary sibling directory, the tool's write step changes the copy,
  its verify step reloads and compares, and only then is the directory moved into place with
  ``write_layer.commit_directory``. A failure leaves nothing behind.
- **what a revision changes** (``revision_problem``, issue 759): ``build_revision`` keeps, in this
  process, a record of each revision it moved into place; ``apply_revision`` replaces a board only
  on that proof, and the reply's ``apply_revision`` says so or says why not.
- **the self-check result** (``NotVerified``): a verify step that finds the reload is not the
  intended change raises it, and the tool returns ``ok: false`` with ``code: write_not_verified``
  and the mismatch list (expected, actual, file). The source is never touched either way.

The hashing deliberately builds a fresh ``GateState`` per call: its (path, size, mtime) cache
would let a same-size edit that restores the mtime pass, and a confirm copies the whole project
anyway, so reading it once more costs the same order.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import hashlib
import inspect
import itertools
import os
import re
import secrets
import shutil
import stat
import threading
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from boardproof import copy_measure, gate_state, kept_nets, kicad_cli, kicad_lock, write_layer

if not hasattr(gate_state.GateState, "_fingerprint"):  # the gate field's hashing is reused, not copied
    raise ImportError("checkpoint reuses boardproof.gate_state.GateState._fingerprint, which no longer exists")

TTL_SECONDS = 60 * 60
MAX_ENTRIES = 32
# Contract (issue 400): a tool returns this code only when nothing real changed: refused before the write, or
# every written file restored. gate_state does not count such a result as a mutation.
WRITE_NOT_VERIFIED = "write_not_verified"
NO_PROPOSAL = "no pending proposal for this revision_token"
PATH_MISMATCH = "pcb_path does not match the path this proposal was made for"
APPLY_REVISION_HINT = (
    "To make this revision the project's board instead of copying it by hand, call "
    "propose_apply_revision(pcb_path, revision_pcb_path) and confirm_apply_revision, before the project "
    "changes again and while this server process runs."
)
NO_RECORD = (
    "this server process holds no record that would let apply_revision take this revision: records are kept "
    "in memory only, so they are gone after a restart, and none is kept for a folder that no revision tool of "
    "this process built, for a pour step revision, or when a build could not be recorded (the reply of that "
    "build said why). Nothing is guessed from the files: keep working in that folder as its own project, or "
    "build a revision again from the project as it is now"
)
POUR_NOT_APPLICABLE = (
    "apply_revision does not take a pour step revision (no record of it is kept): keep working in the revision "
    "folder as the project"
)
BY_HAND = (
    "apply_revision replaces the board file only, so it cannot take this revision over: keep working in the "
    "revision folder as the project, or take the changed files over yourself with KiCad closed"
)
REBUILD = "Do not put it over the project: build the revision again from the project as it is now"
_TOKEN = re.compile(r"([0-9a-f]{64})-([0-9a-f]{16})-c[0-9a-f]{8}")
_TAG = re.compile(r"-c([0-9a-f]{8})\Z")
_MAX_LISTED = 20


class Refused(Exception):
    """No proposal can be made; the message is the reason."""


def code_fingerprint(root: Path | None = None) -> str:
    """8 hex digits over the names and contents of the package's source files (``root``: tests)."""
    root = Path(__file__).parent if root is None else Path(root)
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.py"), key=lambda p: p.relative_to(root).as_posix()):
        try:
            content = path.read_bytes()
        except OSError:  # an editor's lock link or a folder named *.py: no code Python can run
            continue
        digest.update(path.relative_to(root).as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(content).digest())
    return digest.hexdigest()[:8]


CODE = code_fingerprint()  # of the code this process started with

# token -> (pair, clock, expiry, ttl) for every token this process issued. Never evicted: only then
# is "never issued" true. An entry is small and there is one per proposal.
_ISSUED: dict[str, tuple[object, Callable[[], float], float, float]] = {}


def register_token(body: str, pair: object, clock: Callable[[], float], ttl: float) -> str:
    """The revision token of a new proposal of ``pair`` (any value that names its store): ``body``
    plus the code fingerprint. Call it before the proposal is stored, so that the remembered
    expiry is never later than the store's."""
    token = f"{body}-c{CODE}"
    _ISSUED[token] = (pair, clock, clock() + ttl, ttl)
    return token


def no_proposal_reason(token: str, pair: object) -> str:
    """Why the store of ``pair`` holds no proposal for ``token``, as far as this process knows."""
    issued = _ISSUED.get(token)
    if issued is None:
        tag = _TAG.search(token or "")
        if tag and tag.group(1) != CODE:
            cause = (
                f"it names other boardproof code ({tag.group(1)}) than this server process runs ({CODE}): "
                "a server of another version made the proposal, or the token was altered"
            )
        else:
            cause = (
                "this server process never issued it (the server may have restarted since the propose, "
                "or this is not the token the propose returned)"
            )
    else:
        issued_by, clock, expiry, ttl = issued
        if issued_by != pair:
            cause = "this server process issued it for another propose/confirm pair"
        elif clock() >= expiry:
            cause = (  # not "expired" alone: it may have ended before its age did
                f"this server process issued it and it is older than the {ttl / 60:g} minutes a proposal is kept: "
                "it expired, or was applied or closed before that"
            )
        else:
            cause = (
                "this server process issued it and no longer holds the proposal (applied, closed by a confirm, expired, "
                "pushed out by newer proposals, discarded, or in use by a confirm that is still running)"
            )
    return f"{NO_PROPOSAL}: {cause}. Propose again."


def _norm(path: str | Path) -> str:
    """Comparable spelling of a path: absolute, resolved, case-normalised on Windows."""
    return os.path.normcase(str(Path(path).resolve()))


def _digest(path: Path) -> str | None:
    return gate_state._hash_file(path)


def composite_hash(pcb_path: str | Path) -> tuple[str | None, str | None]:
    """``(hash, note)``: the project's composite hash as the gate field computes it, or ``None``
    and the reason when the project cannot be fingerprinted (missing board, unreadable input,
    over the size or file-count cap)."""
    fingerprint = gate_state.GateState()._fingerprint(Path(pcb_path), {})
    return fingerprint.project_sha, fingerprint.note


def _design_hash(pcb_path: str | Path) -> str | None:
    """``composite_hash`` without ``.kicad_prl`` (KiCad's view settings of one user), for
    ``Pending.issue`` and ``run_pre_order_check``: whether anything else changed meanwhile."""
    path = Path(pcb_path)
    scan = gate_state._scan(path.parent)
    scan.inputs = [entry for entry in scan.inputs if not entry[0].lower().endswith(".kicad_prl")]
    return gate_state.GateState()._fingerprint(path, {path.parent: scan}).project_sha


BINDING_SENTENCE = (
    "Refused, nothing written, when the board or another project file changed since the propose read it "
    "(.kicad_prl apart; proposal_stale: propose again), and for a board that is a symbolic link (linked_board)."
)


def _design_files(pcb_path: str | Path) -> tuple[dict[str, str] | None, str | None]:
    """``({name: sha256}, None)`` of the board and of every other project file the composite hash
    covers, ``.kicad_prl`` apart; ``(None, why)`` when the project cannot be hashed whole."""
    path = Path(pcb_path)
    scan = gate_state._scan(path.parent)
    if scan.error is not None:
        return None, scan.error
    found: dict[str, str] = {}
    for name, full in [(path.name, path), *((relative, full) for relative, full, _ in scan.inputs)]:
        if name.lower().endswith(".kicad_prl"):
            continue
        digest = _digest(full)
        if digest is None:
            return None, f"{name} cannot be read"
        found[name] = digest
    return found, None


def bind_project(pcb_path: str | Path) -> tuple[dict[str, str], dict | None]:
    """For a propose of a pair with a store of its own (issue 776), BEFORE it reads anything:
    ``(state, None)``, the state to keep with the proposal for ``binding_refusal``, or
    ``({}, refusal)`` for a board that is a symbolic link or a project that cannot be hashed."""
    if os.path.islink(pcb_path):
        return {}, _linked(pcb_path)
    state, why = _design_files(pcb_path)
    if state is None:
        return {}, {"status": "error", "ok": False, "code": "project_unhashable",
                    "reason": f"no proposal: the project of {pcb_path} cannot be hashed, so a later change would go unseen: "
                              f"{why}; nothing was written"}
    return state, None


def binding_refusal(pcb_path: str | Path, state: dict[str, str]) -> dict | None:
    """Why the confirm of a proposal bound to ``state`` (``bind_project``) must write nothing, or None:
    the board is a symbolic link now (a replace would turn the link into a file), or the project is not
    what the propose read, ``.kicad_prl`` apart (a project that cannot be hashed now included). The
    reason names each file that changed, is new or is gone."""
    if os.path.islink(pcb_path):
        return _linked(pcb_path)
    now, why = _design_files(pcb_path)
    if now == state:
        return None
    if now is None:
        changed, what = [], f"the project cannot be hashed now ({why})"
    else:
        changed = sorted(name for name in state.keys() | now.keys() if state.get(name) != now.get(name))
        listed = [f"{name} ({'new' if name not in state else 'gone' if name not in now else 'changed'})"
                  for name in changed[:_MAX_LISTED]]
        more = f" and {len(changed) - _MAX_LISTED} more" if len(changed) > _MAX_LISTED else ""
        what = f"changed since the proposal: {', '.join(listed)}{more}"
    return {"status": "error", "ok": False, "code": "proposal_stale", "changed_files": changed[:_MAX_LISTED],
            "reason": f"{what}; nothing was written. Propose again."}


def _linked(path: str | Path) -> dict:
    refused = write_layer.LinkedFileError(path)
    return {"status": "error", "ok": False, "code": refused.code, "reason": str(refused)}


# token -> the hash without the view settings, from before the propose read anything. Never evicted, as ``_ISSUED``.
_DESIGN_OF: dict[str, str] = {}


def token_design_hash(token: str) -> str | None:
    """``_design_hash`` of the project when the proposal of ``token`` was entered, or ``None`` for a
    token that no ``Pending`` of this process issued."""
    return _DESIGN_OF.get(token)


def token_project_hash(token: str) -> str | None:
    """The composite project hash a revision token carries, or ``None`` for a malformed token."""
    match = _TOKEN.fullmatch(token or "")
    return match.group(1) if match else None


@dataclass
class _Reads:
    """What one proposal hashed before reading: the first record of each path stands."""

    # path -> (hash, hash without the view settings, note)
    projects: dict[str, tuple[str | None, str | None, str | None]] = field(default_factory=dict)
    files: dict[str, str | None] = field(default_factory=dict)
    # path of a project -> digest of each of its files (``_design_files``), for a drift reason that names them
    states: dict[str, dict[str, str] | None] = field(default_factory=dict)

    def file(self, path: str | Path) -> None:
        key = _norm(path)
        if key not in self.files:
            self.files[key] = _digest(Path(path))


_READS: contextvars.ContextVar[_Reads | None] = contextvars.ContextVar("reads", default=None)


@contextlib.contextmanager
def reading() -> Iterator[None]:
    """The scope of one proposal. Inside an outer scope that one is kept (its records are older)."""
    if _READS.get() is not None:
        yield
        return
    reads = _Reads()
    scope = _READS.set(reads)
    recorder = write_layer.READ_RECORDER.set(reads.file)
    try:
        yield
    finally:
        write_layer.READ_RECORDER.reset(recorder)
        _READS.reset(scope)


def mark_file(path: str | Path) -> None:
    """Call BEFORE a file that a proposal depends on is read (or handed to a subprocess): record the
    digest that its ``extra_files`` entry is bound to. Outside a proposal it does nothing."""
    if (reads := _READS.get()) is not None:
        reads.file(path)


def mark_read(path: str | Path) -> None:
    """Call BEFORE ``path`` is read: record the hash of the project ``path`` belongs to (what
    ``Pending.issue`` for this path binds its token to), and the digests of the file, of the board of
    its name and of the project files beside it (for ``extra_files``). Outside a proposal it does
    nothing."""
    reads = _READS.get()
    if reads is None:
        return
    key = _norm(path)
    if key not in reads.projects:
        full, note = composite_hash(path)
        reads.projects[key] = (full, _design_hash(path), note)
        reads.states[key] = _design_files(path)[0]
    for file in (Path(path), Path(path).with_suffix(".kicad_pcb"), *Path(path).parent.glob("*.kicad_pro")):
        reads.file(file)


def mark_tree(folder: str | Path) -> None:
    """``mark_read`` for a proposal that depends on any file under ``folder`` and learns which only
    by reading: each project file gets its project hash and every file its digest. A folder with no
    project file is left alone (no plan comes of it), as is anything that is no regular file."""
    reads = _READS.get()
    if reads is None or not any(Path(folder).glob("*.kicad_pro")):
        return
    for current, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.endswith("-backups")]
        for name in files:
            path = Path(current) / name
            if not path.is_file():  # opening a pipe would wait for its writer
                continue
            (mark_read if name.endswith(".kicad_pro") else reads.file)(path)


def reads_before_issue(propose: Callable[..., Any]) -> Callable[..., Any]:
    """For every propose function of a ``Pending`` pair: its first argument, the path of the
    project, is refused if it is a symbolic link (issue 811: nobody confirms what cannot be
    written) and else hashed before the function reads anything. A token for another path (a root sheet
    found by reading) needs its own ``mark_read`` before that project is read."""
    signature = inspect.signature(propose)
    first = next(iter(signature.parameters))

    @functools.wraps(propose)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with reading():
            path = signature.bind_partial(*args, **kwargs).arguments.get(first)
            if isinstance(path, (str, Path)) and os.path.islink(path):
                return {**_linked(path), "revision_token": None}
            if isinstance(path, (str, Path)) and os.path.isfile(path):
                mark_read(path)
            return propose(*args, **kwargs)

    wrapper.reads_before_issue = True  # type: ignore[attr-defined]
    return wrapper


@dataclass
class _Entry:
    src: str
    project_hash: str
    design_hash: str | None  # None proves nothing: the claim takes it for drift
    extra: dict[str, str | None]
    payload: Any
    expiry: float = field(default=0.0)
    state: dict[str, str] | None = None


def _extra_digests(reads: _Reads, pcb_path: str | Path, extra_files: Iterable[str | Path]) -> dict[str, str | None]:
    """The digest of each extra file from before it was read. One without such a record passes only
    when the project hash covers it, so that a change of it since then is drift by that hash."""
    extra: dict[str, str | None] = {}
    covered: set[str] | None = None
    for path in extra_files:
        key = _norm(path)
        if key in reads.files:
            extra[key] = reads.files[key]
            continue
        if covered is None:
            covered = {_norm(full) for _, full, _ in gate_state._scan(Path(pcb_path).parent).inputs}
        if key not in covered:
            raise Refused(f"no proposal: {path} was not hashed before it was read")
        extra[key] = _digest(Path(path))
    return extra


def _naming(reason: str, before: dict[str, str] | None, pcb_path: str | Path, extra_changed: list[str]) -> str:
    """``reason`` for a drift: one that speaks of the board, when the board itself is unchanged, names the changed files
    (issue 901). "the board changed since" is then false and gives way to them; any other reason keeps its words."""
    if not reason.startswith("the board") or before is None:
        return reason
    now, why = _design_files(pcb_path)
    if now is None:
        return f"{reason} (the project cannot be hashed now: {why})"
    path = Path(pcb_path)
    changed = {name for name in {*before, *now} if before.get(name) != now.get(name)}
    inside = {_norm(path.parent / name): name for name in {*before, *now}}
    changed |= {inside.get(extra, extra) for extra in extra_changed}
    if not changed or {path.name, path.with_suffix(".kicad_pcb").name} & changed:
        return reason
    names = ", ".join(sorted(changed))
    if reason.startswith("the board changed since"):
        return names + reason.removeprefix("the board")
    return f"{reason} (changed: {names}; the board itself is unchanged)"


class Pending:
    """Bounded, TTL-limited proposals of one checkpointed pair.

    ``clock`` is read on every call, so a module can pass ``lambda: _clock()`` and tests can
    replace the module's ``_clock``. ``view_file``: what the pair's write does with ``.kicad_prl``,
    for a pair that depends on it; else the file is no drift."""

    def __init__(self, clock: Callable[[], float], ttl: float = TTL_SECONDS, max_entries: int = MAX_ENTRIES,
                 *, view_file: str | None = None) -> None:
        self.view_file = view_file
        self._clock = clock
        self._ttl = ttl
        self._max = max_entries
        self._entries: dict[str, _Entry] = {}

    def _evict(self) -> None:
        now = self._clock()
        for token in [t for t, e in self._entries.items() if e.expiry <= now]:
            del self._entries[token]
        overflow = len(self._entries) - self._max
        if overflow > 0:
            for token, _ in sorted(self._entries.items(), key=lambda kv: kv[1].expiry)[:overflow]:
                del self._entries[token]

    def issue(self, pcb_path: str | Path, payload: Any, *, extra_files: Iterable[str | Path] = ()) -> str:
        """Record a proposal for ``pcb_path`` and return its token. ``extra_files`` are files the
        proposal depends on that may lie outside the board's directory tree (each hashed on its
        own, a missing one as absent). Raises ``Refused`` when the project cannot be hashed, or
        was not hashed before it was read (``reads_before_issue``, ``mark_read``)."""
        reads = _READS.get()
        if reads is None or _norm(pcb_path) not in reads.projects:
            raise Refused(f"no proposal without a project hash taken before {pcb_path} was read")
        project_hash, design_hash, note = reads.projects[_norm(pcb_path)]
        if project_hash is None:
            raise Refused(f"no proposal without a project hash: {note}")
        # kicad-cli writes .kicad_prl while a proposal is planned. With no other change since the start,
        # the token takes the hash of now, that file included, so that it stays the gate field's hash.
        now = composite_hash(pcb_path)[0]  # before the next line: an edit between the two is drift
        if now is not None and design_hash is not None and _design_hash(pcb_path) == design_hash:
            project_hash = now
        extra = _extra_digests(reads, pcb_path, extra_files)
        self._evict()
        if isinstance(payload, dict) and "out_dir" in payload:
            _note_named(payload["out_dir"])
        token = register_token(f"{project_hash}-{secrets.token_hex(8)}", self, self._clock, self._ttl)
        if design_hash is not None:
            _DESIGN_OF[token] = design_hash
        self._entries[token] = _Entry(_norm(pcb_path), project_hash, design_hash, extra, payload, self._clock() + self._ttl,
                                     reads.states.get(_norm(pcb_path)))
        return token

    def claim(self, token: str, pcb_path: str | Path, *, drift_reason: str) -> tuple[Any, dict | None]:
        """``(payload, None)`` when ``token`` is pending for ``pcb_path`` and nothing the proposal
        hashed has changed; otherwise ``(None, refusal)``. A token with no pending proposal is
        refused with ``no_proposal_reason``; a different path keeps the token; drift spends the token and
        is refused with ``drift_reason``, or with the reason that names ``.kicad_prl`` when that file
        alone changed and the pair depends on it. A successful claim does not spend the token."""
        self._evict()
        entry = self._entries.get(token)
        if entry is None:
            return None, {"status": "error", "reason": no_proposal_reason(token, self)}
        if _norm(pcb_path) != entry.src:
            return None, {"status": "error", "reason": PATH_MISMATCH}
        changed = [p for p, d in entry.extra.items() if _digest(Path(p)) != d]
        reason, design = None, _design_hash(pcb_path)
        if design is None or design != entry.design_hash or any(not p.lower().endswith(".kicad_prl") for p in changed):
            reason = _naming(drift_reason, entry.state, pcb_path, changed)
        elif self.view_file and (changed or composite_hash(pcb_path)[0] != entry.project_hash):
            reason = f"drift_detected: KiCad's view file (.kicad_prl) changed since the proposal, and {self.view_file}; propose again"
        if reason:
            del self._entries[token]
            return None, {"status": "error", "reason": reason}
        return entry.payload, None

    def spend(self, token: str) -> None:
        """The proposal was applied: its token is used up."""
        self._entries.pop(token, None)


# --- the new revision ---------------------------------------------------------------------------

KEPT_NOTE = "no revision was left behind and the revision_token is still valid"
_SKIP_DIRS = {".git", "__pycache__", ".venv", "node_modules"}


class Failed(Exception):
    """A write or verify step refuses by name: ``status`` and ``reason`` plus extra result fields
    (an ``extra["note"]`` replaces the default note)."""

    def __init__(self, status: str, reason: str, **extra: Any) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.extra = extra


class NotVerified(Exception):
    """The reloaded revision is not the intended change (the self-check fired). ``mismatches``
    are ``mismatch(...)`` entries; ``extra`` are further result fields."""

    def __init__(self, reason: str, mismatches: Iterable[dict] = (), **extra: Any) -> None:
        super().__init__(reason)
        self.reason = reason
        self.mismatches = list(mismatches)
        self.extra = extra


def mismatch(file: str, item: str, expected: Any, actual: Any) -> dict:
    """One self-check finding: where (``file``, ``item``), what was intended and what reloaded."""
    return {"file": file, "item": item, "expected": expected, "actual": actual}


def reload_mismatches(file: str, differences: dict) -> list[dict]:
    """``_self_check.reload_differences`` as mismatch entries: each node missing after the reload,
    then each node present that was not intended (tolerated differences are not mismatches)."""
    return [mismatch(file, label, "present after reload", "missing") for label in differences["missing"]] + [
        mismatch(file, label, "absent", "present but not intended") for label in differences["unexpected"]
    ]


# The default folders already named to a proposal of this process. Propose writes nothing, so the
# disk alone cannot tell two pending proposals apart. Never freed: a number is not used twice.
_NAMED: set[str] = set()
# (project folder, numbered default given out) -> the plain default name, for ``copy_project``
_PLAIN: dict[tuple[str, str], str] = {}
_NAMED_LOCK = threading.Lock()
_MAX_COPY_BYTES = 512 * 1024 * 1024  # for a copy whose caller names no limit


def _is_free(folder: Path) -> bool:
    """Nothing is there, or an empty real folder (a link could lead anywhere: not free)."""
    if not os.path.lexists(folder):
        return True
    try:
        return folder.is_dir() and not folder.is_symlink() and not any(folder.iterdir())
    except OSError:
        return False


def default_output_dir(src_pcb: str | Path, suffix: str) -> Path:
    """The folder of a proposal made without ``output_dir``, one rule for every tool: the sibling
    ``<project><suffix>`` of the project folder, or else the first of ``<project><suffix>_2``,
    ``_3``, ... that is free on disk and was not held by an earlier proposal of this process.
    Nothing is created. A folder the caller names does not come here."""
    source = Path(src_pcb).resolve().parent
    base = f"{source.name}{suffix}"
    with _NAMED_LOCK:
        for number in itertools.count(1):
            folder = source.parent / (base if number == 1 else f"{base}_{number}")
            if _is_free(folder) and _norm(folder) not in _NAMED:
                _NAMED.add(_norm(folder))
                if number > 1:
                    _PLAIN[_norm(source), folder.name] = base
                return folder


def _note_named(folder: str | Path) -> None:
    """A proposal holds ``folder``, however it was named: no later default takes it."""
    with _NAMED_LOCK:
        _NAMED.add(_norm(folder))


def output_dir_problem(src: Path, out_dir: Path, *, what: str) -> str | None:
    """Why ``out_dir`` cannot take the new revision of the board ``src``, or ``None``: it must
    be neither the project directory nor inside it, and if it exists it must be an empty
    directory. ``what`` names the result in the first reason (``"the import"``)."""
    source = Path(src).resolve().parent
    target = Path(out_dir).resolve()
    if target == source:
        return f"output_dir is the original project directory: {what} must be a new revision"
    if target.is_relative_to(source):
        return f"output_dir {out_dir} is inside the source project tree: the source must gain nothing"
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        return f"output_dir {out_dir} exists and is not empty"
    return None


# --- what a revision changes (issue 759) --------------------------------------------------------

_DESIGN_SUFFIXES = (".kicad_pcb", ".kicad_sch", ".kicad_pro", ".kicad_dru", ".kicad_sym", ".kicad_mod")
_DESIGN_NAMES = ("fp-lib-table", "sym-lib-table")


@dataclass(frozen=True)
class _Record:
    """One revision ``build_revision`` moved into place: the board it was built from, the hash of
    that project at that moment (without ``.kicad_prl``), the revision's files with their hashes, and the files
    besides the board that differ from the copy of the source."""

    source: str
    board: str
    design_hash: str
    files: dict[str, str | None]
    also_changes: tuple[str, ...]


# out_dir -> record, in this process only (like the proposals: a stored record could be forged or go stale)
_RECORDS: dict[str, _Record] = {}
# (the temporary folder of the running build, the hashes of the fresh copy in it)
_COPY_SINK: contextvars.ContextVar[tuple[str, dict] | None] = contextvars.ContextVar("copy_sink", default=None)


def forget_revision(out_dir: str | Path) -> None:
    """Drop the record of a revision that was built only to be thrown away."""
    _RECORDS.pop(_norm(out_dir), None)


def _tree_hashes(root: Path) -> dict[str, str | None]:
    """``{relative path: sha256}`` of the files under ``root``, without what ``copy_project`` never
    copies (VCS and cache folders, ``*-backups``, lock files) and without ``.kicad_prl`` (KiCad's view
    settings of one user). A link is recorded by its target; an unreadable file as ``None``."""

    def _fail(exc: OSError) -> None:
        raise exc

    found: dict[str, str | None] = {}
    for folder, dirs, files in os.walk(root, onerror=_fail):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.endswith("-backups")]
        for name in (*files, *(d for d in dirs if os.path.islink(os.path.join(folder, d)))):
            if kicad_lock.is_lock_name(name) or name.endswith(".kicad_prl"):
                continue
            path = Path(folder) / name
            found[path.relative_to(root).as_posix()] = f"link:{os.readlink(path)}" if path.is_symlink() else _digest(path)
    return found


def _record_revision(out_dir: Path, source_pcb: Path, design_hash: str | None, copied: dict) -> str | None:
    """Record the revision just moved into ``out_dir``. ``None``: ``apply_revision`` can take it over;
    else why not. It never raises: the revision is already in place."""
    try:
        board = Path(source_pcb).name
        files = _tree_hashes(out_dir)
        if design_hash is None or _design_hash(source_pcb) != design_hash:
            return "the project changed while the revision was built, or could not be hashed. " + REBUILD
        if not copied or files.get(board) is None:
            return "what this revision changes could not be told. " + REBUILD
        also = tuple(sorted(n for n in copied.keys() | files.keys() if n != board and (copied.get(n) is None or copied.get(n) != files.get(n))))
        _RECORDS[_norm(out_dir)] = _Record(_norm(source_pcb), board, design_hash, files, also)
    except OSError as exc:
        return f"the revision could not be recorded: {exc}. " + REBUILD
    return _also_reason(also) if also else None


def _also_reason(also: tuple[str, ...]) -> str:
    more = f" and {len(also) - _MAX_LISTED} more" if len(also) > _MAX_LISTED else ""
    return f"the revision also changes {', '.join(also[:_MAX_LISTED])}{more}. {BY_HAND}"


def revision_problem(revision_pcb: str | Path, pcb_path: str | Path) -> str | None:
    """Why ``revision_pcb`` may not replace the board ``pcb_path``, or ``None``. Allowed is only a
    revision this process built from that board, when the project still is what it was then, the
    revision still is what was built, and nothing but the board differs."""
    revision = Path(revision_pcb).resolve()
    record = _RECORDS.get(_norm(revision.parent))
    if record is None or record.board != revision.name:
        return NO_RECORD
    if record.source != _norm(pcb_path):
        return f"this revision was built from another board ({record.source}), not from pcb_path"
    if _design_hash(pcb_path) != record.design_hash:
        return (
            "the project changed since the revision was built (or cannot be hashed now): applying it could undo "
            "that change. Build the revision again from the project as it is"
        )
    if record.also_changes:  # after the project check: BY_HAND is advice only for an unchanged project
        return _also_reason(record.also_changes)
    try:
        now = _tree_hashes(revision.parent)
    except OSError as exc:
        return f"the revision folder cannot be read: {exc}"
    changed = [n for n, digest in record.files.items() if now.get(n) != digest]
    changed += [n for n in now.keys() - record.files.keys() if n.endswith(_DESIGN_SUFFIXES) or Path(n).name in _DESIGN_NAMES]
    if changed:
        return f"the revision folder changed since it was built ({', '.join(sorted(changed)[:_MAX_LISTED])}); build the revision again"
    return None


def copy_project(
    src_pcb: Path,
    dest: Path,
    *,
    outputs: Iterable[str] = (),
    skip_suffixes: Iterable[str] = (),
    max_bytes: int | None = None,
    leave_outside_folders: bool = False,
) -> Path:
    """Copy the board's project directory to ``dest`` (which must not exist) and return the
    copied board. Left out: VCS, cache and virtualenv directories, ``*-backups``, the other
    boards in the project directory, the top-level ``outputs`` (earlier tool revisions kept
    inside the project) and any file ending in one of ``skip_suffixes``. A copy that would read more than
    ``max_bytes`` (else ``_MAX_COPY_BYTES``), or that meets a link out of the project or a special file, is refused
    with ``ValueError`` before anything is copied (``copy_measure``). With ``leave_outside_folders`` a folder link out
    of the project is left out instead, for a tool that names the linked folders it does not look into."""
    from boardproof import verify_board

    src_pcb = Path(src_pcb)
    source = src_pcb.parent
    outputs = set(outputs)
    # a numbered default this process gave out also leaves out the plain ``<project>_<tag>``
    outputs |= {_PLAIN[key] for name in outputs if (key := (_norm(source), name)) in _PLAIN}
    suffixes = tuple(skip_suffixes)

    def _ignore(directory: str, names: list[str]) -> list[str]:
        skipped = [
            n
            for n in names
            if n in _SKIP_DIRS or n.endswith("-backups") or kicad_lock.is_lock_name(n) or (suffixes and n.endswith(suffixes))
        ]
        if Path(directory) == source:
            skipped += [n for n in names if n in outputs]
            skipped += [n for n in names if n.endswith(".kicad_pcb") and n != src_pcb.name]
        return skipped

    ignore = copy_measure.without_outside_folders(source, _ignore) if leave_outside_folders else _ignore
    verify_board._directory_size(source, ignore, _MAX_COPY_BYTES if max_bytes is None else max_bytes, named=src_pcb.name)
    shutil.copytree(source, dest, ignore=ignore)
    make_tree_writable(dest)
    sink = _COPY_SINK.get()
    if sink is not None and sink[0] == _norm(dest):
        sink[1].update(_tree_hashes(Path(dest)))
    return Path(dest) / src_pcb.name


def make_tree_writable(root: Path) -> None:
    """Add the owner-write bit to every file and folder under ``root`` and to ``root``: a copy this
    tool owns must take its own writes although the user's source was read-only (a read-only
    checkout, an extracted archive); ``copytree`` keeps the modes. Only for a COPY, never the
    user's own tree (issue 530; ``write_layer.save_bytes`` refuses a read-only target)."""
    for dirpath, dirs, files in os.walk(root):
        for name in (dirpath, *(os.path.join(dirpath, n) for n in (*dirs, *files))):
            if not os.path.islink(name):
                os.chmod(name, os.stat(name).st_mode | stat.S_IWUSR)


def _check_kept_nets(source_pcb: Path, source_bytes: bytes, tmp: Path, saves: list[Path]) -> None:
    """Refuse a revision in which KiCad saved a board and a net of the source's copper is not kept (``kept_nets``, issue 919)."""
    inside = _norm(tmp) + os.sep
    written = sorted({_norm(p) for p in saves if _norm(p).startswith(inside)})
    if not written:
        return
    try:
        if Path(source_pcb).read_bytes() != source_bytes:
            raise kept_nets.NotCompared("the source board changed while the revision was built")
        found = [change for path in written for change in kept_nets.between(Path(source_pcb), Path(path))]
    except kept_nets.Unreadable as exc:  # the self-check's refusal: the same one every tool gives for an unreadable revision
        item = mismatch(Path(source_pcb).name, "the reload", "a result", str(exc))
        raise Failed("error", f"the reload could not run on the written copy: {exc}", ok=False, code=WRITE_NOT_VERIFIED,
                     mismatches={"count": 1, "items": [item]}) from exc
    except Exception as exc:  # noqa: BLE001 - what cannot be compared is not kept
        raise Failed("incomplete", f"KiCad saved the board, and whether it kept every net could not be compared ({exc}): "
                                   "nothing was written", ok=False, code="nets_not_compared") from exc
    if found:
        raise Failed("error", f"KiCad changes the net of {len(found)} existing copper item(s) when it saves this board, so nothing was "
                              f"written: {kept_nets.said(found)}. KiCad gives copper the net of the copper and pads it touches. Move the "
                              "pad or the copper apart, give the copper that net yourself, or leave out the new copper that touches it, then propose again",
                     ok=False, code="net_changed_by_save", net_changes={"count": len(found), "items": found[:_MAX_LISTED]})


def build_revision(
    out_dir: Path,
    *,
    source_pcb: Path,
    write: Callable[[Path], Any],
    verify: Callable[[Path, Any], dict],
    success: str,
    before_verified: str,
    note: str = KEPT_NOTE,
) -> dict:
    """Build a new revision in a temporary sibling of ``out_dir``, verify it, then move it into
    place; the source project is only ever read.

    ``source_pcb`` is the board whose project directory ``write`` copies. While KiCad holds the lock
    file of THIS project's board or project file (exact names, ``write_layer.check_project_writable``,
    GitHub issue 68) nothing is built: the result is ``ok: false`` with ``code: file_open_in_kicad``
    naming the lock file, and no directory is made. Another project's lock, a root-schematic lock or
    a lock inside a backup folder does not refuse. The copy leaves every lock file out.

    ``write(tmp)`` copies the project into ``tmp`` (``copy_project``), changes the copy and saves
    it through the write layer; it returns whatever ``verify`` needs. ``verify(tmp, state)``
    reloads the saved files and compares them with the intended change; it returns the result
    fields of a success, or raises ``NotVerified`` (the result is ``ok: false``, ``code:
    write_not_verified`` with the mismatches) or ``Failed``. Only after it returns is the
    directory moved onto ``out_dir`` (an empty ``out_dir`` the caller made is replaced).

    Returns ``{"status": success, **fields}``, or a failure carrying ``note``: an exception in
    ``write`` is ``incomplete`` with ``before_verified: <error>``; a failed move is
    ``incomplete``. Every failure, a ``BaseException`` included, removes the temporary
    directory and the parent directories this call created."""
    out_dir = Path(out_dir)
    try:
        write_layer.check_project_writable(source_pcb)
    except write_layer.WriteLayerError as exc:
        return {**write_layer.lock_refusal_result(exc), "note": note}
    missing: list[Path] = []
    probe = out_dir.parent
    while not probe.exists():
        missing.append(probe)
        probe = probe.parent
    tmp = out_dir.parent / f".{out_dir.name}.tmp-{secrets.token_hex(4)}"

    def fail(status: str, reason: str, **extra: Any) -> dict:
        shutil.rmtree(tmp, ignore_errors=True)
        return {"status": status, "reason": reason, "note": note, **extra}

    committed = False
    design_hash = _design_hash(source_pcb)  # before the copy: a change during the build is seen
    copied: dict[str, str | None] = {}
    try:
        try:
            out_dir.parent.mkdir(parents=True, exist_ok=True)
            source_bytes = Path(source_pcb).read_bytes()
            sink = _COPY_SINK.set((_norm(tmp), copied))
            try:
                with kicad_cli.recording_saves() as saves:
                    state = write(tmp)
            finally:
                _COPY_SINK.reset(sink)
            _check_kept_nets(source_pcb, source_bytes, tmp, saves)
        except Failed as exc:
            return fail(exc.status, exc.reason, **exc.extra)
        except Exception as exc:  # noqa: BLE001  (any write error: nothing may be left behind)
            return fail("incomplete", f"{before_verified}: {exc}")
        try:
            with kicad_cli.recording_saves() as saves:
                fields = verify(tmp, state)
            _check_kept_nets(source_pcb, source_bytes, tmp, saves)
        except NotVerified as exc:
            listed = {"count": len(exc.mismatches), "items": exc.mismatches[:_MAX_LISTED]}
            return {
                "status": "error",
                "ok": False,
                "code": WRITE_NOT_VERIFIED,
                **fail("error", exc.reason, mismatches=listed, **exc.extra),
            }
        except Failed as exc:
            return fail(exc.status, exc.reason, **exc.extra)
        try:
            if out_dir.exists():
                out_dir.rmdir()  # an empty directory the caller pre-created
            write_layer.commit_directory(tmp, out_dir)
        except OSError as exc:
            return fail("incomplete", f"could not move the verified revision into place: {exc}")
        committed = True
        why_not = _record_revision(out_dir, source_pcb, design_hash, copied)
        return {"status": success, "apply_revision": why_not or APPLY_REVISION_HINT, **fields}
    finally:
        if not committed:
            shutil.rmtree(tmp, ignore_errors=True)
            for directory in missing:  # deepest first
                try:
                    directory.rmdir()
                except OSError:
                    break
