"""Explicit refresh of the local parts index (issue 200, decision ticket 53; reader: ``parts_index``).

The user asks for it, never automatic. It downloads the jlcparts cache (the community project
yaqwsx/jlcparts; the data is not shipped with Boardproof and no claim about its licence is made here) into a
local cache directory, assembles and extracts it, checks that the result opens read-only with the schema the
reader needs, and only then replaces the old index in one ``os.replace``. Any failure leaves the old index
exactly as it was and says so.

Where the files live (verified 2026-11-17 from the project's update workflow
``.github/workflows/update_components.yaml`` on its master branch, read through its raw file, not from a
download): the site is the project's GitHub Pages, ``https://yaqwsx.github.io/jlcparts/data/``; the workflow
creates the archive with ``zip -s 50m cache.zip cache.sqlite3`` and its own download step fetches
``cache.zip``, then ``cache.z01``, ``cache.z02`` ... until one is missing, and extracts with ``7z x``. So the
parts are ``cache.z01 .. cache.zNN`` followed by ``cache.zip``, the last segment (it holds the central
directory). Measured on the real file of 2026-12-22: nine parts of 52,428,800 bytes and a last segment of 23,566,975
(495,426,175 in all), one deflated member of 4,118,228,992 bytes whose local header offset counts the 4-byte split
marker, HEAD answered with Content-Length and no redirect, byte ranges answered with 206.

Before anything is downloaded, ``_preflight`` reads the archive's directory and the first pages of the database by
range requests, through the same functions the real run uses on the downloaded file, so a dry run finds what the
real run would refuse: a size, the number of segments, the zip format, the table layout, too little free disk. What
it cannot read is reported as not checked, never as fine.

Safety: https only, host allow-list ``ALLOWED_HOSTS`` re-checked on every redirect and on the final URL, no
credentials or port, the path must stay under ``/jlcparts/data/``; per-socket timeout and a deadline checked between reads of at most 64 KiB (not a hard total deadline: a server that drips bytes can stretch one read); a
cap on the total download (read as max+1) and on the extracted size; the archive is read by this module's own
reader of the split-zip layout (Python's ``zipfile`` cannot read a split archive): exactly one member named
``cache.sqlite3`` (any other name, a path, ``..`` or a backslash is refused, never extracted), stored or
deflate only, no encryption, 32-bit or zip64 sizes, taken from the central directory, compared with the local header
and enforced while inflating (a zip bomb stops at the declared size), CRC-32 checked. The target directory is never
inside a git repository or a KiCad project folder and never a network path. A ``source-db-v2`` file has no index but
its primary keys, so the refresh adds one search index to its own copy before that copy is checked and put in place.
"""

from __future__ import annotations

import http.client
import os
import shutil
import sqlite3
import struct
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from boardproof.sourcing import parts_index

BASE_URL = "https://yaqwsx.github.io/jlcparts/data/"
ALLOWED_HOSTS = frozenset({"yaqwsx.github.io"})
ALLOWED_PATH_PREFIX = "/jlcparts/data/"
ARCHIVE_NAME = "cache.zip"
MEMBER_NAME = "cache.sqlite3"
TARGET_NAME = parts_index.INDEX_NAME
TEMP_PREFIX = ".refresh-"
STALE_TEMP_SECONDS = 24 * 3600

MAX_SEGMENTS = 40  # 39 split parts of 50 MB plus the last segment
MAX_DOWNLOAD_BYTES = 1_500_000_000
# The real file unpacks to 4.12 GB (2026-12-22) and grows. At its ratio of 8.3 to 1 the download cap above corresponds to
# about 12 GB, so the two caps end together: three times today's size. The cap is there to stop a zip bomb.
MAX_MEMBER_BYTES = 12_000_000_000
MAX_ENTRIES = 16
MAX_CD_BYTES = 1 << 20  # one expected member: a few hundred bytes; 16 entries with long names stay far below this
MAX_LENGTH_DIGITS = 12  # a Content-Length of more digits is over 100 GB; refused before int() (which also caps at 4300)
READ_BLOCK = 64 * 1024  # the deadline is checked between reads of at most this size
TEMP_MARKER = ".boardproof-refresh-temp"
TIMEOUT_S = 60
DEADLINE_S = 7200
CHUNK = 1 << 20
PROBE_PACKED_BYTES = 1 << 20  # of the member, by range request: inflates to about 8 MB, the table definitions are in the first pages
PROBE_INFLATED_BYTES = 16 << 20
PROBE_TOTAL_BYTES = 4 << 20  # everything one preflight may read
SEARCH_INDEX = (
    "CREATE INDEX IF NOT EXISTS boardproof_parts_search ON jlc_components "
    "(category, subcategory, lcsc, stock, package, library_type, preferred, present, fetched_at)"
)

_LOCK = threading.Lock()
_clock = time.monotonic

_EOCD = struct.Struct("<4sHHHHIIH")
_CD = struct.Struct("<4s6H3I5H2I")
_LOCAL = struct.Struct("<4s5H3I2H")
_SPLIT_MARKER = b"PK\x07\x08"
_ZIP64_LOCATOR = struct.Struct("<4sIQI")
_ZIP64_EOCD = struct.Struct("<4sQ2H2I4Q")
_IN_ZIP64_32 = 0xFFFFFFFF  # a field of this value is recorded in the zip64 data instead
_IN_ZIP64_16 = 0xFFFF


class RefreshRefusal(Exception):
    """A refusal or failure with a stable code; becomes ``{"ok": False, ...}`` naming the kept old index."""

    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra


class _NotFound(Exception):
    pass


class _NotReadable(Exception):
    """The preflight could not read something; the message says what. No statement about the archive."""


# ---------------------------------------------------------------- where to write

_KICAD_SUFFIXES = (".kicad_pro", ".kicad_sch", ".kicad_pcb")


def _check_target(target_dir: str | None) -> Path:
    given = target_dir if target_dir not in (None, "") else str(parts_index.default_target_dir())
    if "\x00" in given:
        raise RefreshRefusal("target_refused", "The target directory holds a NUL character.")
    if parts_index._is_network_path(given):
        raise RefreshRefusal(
            "target_refused",
            "A network (UNC) target directory is refused: the index is written to a local disk only.",
        )
    path = Path(os.path.expanduser(given))
    if not path.is_absolute():
        raise RefreshRefusal(
            "target_refused",
            f"The target directory {given!r} is not an absolute path; a relative one would depend on the "
            "server's working directory.",
        )
    resolved = path.resolve()
    if resolved.exists() and not resolved.is_dir():
        raise RefreshRefusal("target_refused", f"{str(resolved)!r} exists and is not a directory.")
    for folder in (resolved, *resolved.parents):
        if (folder / ".git").exists():
            raise RefreshRefusal(
                "target_refused",
                f"{str(resolved)!r} lies inside a git repository ({str(folder)!r}); the index is a download of hundreds of MB "
                "and never belongs in a repository. Choose a directory outside it.",
            )
        try:
            hit = next((e.name for e in folder.iterdir() if e.name.lower().endswith(_KICAD_SUFFIXES)), None)
        except OSError:
            hit = None
        if hit is not None:
            raise RefreshRefusal(
                "target_refused",
                f"{str(resolved)!r} lies inside a KiCad project folder ({str(folder)!r} holds {hit}); the index "
                "never goes into a project. Choose a directory outside it.",
            )
    return resolved


# ---------------------------------------------------------------- network

def check_url(url: str) -> str | None:
    """None when ``url`` may be fetched, else why not."""
    if not url or any(c.isspace() or ord(c) < 32 for c in url):
        return "the URL holds whitespace or control characters"
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return "the URL does not parse"
    if parts.scheme != "https":
        return "only https URLs are fetched"
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return "a URL with credentials is refused"
    if port is not None:
        return "a URL with a port is refused"
    if (parts.hostname or "") not in ALLOWED_HOSTS:
        return f"host {parts.hostname!r} is not allow-listed ({', '.join(sorted(ALLOWED_HOSTS))})"
    path = urllib.parse.unquote(parts.path)  # %2e%2e and ..%2f are dot segments too
    if not path.startswith(ALLOWED_PATH_PREFIX) or "\\" in path or any(seg in (".", "..") for seg in path.split("/")):
        return f"the path is not under {ALLOWED_PATH_PREFIX} or holds dot segments"
    return None


class _CheckedRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        problem = check_url(newurl)
        if problem:
            raise urllib.error.URLError(f"redirect refused: {problem}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def build_opener() -> Any:
    return urllib.request.build_opener(_CheckedRedirect)


def segment_urls(count: int) -> list[str]:
    """URLs of ``count`` segments in reading order: ``cache.z01`` .. then ``cache.zip`` (the last one)."""
    names = [f"cache.z{n:02d}" for n in range(1, count)] + [ARCHIVE_NAME]
    return [BASE_URL + name for name in names]


def _open(opener: Any, url: str, method: str, **headers: str) -> Any:
    problem = check_url(url)
    if problem:
        raise RefreshRefusal("url_refused", f"Refused to fetch {url}: {problem}.", url=url)
    request = urllib.request.Request(url, method=method, headers={"User-Agent": "boardproof-parts-index-refresh", **headers})
    try:
        response = opener.open(request, timeout=TIMEOUT_S)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise _NotFound(url) from None
        raise RefreshRefusal("download_failed", f"{url} answered HTTP {exc.code}.", url=url) from None
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
        raise RefreshRefusal("download_failed", f"Fetching {url} failed: {type(exc).__name__}: {exc}", url=url) from None
    geturl = getattr(response, "geturl", None)
    if callable(geturl):
        problem = check_url(geturl())
        if problem:
            try:
                response.close()
            finally:
                raise RefreshRefusal("url_refused", f"{url} ended at a URL that is refused: {problem}.", url=url)
    return response


def _declared_length(response: Any, url: str) -> int | None:
    headers = getattr(response, "headers", None)
    raw = headers.get("Content-Length") if headers is not None else None
    if raw is None:
        return None
    text = str(raw).strip()
    if not text.isascii() or not text.isdigit() or len(text) > MAX_LENGTH_DIGITS:
        shown = raw if len(str(raw)) <= 40 else str(raw)[:40] + "..."
        raise RefreshRefusal("download_failed", f"{url} sent an unreadable or implausible Content-Length {shown!r}.", url=url)
    return int(text)


def probe_segments(opener: Any) -> list[dict]:
    """HEAD every segment: the list of ``{url, size_bytes}`` in reading order. ``cache.zip`` must exist."""
    found: list[dict] = []
    for number in range(1, MAX_SEGMENTS):
        url = f"{BASE_URL}cache.z{number:02d}"
        try:
            response = _open(opener, url, "HEAD")
        except _NotFound:
            break
        with response:
            found.append({"url": url, "size_bytes": _declared_length(response, url)})
    else:
        raise RefreshRefusal("too_many_segments", f"More than {MAX_SEGMENTS - 1} split parts; refused.")
    url = BASE_URL + ARCHIVE_NAME
    try:
        response = _open(opener, url, "HEAD")
    except _NotFound:
        raise RefreshRefusal("archive_missing", f"{url} does not exist (HTTP 404).", url=url) from None
    with response:
        found.append({"url": url, "size_bytes": _declared_length(response, url)})
    return found


def _range_reader(opener: Any, segments: list[dict]) -> Callable[[int, int], bytes]:
    """``read(position, count)`` over the segments laid end to end, by range requests; fewer bytes only at the end."""
    left = PROBE_TOTAL_BYTES

    def one(url: str, size: int, start: int, count: int) -> bytes:
        nonlocal left
        left -= count
        if left < 0:
            raise _NotReadable(f"more than {PROBE_TOTAL_BYTES} bytes would be needed")
        wanted = f"bytes {start}-{start + count - 1}/{size}"
        try:
            with _open(opener, url, "GET", Range=f"bytes={start}-{start + count - 1}") as response:
                headers = getattr(response, "headers", None)
                if getattr(response, "status", None) != 206 or headers is None or headers.get("Content-Range") != wanted:
                    raise _NotReadable(f"{url} did not answer the range request with that range")
                data = b""
                while len(data) < count and (block := response.read(min(READ_BLOCK, count - len(data)))):
                    data += block
        except _NotFound:
            raise _NotReadable(f"{url} is gone (HTTP 404)") from None
        except RefreshRefusal as exc:
            raise _NotReadable(exc.message) from None
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise _NotReadable(f"reading {url} broke off: {type(exc).__name__}: {exc}") from None
        if len(data) != count:
            raise _NotReadable(f"{url} delivered {len(data)} of {count} bytes")
        return data

    def read(position: int, count: int) -> bytes:
        out = b""
        for segment in segments:
            size = segment["size_bytes"]
            if count > 0 and 0 <= position < size:
                part = one(segment["url"], size, position, min(count, size - position))
                out += part
                position, count = 0, count - len(part)
            else:
                position -= size
        return out

    return read


def _download_segment(opener: Any, url: str, sink: Any, budget: int, deadline: float) -> int:
    try:
        response = _open(opener, url, "GET")
    except _NotFound:
        raise
    got = 0
    try:
        with response:
            declared = _declared_length(response, url)
            if declared is not None and declared > budget:
                raise RefreshRefusal("download_too_large", f"{url} announces {declared} bytes; at most {budget} remain of the "
                                     f"{MAX_DOWNLOAD_BYTES} byte cap.", url=url)
            while True:
                if _clock() > deadline:
                    raise RefreshRefusal("download_timeout", f"The download passed its {DEADLINE_S} second limit during {url}.", url=url)
                block = response.read(min(READ_BLOCK, budget - got + 1))
                if not block:
                    break
                got += len(block)
                if got > budget:
                    raise RefreshRefusal("download_too_large", f"{url} passed the {MAX_DOWNLOAD_BYTES} byte download cap.", url=url)
                sink(block)
    except RefreshRefusal:
        raise
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise RefreshRefusal("truncated_download", f"Reading {url} broke off after {got} bytes: {type(exc).__name__}: {exc}", url=url) from None
    if declared is not None and got != declared:
        raise RefreshRefusal("truncated_download", f"{url} announced {declared} bytes and delivered {got}.", url=url)
    if got == 0:
        raise RefreshRefusal("truncated_download", f"{url} delivered no bytes.", url=url)
    return got


def _download_all(opener: Any, archive: Path) -> list[int]:
    """Download the segments into one file, in order; returns each segment's size."""
    deadline = _clock() + DEADLINE_S
    sizes: list[int] = []
    with archive.open("wb") as out:
        for number in range(1, MAX_SEGMENTS):
            url = f"{BASE_URL}cache.z{number:02d}"
            try:
                sizes.append(_download_segment(opener, url, out.write, MAX_DOWNLOAD_BYTES - sum(sizes), deadline))
            except _NotFound:
                break
        else:
            raise RefreshRefusal("too_many_segments", f"More than {MAX_SEGMENTS - 1} split parts; refused.")
        url = BASE_URL + ARCHIVE_NAME
        try:
            sizes.append(_download_segment(opener, url, out.write, MAX_DOWNLOAD_BYTES - sum(sizes), deadline))
        except _NotFound:
            raise RefreshRefusal("archive_missing", f"{url} does not exist (HTTP 404).", url=url) from None
    return sizes


# ---------------------------------------------------------------- the split zip

def _unsafe_name(name: str) -> bool:
    return (not name or "\\" in name or "\x00" in name or name.startswith("/") or ":" in name
            or any(part in ("", ".", "..") for part in name.rstrip("/").split("/")))


def _invalid(message: str) -> RefreshRefusal:
    return RefreshRefusal("archive_invalid", f"The downloaded archive is not a readable zip: {message}")


@dataclass(frozen=True)
class _Member:
    """Where the one expected member lies in the segments laid end to end, and what the directory says of it."""

    method: int
    packed: int
    size: int
    crc: int
    data_at: int


def _zip64_values(extra: bytes, wanted: list[bool]) -> list[int | None]:
    """The zip64 extra field (id 1): the values of (size, packed size, offset, disk) that the fixed fields of the
    header leave to it, in that order; ``None`` for the others."""
    pos = 0
    while pos + 4 <= len(extra):
        ident, length = struct.unpack_from("<HH", extra, pos)
        body = extra[pos + 4:pos + 4 + length]
        pos += 4 + length
        if ident != 1:
            continue
        out: list[int | None] = []
        at = 0
        for needed, form in zip(wanted, ("<Q", "<Q", "<Q", "<I"), strict=True):
            if not needed:
                out.append(None)
                continue
            if at + struct.calcsize(form) > len(body):
                raise _invalid("a zip64 extra field is cut short")
            out.append(struct.unpack_from(form, body, at)[0])
            at += struct.calcsize(form)
        return out
    raise _invalid("a header points to a zip64 extra field that is not there")


def _zip64_end(read: Callable[[int, int], bytes], sizes: list[int], prefix: list[int], end_at: int) -> tuple[int, ...]:
    """(disk, directory disk, entries, directory size, directory offset) from the zip64 end record before ``end_at``."""
    at = end_at - _ZIP64_LOCATOR.size
    raw = read(at, _ZIP64_LOCATOR.size) if at >= 0 else b""
    if len(raw) != _ZIP64_LOCATOR.size or raw[:4] != b"PK\x06\x07":
        raise _invalid("the end record points to zip64 data, and there is no zip64 locator")
    _, on_disk, offset, _ = _ZIP64_LOCATOR.unpack(raw)
    if on_disk >= len(sizes) or prefix[on_disk] + offset + _ZIP64_EOCD.size > at:
        raise _invalid("the zip64 end record is not where its locator says")
    raw = read(prefix[on_disk] + offset, _ZIP64_EOCD.size)
    if len(raw) != _ZIP64_EOCD.size or raw[:4] != b"PK\x06\x06":
        raise _invalid("the zip64 end record is not where its locator says")
    _, _, _, _, disk, cd_disk, _, n_total, cd_size, cd_off = _ZIP64_EOCD.unpack(raw)
    return disk, cd_disk, n_total, cd_size, cd_off


def read_member(read: Callable[[int, int], bytes], sizes: list[int]) -> _Member:
    """Find and check the one expected member of the (split) zip, before a byte of it is unpacked.

    ``read(position, count)`` reads from the segments laid end to end, ``sizes`` are their lengths. Offsets in a split
    archive count from the start of the disk they name, so they are turned into positions in that sequence.
    """
    total = sum(sizes)
    prefix = [sum(sizes[:i]) for i in range(len(sizes) + 1)]
    tail_len = min(total, 65_557)  # the end record is 22 bytes plus a comment of at most 65535: exactly this window
    tail = read(total - tail_len, tail_len)
    at = tail.rfind(b"PK\x05\x06")
    if at < 0 or len(tail) - at < _EOCD.size:
        raise _invalid("no end-of-central-directory record (a segment is missing or cut short)")
    _, disk, cd_disk, n_here, n_total, cd_size, cd_off, _ = _EOCD.unpack_from(tail, at)
    if _IN_ZIP64_16 in (disk, cd_disk, n_here, n_total) or _IN_ZIP64_32 in (cd_size, cd_off):
        disk, cd_disk, n_total, cd_size, cd_off = _zip64_end(read, sizes, prefix, total - tail_len + at)
    if disk != len(sizes) - 1:
        raise RefreshRefusal(
            "segment_count_mismatch",
            f"The archive says it has {disk + 1} segments and {len(sizes)} are there: a part is missing or extra.",
        )
    if cd_disk > disk:
        raise _invalid("the central directory starts on a disk after the last")
    if n_total > MAX_ENTRIES:
        raise RefreshRefusal("too_many_members", f"The archive lists {n_total} members; at most {MAX_ENTRIES} are accepted.")
    if cd_size > MAX_CD_BYTES:
        raise _invalid(f"the central directory claims {cd_size} bytes, which is too large (at most {MAX_CD_BYTES} are read)")
    cd_start = prefix[cd_disk] + cd_off
    # The bound and the length check below overlap on purpose: the bound keeps the read inside the file,
    # the length check catches a file that changed; either alone gives the same refusal.
    if cd_start + cd_size > total:
        raise _invalid("the central directory lies outside the file")
    directory = read(cd_start, cd_size)
    if len(directory) != cd_size:
        raise _invalid("the central directory is cut short")
    entries = []
    pos = 0
    for _ in range(n_total):
        if directory[pos:pos + 4] != b"PK\x01\x02" or pos + _CD.size > len(directory):
            raise _invalid("a central directory entry is damaged")
        (_, _, _, flags, method, _, _, crc, csize, usize, nlen, xlen, clen, disk_start, _, _, loc_off) = _CD.unpack_from(directory, pos)
        raw = directory[pos + _CD.size:pos + _CD.size + nlen]
        extra = directory[pos + _CD.size + nlen:pos + _CD.size + nlen + xlen]
        if len(raw) != nlen or len(extra) != xlen:
            raise _invalid("a member name or its extra field is cut short")
        pos += _CD.size + nlen + xlen + clen
        try:
            name = raw.decode("utf-8" if flags & 0x800 else "cp437")
        except UnicodeDecodeError:
            raise RefreshRefusal("unsafe_member", "A member name is not readable text; refused.") from None
        entries.append((name, flags, method, crc, csize, usize, disk_start, loc_off, extra))
    for name, *_rest in entries:
        if _unsafe_name(name):
            raise RefreshRefusal("unsafe_member", f"The archive holds a member named {name!r} (a path, '..', a backslash or similar); refused, nothing extracted.")
    for name, *_rest in entries:
        if name != MEMBER_NAME:
            raise RefreshRefusal("unexpected_member", f"The archive holds {name!r}; only {MEMBER_NAME!r} is expected; refused, nothing extracted.")
    if len(entries) != 1:
        raise RefreshRefusal("unexpected_member", f"The archive must hold exactly one member {MEMBER_NAME!r}; it lists {len(entries)}.")
    name, flags, method, crc, csize, usize, disk_start, loc_off, extra = entries[0]
    if flags & 0x1:
        raise RefreshRefusal("archive_unsupported", "An encrypted member is not supported.")
    if method not in (0, 8):
        raise RefreshRefusal("archive_unsupported", f"Compression method {method} is not supported (stored and deflate only).")
    wanted = [usize == _IN_ZIP64_32, csize == _IN_ZIP64_32, loc_off == _IN_ZIP64_32, disk_start == _IN_ZIP64_16]
    if any(wanted):
        wide = _zip64_values(extra, wanted)
        usize, csize, loc_off, disk_start = (
            fixed if value is None else value for value, fixed in zip(wide, (usize, csize, loc_off, disk_start), strict=True))
    if usize > MAX_MEMBER_BYTES:
        raise RefreshRefusal("member_too_large", f"The member declares {usize} bytes; at most {MAX_MEMBER_BYTES} are accepted.")
    if method == 0 and csize != usize:
        raise _invalid("a stored member whose sizes differ")
    if disk_start >= len(sizes):
        raise _invalid("a member starts on a disk that does not exist")
    marker = read(0, 4) == _SPLIT_MARKER
    base = prefix[disk_start] + loc_off
    if base + _LOCAL.size > total:
        raise _invalid("the member's local header lies outside the file")
    start = None
    for candidate in (base, base + 4) if marker and disk_start == 0 else (base,):
        head = read(candidate, _LOCAL.size)
        if len(head) != _LOCAL.size or head[:4] != b"PK\x03\x04":
            continue
        _, _, lflags, _, _, _, _, lcsize, lusize, lnlen, lxlen = _LOCAL.unpack(head)
        rest = read(candidate + _LOCAL.size, lnlen + lxlen)
        if len(rest) != lnlen + lxlen or rest[:lnlen] != MEMBER_NAME.encode("ascii"):
            continue
        if not lflags & 0x8:  # with that flag the sizes follow the data and the header need not hold them
            lwanted = [lusize == _IN_ZIP64_32, lcsize == _IN_ZIP64_32, False, False]
            if any(lwanted):
                wide = _zip64_values(rest[lnlen:], lwanted)
                lusize, lcsize = (fixed if value is None else value for value, fixed in zip(wide[:2], (lusize, lcsize), strict=True))
            if (lusize, lcsize) != (usize, csize):
                raise _invalid("the member's local header and the directory give different sizes")
        start = candidate + _LOCAL.size + lnlen + lxlen
        break
    # The bound overlaps with _inflate's short-read refusal (same code); kept so no read starts past the end.
    if start is None or start + csize > total:
        raise _invalid("the member's local header or data is not where the directory says")
    return _Member(method, csize, usize, crc, start)


def _file_reader(fh: Any) -> Callable[[int, int], bytes]:
    def read(position: int, count: int) -> bytes:
        fh.seek(position)
        return fh.read(count)

    return read


def extract_member(archive: Path, sizes: list[int], out_path: Path) -> int:
    """Write the one expected member of the (split) zip in ``archive`` (its segments laid end to end, ``sizes`` their
    lengths) to ``out_path``; returns its size. Refuses before the first byte when the disk has no room for it."""
    with archive.open("rb") as fh:
        member = read_member(_file_reader(fh), sizes)
        _check_space(out_path.parent, _room_for(member.size))
        fh.seek(member.data_at)
        return _inflate(fh, out_path, member.method, member.packed, member.size, member.crc)


# ---------------------------------------------------------------- before the download

def _room_for(member_size: int) -> int:
    """The unpacked file and a quarter more for the search index (measured on the real file: 12.1 percent of it)."""
    return member_size + member_size // 4


def _free_bytes(folder: Path) -> int | None:
    """Free bytes of the disk ``folder`` is or will be on; ``None`` when the system does not say."""
    for place in (folder, *folder.parents):
        if place.exists():
            try:
                return shutil.disk_usage(place).free
            except OSError:
                return None
    return None


def _check_space(folder: Path, needed: int) -> None:
    free = _free_bytes(folder)
    if free is not None and free < needed:
        raise RefreshRefusal("disk_space", f"{needed} bytes are needed on the disk of {str(folder)!r} and {free} are free.",
                             needed_bytes=needed, free_bytes=free)


def _first_pages(read: Callable[[int, int], bytes], member: _Member) -> bytes:
    packed = read(member.data_at, min(member.packed, PROBE_PACKED_BYTES))
    if member.method == 0:
        return packed
    try:
        return zlib.decompressobj(-15).decompress(packed, PROBE_INFLATED_BYTES)
    except zlib.error as exc:
        raise _invalid(f"the deflate stream is damaged ({exc})") from None


def _layout_of_first_pages(data: bytes) -> str:
    """The table layout of a database of which only the first pages are at hand, read in memory."""
    if data[:16] != b"SQLite format 3\x00" or len(data) < 512:
        raise RefreshRefusal("index_unreadable", "The published file does not start as a SQLite database.")
    page = int.from_bytes(data[16:18], "big")
    page = 65536 if page == 1 else page
    if page < 512 or page & (page - 1) or len(data) < page:
        raise RefreshRefusal("index_unreadable", f"The published file names the page size {page}, which SQLite does not have.")
    cut = bytearray(data[:len(data) - len(data) % page])
    cut[18:20] = b"\x01\x01"  # not in WAL mode: a database in memory has no log beside it
    cut[28:32] = (len(cut) // page).to_bytes(4, "big")  # the header's page count: SQLite refuses a file that is shorter
    conn = sqlite3.connect(":memory:")
    try:
        if not hasattr(conn, "deserialize"):
            raise _NotReadable("this Python's SQLite cannot open a database in memory")
        conn.deserialize(bytes(cut))
        return parts_index.detect_layout(conn, "The published file").name
    except parts_index.IndexRefusal as exc:
        raise RefreshRefusal(exc.code, exc.message, **exc.extra) from None
    except sqlite3.Error as exc:
        raise _NotReadable(f"the table definitions are not in the first {len(cut)} bytes ({exc})") from None
    finally:
        conn.close()


@dataclass
class _Preflight:
    """What is known before the download. ``refusal``: a real run would refuse, and why. ``unknown``: what could not
    be checked; it is never a pass."""

    segments: list[dict]
    member: _Member | None = None
    layout: str | None = None
    needed: int | None = None
    free: int | None = None
    refusal: RefreshRefusal | None = None
    unknown: str | None = None


def _preflight(opener: Any, target: Path) -> _Preflight:
    """HEAD every segment, then read the archive's directory and the first pages of the database by range requests.
    Raises only when the segments themselves cannot be probed."""
    check = _Preflight(probe_segments(opener))
    sizes = [s["size_bytes"] for s in check.segments]
    if any(size is None for size in sizes):
        check.unknown = "the site does not announce the size of every segment"
        return check
    if 0 in sizes:
        check.refusal = RefreshRefusal("truncated_download", f"{check.segments[sizes.index(0)]['url']} is empty.")
        return check
    if sum(sizes) > MAX_DOWNLOAD_BYTES:
        check.refusal = RefreshRefusal("download_too_large", f"The announced download is {sum(sizes)} bytes, over the {MAX_DOWNLOAD_BYTES} byte cap.")
        return check
    check.free = _free_bytes(target)
    read = _range_reader(opener, check.segments)
    try:
        check.member = read_member(read, sizes)
        check.needed = sum(sizes) + _room_for(check.member.size)
        _check_space(target, check.needed)
        check.layout = _layout_of_first_pages(_first_pages(read, check.member))
        if check.free is None:
            check.unknown = "the system does not say how much disk space is free"
    except _NotReadable as exc:
        check.unknown = str(exc)
    except RefreshRefusal as exc:
        check.refusal = exc
    if check.member is None and check.refusal is None:
        check.needed = sum(sizes)  # the unpacked size is unknown: at least the download has to fit
        try:
            _check_space(target, check.needed)
        except RefreshRefusal as exc:
            check.refusal = exc
    return check


def _inflate(fh: Any, out_path: Path, method: int, csize: int, usize: int, crc: int) -> int:
    written = 0
    check = 0
    inflater = zlib.decompressobj(-15) if method == 8 else None

    def emit(sink: Any, data: bytes) -> None:
        nonlocal written, check
        if not data:
            return
        written += len(data)
        if written > usize:
            raise RefreshRefusal("member_size_mismatch", f"The member inflates past its declared {usize} bytes; refused.")
        check = zlib.crc32(data, check)
        sink(data)

    remaining = csize
    with out_path.open("wb") as out_fh:
        try:
            while remaining > 0:
                block = fh.read(min(CHUNK, remaining))
                if not block:
                    raise _invalid("the member's data is cut short")
                remaining -= len(block)
                if inflater is None:
                    emit(out_fh.write, block)
                    continue
                pending = block
                while pending:
                    emit(out_fh.write, inflater.decompress(pending, CHUNK))
                    pending = inflater.unconsumed_tail
            if inflater is not None:
                emit(out_fh.write, inflater.flush())
                if not inflater.eof:
                    raise _invalid("the deflate stream ends early")
        except zlib.error as exc:
            raise _invalid(f"the deflate stream is damaged ({exc})") from None
    if written != usize:
        raise RefreshRefusal("member_size_mismatch", f"The member has {written} bytes, the directory says {usize}; refused.")
    if check != crc:
        raise RefreshRefusal("crc_mismatch", "The member's CRC-32 does not match the directory; the download is damaged.")
    return written


# ---------------------------------------------------------------- the index

def _add_search_index(path: Path) -> bool:
    """Add the search index to our own copy of a source-db-v2 file (the published one has none, and a search would read
    millions of rows). The older layout brings its own. A file no layout fits is left to ``_validate`` to refuse."""
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, isolation_level=None)
    except sqlite3.Error as exc:
        raise RefreshRefusal("index_unreadable", f"The downloaded file could not be opened: {exc}") from None
    try:
        if parts_index.detect_layout(conn, TARGET_NAME).name != parts_index.V2_FORMAT:
            return False
        conn.execute("PRAGMA journal_mode = OFF")  # a failure throws the whole copy away
        # SQLite would sort in the system's temp folder, a disk that may be small and is not checked. In memory it took
        # 0.8 GB for the 6.5 million parts of 2026-12-22.
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("PRAGMA cache_size = -64000")
        conn.execute(SEARCH_INDEX)
        return True
    except parts_index.IndexRefusal:
        return False
    except MemoryError:
        raise RefreshRefusal("search_index_failed", "There is too little memory to build the search index of the new file (it needs about 1 GB).") from None
    except sqlite3.OperationalError as exc:
        raise RefreshRefusal("search_index_failed", f"The search index could not be added to the new file (is the disk full?): {exc}") from None
    except sqlite3.Error as exc:
        raise RefreshRefusal("index_unreadable", f"The downloaded file could not be read: {exc}") from None
    finally:
        conn.close()


def _info(conn: Any, layout: Any, path: Path) -> dict:
    """The reader's own index block for ``path``, without the path (the temporary copy's would only confuse)."""
    info = parts_index.index_info(parts_index.summarise(conn, layout), layout, path)
    del info["path"]
    info["file"] = TARGET_NAME
    return info


def _validate(path: Path) -> dict:
    """The extracted file must open as the reader needs it and hold parts; returns its index info."""
    try:
        conn, layout = parts_index.open_index(str(path))
    except parts_index.IndexRefusal as exc:
        raise RefreshRefusal(exc.code, f"The downloaded file is not a usable parts index: {exc.message}", **exc.extra) from None
    try:
        try:
            verdict = conn.execute("PRAGMA quick_check(1)").fetchone()
            if verdict is None or verdict[0] != "ok":
                raise RefreshRefusal("index_unreadable", f"The downloaded file fails SQLite's integrity check: {verdict[0] if verdict else 'no answer'}.")
            info = _info(conn, layout, path)
        except sqlite3.Error as exc:
            raise RefreshRefusal("index_unreadable", f"The downloaded file could not be read: {exc}") from None
    finally:
        conn.close()
    if not info["part_count"]:
        raise RefreshRefusal("index_empty", "The downloaded index holds no parts; the old index is kept.")
    return info


def _existing_info(target: Path) -> dict | None:
    if not target.is_file():
        return None
    try:
        conn, layout = parts_index.open_index(str(target))
    except (parts_index.IndexRefusal, sqlite3.Error) as exc:
        return {"file": str(target), "readable": False, "note": f"The existing file is not a readable index: {exc}"}
    try:
        info = _info(conn, layout, target)
    except sqlite3.Error as exc:
        return {"file": str(target), "readable": False, "note": f"The existing file could not be read: {exc}"}
    finally:
        conn.close()
    return {"file": str(target), "readable": True, **info}


def _sweep_stale_temps(target_dir: Path) -> None:
    now = time.time()
    try:
        entries = list(target_dir.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            # is_symlink: rmtree refuses a link; the marker proves we made the folder (a user's own
            # .refresh-* folder is never touched).
            if entry.name.startswith(TEMP_PREFIX) and entry.is_dir() and not entry.is_symlink() \
                    and (entry / TEMP_MARKER).is_file() and now - entry.stat().st_mtime > STALE_TEMP_SECONDS:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def _licence_note() -> str:
    return (
        "You download this data to your own disk; nothing ships with Boardproof, and this tool makes no claim "
        "about the terms the data is published under: read the jlcparts project's terms yourself."
    )


# ---------------------------------------------------------------- the two entry points

def _size_note(check: _Preflight | None) -> str:
    if check is None or check.member is None:
        return "The jlcparts cache is large: hundreds of MB to download and several GB unpacked. Check free disk space."
    total = sum(s["size_bytes"] for s in check.segments)
    return (f"The download is {total / 1e6:.0f} MB and unpacks to {check.member.size / 1e9:.2f} GB; during the refresh about "
            f"{(check.needed or 0) / 1e9:.1f} GB of free disk are needed. The sizes change with every build.")


def plan(target_dir: str | None, *, opener: Any = None) -> dict:
    """Dry run: where it would write, what it would download and whether a real run would refuse it. Writes nothing, not
    even the directory."""
    target = _check_target(target_dir)
    out_path = target / TARGET_NAME
    result: dict[str, Any] = {
        "ok": True, "status": "planned", "dry_run": True, "written": False,
        "target_dir": str(target), "target_path": str(out_path),
        "existing_index": _existing_info(out_path),
        "limits": {
            "max_download_bytes": MAX_DOWNLOAD_BYTES, "max_extracted_bytes": MAX_MEMBER_BYTES,
            "timeout_seconds_per_socket_operation": TIMEOUT_S, "deadline_seconds": DEADLINE_S,
        },
        "notes": [_size_note(None), _licence_note()],
        "next_step": "Call again with dry_run=false to download, check and replace the index.",
    }
    try:
        check = _preflight(opener if opener is not None else build_opener(), target)
    except RefreshRefusal as exc:
        result["download"] = {"urls": segment_urls(1), "sizes_known": False,
                              "probe_failed": {"reason": exc.code, "message": exc.message},
                              "url_list_note": "The number of split parts could not be probed; the list shows the final segment only."}
        result.update(ok=False, status="probe_failed", would_fail=True, reason=exc.code,
                      message=f"A real run would fail now: {exc.message}")
        result.pop("next_step", None)
        return result
    sizes = [s["size_bytes"] for s in check.segments]
    known = all(s is not None for s in sizes)
    result["notes"][0] = _size_note(check)
    result["download"] = {
        "urls": [s["url"] for s in check.segments], "sizes_bytes": sizes, "sizes_known": known,
        "total_bytes": sum(sizes) if known else None, "size_source": "HEAD Content-Length",
    }
    result["archive"] = {"unpacked_bytes": check.member.size if check.member else None, "layout": check.layout,
                         "source": "range requests: the archive's directory and the first pages of the database"}
    result["disk"] = {"needed_bytes": check.needed, "free_bytes": check.free}
    if check.refusal is not None:
        result.update(ok=False, status="refused", would_fail=True, reason=check.refusal.code,
                      message=f"A real run would refuse this: {check.refusal.message}")
        result.pop("next_step", None)
    elif check.unknown is not None:
        result.update(ok=False, status="check_incomplete", would_fail=None, reason="not_checked",
                      message=f"Not everything could be checked before the download: {check.unknown}.",
                      next_step="Tell the user what could not be checked. A real run (dry_run=false) checks it after the "
                                "download and may refuse then; start it only if the user wants that.")
    else:
        result["would_fail"] = False
        result["notes"].append("Checked before the download: sizes, number of segments, zip format, table layout and free disk. "
                               "Only a real run can check the data itself (CRC-32, SQLite's integrity check, that it holds parts).")
    return result


def refresh(target_dir: str | None, *, opener: Any = None) -> dict:
    """Download, check and replace the index. All or nothing: on any failure the old index is untouched."""
    target = _check_target(target_dir)
    out_path = target / TARGET_NAME
    old_kept = str(out_path) if out_path.is_file() else None
    if not _LOCK.acquire(blocking=False):
        raise RefreshRefusal("refresh_in_progress", "Another refresh is running in this server; wait for it.", old_index_kept=old_kept)
    work: Path | None = None
    try:
        try:
            source = opener if opener is not None else build_opener()
            unchecked = None
            try:
                check = _preflight(source, target)
            except RefreshRefusal as exc:
                if exc.code in _PROBE_IS_FINAL:
                    exc.extra["downloaded_bytes"] = 0
                    raise
                unchecked = exc.message  # a passing error: the download below meets the same error or gets past it
            else:
                unchecked = check.unknown
                if check.refusal is not None:
                    check.refusal.extra["downloaded_bytes"] = 0
                    raise check.refusal
            target.mkdir(parents=True, exist_ok=True)
            _sweep_stale_temps(target)
            work = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX, dir=target))
            (work / TEMP_MARKER).touch()
            archive = work / "download.part"
            sizes = _download_all(source, archive)
            extracted = work / "extracted.sqlite3"
            member_bytes = extract_member(archive, sizes, extracted)
            archive.unlink()
            indexed = _add_search_index(extracted)
            info = _validate(extracted)
            index_bytes = extracted.stat().st_size
            try:
                os.replace(extracted, out_path)
            except OSError as exc:
                raise RefreshRefusal("replace_failed", f"The new index could not be moved into place (is it open in another program?): {exc}") from None
        except RefreshRefusal as exc:
            exc.extra.setdefault("old_index_kept", old_kept)
            raise
        except OSError as exc:
            raise RefreshRefusal("refresh_failed", f"{type(exc).__name__}: {exc}", old_index_kept=old_kept) from None
    finally:
        _LOCK.release()
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)
    result = {
        "ok": True, "status": "refreshed", "dry_run": False, "written": True,
        "target_path": str(out_path), "replaced_previous_index": old_kept is not None,
        "downloaded_bytes": sum(sizes), "segments": len(sizes), "unpacked_bytes": member_bytes,
        "index_bytes": index_bytes, "search_index_added": indexed, "index": info,
        "notes": [_licence_note()],
    }
    if unchecked is not None:
        result["notes"].append(f"Not checked before the download, only after it: {unchecked}.")
    result.update(_how_it_is_read(out_path, info))
    return result


def _how_it_is_read(out_path: Path, info: dict) -> dict:
    """Whether list_part_filters and filter_parts read the new file as things are, and what to set when they do not."""
    done = f"The index is at {out_path} (index_date {info['index_date']}, {info['part_count']} parts)."
    try:
        read = parts_index.resolve_index_path(None).resolve() == out_path.resolve()
    except parts_index.IndexRefusal:
        read = False
    if read:
        return {"read_without_setting": True, "message": f"{done} list_part_filters and filter_parts read it now; nothing has to be set."}
    return {
        "read_without_setting": False, "set_env": {parts_index.ENV_VAR: str(out_path)},
        "message": (f"{done} list_part_filters and filter_parts do not read it yet: this tool does not change "
                    f"{parts_index.ENV_VAR}; set it to that path, or pass index_path."),
    }


def run(target_dir: str | None = None, dry_run: bool = True, *, opener: Any = None) -> dict:
    """The tool's body: a plan by default, the download only with ``dry_run=False``."""
    try:
        if dry_run:
            return plan(target_dir, opener=opener)
        return refresh(target_dir, opener=opener)
    except RefreshRefusal as exc:
        out = {"ok": False, "status": "refused" if exc.code in _REFUSED_BEFORE_DOWNLOAD or exc.extra.get("downloaded_bytes") == 0 else "failed",
               "reason": exc.code, "message": exc.message, **exc.extra}
        if exc.extra.get("old_index_kept"):
            out["message"] += f" The previous index at {exc.extra['old_index_kept']} was not changed."
        return out


_PROBE_IS_FINAL = frozenset({"too_many_segments", "archive_missing", "url_refused"})  # the download would end the same way
_REFUSED_BEFORE_DOWNLOAD = frozenset({"target_refused", "url_refused", "refresh_in_progress"})
