"""Datasheet fetch + inspection (archived backlog P1-08).

Downloads a candidate part's datasheet PDF and extracts structured
content (pin tables, absolute maximum ratings, package dimensions) so
component selection can verify a part actually matches spec instead of
trusting a parametric-search match alone -- see docs/ARCHITECTURE.md
"Component sourcing". Fully automated (no human checkpoint here); an
inconclusive extraction just reports itself as such, evidence-gated,
the same shape toolsets/verification.py already uses -- the ambiguous
-match checkpoint that reacts to that is a separate ticket (P1-09).
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import time
import unicodedata
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
import pdfplumber

from boardproof.png_render import render_pdf_regions

_PIN_TABLE_HEADER_RE = re.compile(r"\bpin\b", re.IGNORECASE)
_RATINGS_HEADER_RE = re.compile(r"absolute maximum rating|maximum rating", re.IGNORECASE)
_DIMENSION_HEADER_RE = re.compile(r"package|dimension|land pattern|footprint", re.IGNORECASE)
_LCSC_RE = re.compile(r"^C\d+$", re.IGNORECASE)
_FLIGHT_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[1,"((?:\\.|[^"\\])*)"\]\)')
_T_RECORD_RE = re.compile(r"(?:^|\n)([0-9a-f]+):T([0-9a-f]+),")
_OSS_HOST_RE = re.compile(r"^jlc-prod-smt\.oss-[a-z0-9-]+\.aliyuncs\.com$", re.IGNORECASE)
_URL_C_NUMBER_RE = re.compile(r"(?:^|[^A-Za-z0-9])(C\d{3,})(?=[^A-Za-z0-9]|$)", re.IGNORECASE)
_JLCPCB_PARTDETAIL_URL = "https://jlcpcb.com/partdetail/{lcsc_id}"
_DATASHEET_HEADERS = {"User-Agent": "boardproof/0.1 (+datasheet-fetch)"}

# datasheet_url comes from third-party provider data (PartResult.datasheet_url,
# populated by scraped/API sourcing results) -- treat it as untrusted input.
# Security fix (2026-09-02, from an independent review that verified
# https://x/a/..\..\evil.pdf produced a filename that escaped output_dir):
# cap response size and only accept http(s) URLs.
_MAX_DATASHEET_BYTES = 50 * 1024 * 1024  # 50MB -- generous for a datasheet PDF
_MAX_PAGE_BYTES = 2 * 1024 * 1024  # 2MB cap for JLCPCB partdetail HTML
_MAX_ITEMS = 20  # max entries per batch call
_REQUEST_TIMEOUT_S = 30.0
_TOTAL_TIMEOUT_S = 180.0
_MAX_REDIRECTS = 5
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
_NAT64 = ipaddress.ip_network("64:ff9b::/96")  # the last 32 bits are the IPv4 address that is reached


class _Refused(Exception):
    """A request that is not made; the text is the reason reported to the caller (it never holds the URL)."""


def _address_problem(url: str) -> str | None:
    """Why ``url`` must not be requested, or None. Only a host whose every address is a public one is allowed.

    The name is resolved here and again by the request itself, so a name server that changes its answer
    between the two (DNS rebinding) is not caught."""
    try:
        parsed = urlparse(url)
        host, port = parsed.hostname, parsed.port
    except ValueError:
        return "the URL cannot be parsed"
    if parsed.scheme.lower() not in ("http", "https") or not host:
        return "not an http(s) URL with a host"
    try:
        found = socket.getaddrinfo(host, port or 443, type=socket.SOCK_STREAM)
        addresses = [ipaddress.ip_address(info[4][0].split("%")[0]) for info in found]
    except (OSError, ValueError):
        return f"host {host!r} does not resolve to a public address"
    for address in addresses:
        mapped = getattr(address, "ipv4_mapped", None) or address
        if mapped.version == 6 and mapped in _NAT64:
            mapped = ipaddress.ip_address(int(mapped) & 0xFFFFFFFF)
        if not mapped.is_global or mapped.is_multicast:
            return f"host {host!r} is not a public address (local, private and reserved networks are refused)"
    return None if addresses else f"host {host!r} does not resolve to a public address"


@contextmanager
def _open_public(url: str, *, deadline: float) -> Iterator[Any]:
    """GET ``url`` as a stream. Redirects are followed by hand so that every target is checked like the first."""
    for _ in range(_MAX_REDIRECTS + 1):
        if time.monotonic() >= deadline:
            raise _Refused(f"time limit ({_TOTAL_TIMEOUT_S:g} s) reached")
        problem = _address_problem(url)
        if problem:
            raise _Refused(problem)
        timeout_s = max(1.0, min(_REQUEST_TIMEOUT_S, deadline - time.monotonic()))
        with httpx.stream("GET", url, timeout=timeout_s, follow_redirects=False, headers=_DATASHEET_HEADERS) as response:
            location = response.headers.get("location") if response.status_code in _REDIRECT_CODES else None
            if not location:
                yield response
                return
        url = urljoin(url, location)
    raise _Refused(f"more than {_MAX_REDIRECTS} redirects")


def _component_records(joined: str) -> list[dict[str, Any]]:
    """Every JSON object of the Flight payload that has both ``componentCode`` and ``dataManualFileAccessIdUrl``."""
    decoder = json.JSONDecoder()
    records: list[dict[str, Any]] = []
    for match in re.finditer(r'"dataManualFileAccessIdUrl"\s*:', joined):
        start = joined.rfind("{", 0, match.start())
        while start >= 0:
            try:
                value, end = decoder.raw_decode(joined, start)
            except ValueError:
                value, end = None, 0
            if end > match.start() and isinstance(value, dict):
                if "dataManualFileAccessIdUrl" in value and isinstance(value.get("componentCode"), str):
                    records.append(value)
                break  # the innermost object around the key decides; an outer one is not the record
            start = joined.rfind("{", 0, start)
    return records


def _decode_flight_payload(html: str) -> str:
    """Decode Next.js ``self.__next_f.push([1, "..."])`` string chunks."""
    parts: list[str] = []
    for chunk in _FLIGHT_PUSH_RE.findall(html):
        try:
            parts.append(json.loads(f'"{chunk}"'))
        except ValueError:
            continue
    return "".join(parts)


def _parse_t_records(joined: str) -> dict[str, str]:
    """Parse Next.js Flight ``<id>:T<hex_byte_len>,<payload>`` text records, skipping truncated ones."""
    records: dict[str, str] = {}
    for match in _T_RECORD_RE.finditer(joined):
        rec_id = match.group(1)
        try:
            byte_len = int(match.group(2), 16)
        except ValueError:
            continue
        raw_after = joined[match.end():].encode("utf-8")
        if len(raw_after) < byte_len:
            continue  # truncated T-record: never accept a shorter slice
        try:
            records[rec_id] = raw_after[:byte_len].decode("utf-8")
        except UnicodeDecodeError:
            continue
    return records


def _parse_jlcpcb_partdetail(html: str, lcsc_id: str) -> dict[str, Any]:
    """Extract the expiring signed PDF URL and part metadata from a JLCPCB partdetail page.

    Uses Next.js Flight ``<id>:T<hex_byte_len>,<payload>`` framing referenced by the component's
    ``dataManualFileAccessIdUrl`` field so the signed URL belongs to that component and is sliced
    to its exact UTF-8 byte length with no trailing delimiter bytes.
    """
    joined = _decode_flight_payload(html)
    if not joined:
        return {
            "status": "incomplete",
            "reason": "JLCPCB partdetail page has no readable Next.js Flight payload (changed layout or bot block)",
            "source": "jlcpcb_partdetail",
            "lcsc_id": lcsc_id,
        }
    records = _component_records(joined)
    own = [r for r in records if r["componentCode"].upper() == lcsc_id.upper()]
    meta: dict[str, Any] = {"source": "jlcpcb_partdetail", "lcsc_id": lcsc_id}
    if not own:
        others = sorted({r["componentCode"] for r in records})
        return {
            "status": "incomplete",
            "reason": f"JLCPCB partdetail page has no datasheet record for {lcsc_id}"
            + (
                f" (records name {', '.join(others[:5])})"
                if others
                else " (the site sometimes serves a page without part data; else a changed layout or no datasheet)"
            ),
            **meta,
        }
    record = own[0]

    def _text(key: str) -> str | None:
        value = record.get(key)
        return value if isinstance(value, str) and value else None

    meta.update(
        source_lcsc_id=record["componentCode"],
        part_number=_text("componentModelEn"),
        manufacturer=_text("componentBrandEn"),
    )
    t_records = _parse_t_records(joined)
    links: list[str | None] = []
    for r in own:
        ref = r["dataManualFileAccessIdUrl"]
        if not isinstance(ref, str) or not ref.startswith("$"):
            return {
                "status": "incomplete",
                "reason": f"no dataManualFileAccessIdUrl Flight reference found on JLCPCB partdetail page for {lcsc_id}",
                **meta,
            }
        links.append(t_records.get(ref[1:]))
    signed_url = links[0]
    if not signed_url or not all(links):
        return {
            "status": "incomplete",
            "reason": f"referenced Flight T-record missing or truncated on JLCPCB partdetail page for {lcsc_id}",
            **meta,
        }
    # The page repeats the part's record with a new signature each time; the document is the URL without its query.
    if len({link.split("?", 1)[0] for link in links if link}) != 1:
        return {
            "status": "incomplete",
            "reason": f"the JLCPCB partdetail page names more than one datasheet document for {lcsc_id}",
            **meta,
        }
    parsed_url = urlparse(signed_url)
    if parsed_url.scheme != "https" or not _OSS_HOST_RE.match(parsed_url.hostname or ""):
        return {
            "status": "incomplete",
            "reason": f"signed datasheet PDF link for {lcsc_id} does not point to an allowed JLCPCB OSS host over https",
            **meta,
        }
    url_c_codes = {c.upper() for c in _URL_C_NUMBER_RE.findall(parsed_url.path)}
    if url_c_codes and lcsc_id.upper() not in url_c_codes:
        return {
            "status": "incomplete",
            "reason": f"signed datasheet URL names {sorted(url_c_codes)} instead of requested {lcsc_id}",
            **meta,
        }
    return {"status": "ok", "signed_url": signed_url, **meta}


def _free_name(name: str, item: str, claimed: dict[str, str]) -> str:
    """``name``, or ``name`` with a number when another item of this call already wrote that file (case ignored)."""
    stem, suffix, count = Path(name).stem, Path(name).suffix, 1
    while claimed.get(name.casefold(), item) != item:
        count += 1
        name = f"{stem}-{count}{suffix}"
    return name


def _fetch_pdf_url(
    url: str,
    output_dir: Path,
    *,
    deadline: float,
    claimed: dict[str, str],
    item: str,
    filename: str | None = None,
    source: str = "url",
    metadata: dict[str, Any] | None = None,
    redact_url: bool = False,
) -> dict[str, Any]:
    """Download ``url`` into a temporary file and move it into place only when it is a whole PDF, so that a
    failed download never creates, truncates or deletes a file of the caller."""
    extra = {k: v for k, v in (metadata or {}).items() if k not in {"status", "reason", "path", "bytes", "content_type", "url"}}
    extra.setdefault("source", source)
    url_info = {} if redact_url else {"url": url}

    def _incomplete(reason: str) -> dict[str, Any]:
        return {**extra, **url_info, "status": "incomplete", "reason": reason}

    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {**extra, "status": "incomplete", "reason": f"could not create output_dir: {exc}"}

    part: Path | None = None
    try:
        with _open_public(url, deadline=deadline) as response:
            if response.status_code != 200:
                return _incomplete(f"HTTP {response.status_code} fetching datasheet")

            content_type = response.headers.get("content-type", "")
            # Path(...).name strips any directory components the name might still contain, so dest can never
            # land outside output_dir regardless of how the filename was derived.
            chosen_name = Path(filename if filename is not None else _filename_from_url(url)).name
            chosen_name = _free_name(chosen_name, item, claimed)
            dest = output_dir / chosen_name

            header = bytearray()
            bytes_written = 0
            part = output_dir / f".datasheet-{uuid.uuid4().hex}.part"
            with part.open("xb") as fh:
                for chunk in response.iter_bytes():
                    if time.monotonic() >= deadline:
                        return _incomplete(f"time limit ({_TOTAL_TIMEOUT_S:g} s) reached during the download")
                    bytes_written += len(chunk)
                    if bytes_written > _MAX_DATASHEET_BYTES:
                        return _incomplete(f"response exceeded {_MAX_DATASHEET_BYTES} byte cap, aborted")
                    if len(header) < 5:
                        header.extend(chunk[: 5 - len(header)])
                        if len(header) == 5 and header != b"%PDF-":
                            break
                    fh.write(chunk)

            if header != b"%PDF-":
                return _incomplete(
                    f"response was not a PDF (content-type={content_type!r}); "
                    "likely a bot-block/redirect page rather than the real document"
                )
            os.replace(part, dest)
            claimed[chosen_name.casefold()] = item
            return {
                **extra,
                "status": "ok",
                "path": str(dest),
                "bytes": bytes_written,
                "content_type": content_type,
            }
    except _Refused as exc:
        return _incomplete(str(exc))
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as exc:
        return _incomplete(f"request failed ({type(exc).__name__})" if redact_url else f"request failed: {exc}")
    finally:
        if part is not None:
            part.unlink(missing_ok=True)


def _fetch_by_lcsc(lcsc_id: str, output_dir: Path, *, deadline: float, claimed: dict[str, str]) -> dict[str, Any]:
    norm = lcsc_id.upper()
    page_url = _JLCPCB_PARTDETAIL_URL.format(lcsc_id=norm)
    base = {"source": "jlcpcb_partdetail", "lcsc_id": norm}
    try:
        with _open_public(page_url, deadline=deadline) as response:
            if response.status_code != 200:
                return {
                    "status": "incomplete",
                    "reason": f"HTTP {response.status_code} fetching JLCPCB partdetail page for {norm}",
                    **base,
                }
            buf = bytearray()
            for chunk in response.iter_bytes():
                buf.extend(chunk)
                if len(buf) > _MAX_PAGE_BYTES or time.monotonic() >= deadline:
                    return {
                        "status": "incomplete",
                        "reason": f"JLCPCB partdetail page for {norm} exceeded the {_MAX_PAGE_BYTES} byte cap or the time limit",
                        **base,
                    }
            html = bytes(buf).decode("utf-8", errors="replace")
    except _Refused as exc:
        return {"status": "incomplete", "reason": str(exc), **base}
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        return {"status": "incomplete", "reason": f"request failed fetching JLCPCB partdetail for {norm}: {exc}", **base}

    parsed = _parse_jlcpcb_partdetail(html, norm)
    if parsed["status"] != "ok":
        return parsed
    parsed.pop("status", None)
    signed_url = parsed.pop("signed_url")
    # Signed OSS URLs expire; download immediately and never return or store the signed URL.
    return _fetch_pdf_url(
        signed_url,
        output_dir,
        deadline=deadline,
        claimed=claimed,
        item=norm,
        filename=f"{norm}.pdf",
        source="jlcpcb_partdetail",
        metadata=parsed,
        redact_url=True,
    )


def _fetch_one(item: str, output_dir: Path, *, deadline: float, claimed: dict[str, str]) -> dict[str, Any]:
    text = item.strip()
    try:
        return _fetch_text(text, item, output_dir, deadline=deadline, claimed=claimed)
    except Exception as exc:  # noqa: BLE001 -- web data decides what raises; one item must not end the batch
        # The type only: a message can hold the signed URL.
        return {"status": "incomplete", "reason": f"failed ({type(exc).__name__})"}


def _fetch_text(text: str, item: str, output_dir: Path, *, deadline: float, claimed: dict[str, str]) -> dict[str, Any]:
    if _LCSC_RE.match(text):
        return _fetch_by_lcsc(text, output_dir, deadline=deadline, claimed=claimed)
    if text.lower().startswith(("http://", "https://")):
        return _fetch_pdf_url(text, output_dir, deadline=deadline, claimed=claimed, item=text)
    return {"status": "incomplete", "reason": f"expected an LCSC number (C<digits>) or http(s) URL: {item!r}"}


def fetch_datasheet(
    url: str | None = None,
    output_dir: str | Path = "",
    items: list[str] | None = None,
) -> dict[str, Any]:
    """Download one or more candidate datasheet PDFs to output_dir.

    Accepts either a single ``url`` (which may be an ``http(s)`` URL or an LCSC
    number such as ``"C20069112"``) or a list of ``items`` mixing URLs and LCSC
    numbers (up to ``_MAX_ITEMS``). Evidence-gated: a bad URL, missing link,
    part mismatch, timeout, or non-PDF response is reported explicitly as
    ``status: "incomplete"``, never written to disk as a fake PDF, and leaves
    an existing file as it was. A downloaded PDF replaces a file of the same
    name from an earlier call; within one call a second item with that name
    gets a number. A host that is not a public address is refused, also as the
    target of a redirect. The part of a direct URL is not checked.
    """
    if items is not None and url:
        return {"status": "incomplete", "reason": "pass either url or items, not both"}
    if not str(output_dir).strip():
        return {"status": "incomplete", "reason": "output_dir is required"}
    out_dir = Path(output_dir)
    if items is None:
        if not url or not isinstance(url, str):
            return {"status": "incomplete", "reason": "missing url or items"}
        return _fetch_one(url, out_dir, deadline=time.monotonic() + _TOTAL_TIMEOUT_S, claimed={})
    if not isinstance(items, list) or not items or not all(isinstance(x, str) and x.strip() for x in items):
        return {"status": "incomplete", "reason": f"items must be a non-empty list of 1 to {_MAX_ITEMS} URLs or LCSC numbers"}
    if len(items) > _MAX_ITEMS:
        return {"status": "incomplete", "reason": f"too many items ({len(items)}); maximum is {_MAX_ITEMS}"}

    deadline = time.monotonic() + _TOTAL_TIMEOUT_S
    results: list[dict[str, Any]] = []
    claimed: dict[str, str] = {}  # file names this call has written, so that no item overwrites another's
    for raw in items:
        if time.monotonic() >= deadline:
            results.append({"item": raw, "status": "incomplete", "reason": f"batch time limit ({_TOTAL_TIMEOUT_S:g} s) reached"})
            continue
        res = _fetch_one(raw, out_dir, deadline=deadline, claimed=claimed)
        results.append({"item": raw, **res})
    ok_count = sum(1 for r in results if r["status"] == "ok")
    inc_count = len(results) - ok_count
    status = "ok" if inc_count == 0 else ("partial" if ok_count > 0 else "incomplete")
    return {"status": status, "results": results, "counts": {"ok": ok_count, "incomplete": inc_count}}


def inspect_datasheet(
    pdf_path: str | Path,
    query: str | None = None,
    package: str | None = None,
    image_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Extract structured content from a datasheet PDF: pin tables,
    absolute-maximum-ratings tables, and package/dimension tables where
    present. `query` (optional) is matched case-insensitively against
    extracted table/section text to filter which sections are returned,
    for a targeted look (e.g. query="VDD" to find just the supply-voltage
    rating) rather than dumping every table.

    `package` (optional, e.g. "SOT-23") adds a `pin_numbering` entry: the
    pin number -> name table for that package variant, only when a table
    with recognised Pin/Name headers sits directly under a heading naming
    that package. Pin diagrams are usually images, so otherwise the entry
    says `machine_extracted: false` with an explicit reason and, when
    `image_dir` is given, PNG crops of the candidate pages for a reviewer;
    a pin name or number is never inferred (issue #39).
    """
    pdf_path = Path(pdf_path)
    if not pdf_path.exists():
        return {"status": "incomplete", "reason": f"file not found: {pdf_path}"}

    try:
        pin_tables: list[dict] = []
        ratings_tables: list[dict] = []
        dimension_tables: list[dict] = []
        text_chars = 0

        with pdfplumber.open(pdf_path) as pdf:
            page_count = len(pdf.pages)
            for page_index, page in enumerate(pdf.pages):
                page_text = page.extract_text() or ""
                text_chars += len(page_text)

                for table in page.find_tables():
                    rows = table.extract()
                    if not rows or not any(any(cell for cell in row) for row in rows):
                        continue
                    header_context = _table_header_context(page_text, table)
                    entry = {"page": page_index + 1, "rows": rows}
                    if _PIN_TABLE_HEADER_RE.search(header_context):
                        pin_tables.append(entry)
                    if _RATINGS_HEADER_RE.search(header_context):
                        ratings_tables.append(entry)
                    if _DIMENSION_HEADER_RE.search(header_context):
                        dimension_tables.append(entry)

        if text_chars == 0:
            return {
                "status": "incomplete",
                "reason": "no extractable text (scanned/image-only PDF)",
                "page_count": page_count,
            }

        if query:
            q = query.lower()
            pin_tables = [t for t in pin_tables if _table_contains(t, q)]
            ratings_tables = [t for t in ratings_tables if _table_contains(t, q)]
            dimension_tables = [t for t in dimension_tables if _table_contains(t, q)]

        found_anything = bool(pin_tables or ratings_tables or dimension_tables)
        result: dict[str, Any] = {
            "status": "ok" if found_anything else "no_structured_tables_found",
            "page_count": page_count,
            "pin_tables": pin_tables,
            "absolute_max_ratings_tables": ratings_tables,
            "package_dimension_tables": dimension_tables,
        }
        if package is not None:
            result["pin_numbering"] = _package_pin_numbering(pdf_path, package, image_dir)
            failed = result["pin_numbering"].get("page_images_failed")
            if failed:
                # Never silent (issue 105): the tables stay, the status says the images are missing.
                result["status"] = "incomplete"
                result["refusal"] = "png_render_failed"
                result["reason"] = "png_render_failed: " + "; ".join(
                    f"page {f['page']}: {f['reason']}" for f in failed
                )
        return result
    except Exception as exc:  # noqa: BLE001 -- pdfplumber can raise on malformed PDFs; report, don't crash
        return {"status": "incomplete", "reason": f"extraction failed: {exc}"}


def _filename_from_url(url: str) -> str:
    # url is untrusted (third-party provider data) -- normalize backslashes
    # to forward slashes first so a Windows-style traversal sequence
    # ("..\\..\\evil.pdf") doesn't survive the split, then take only the
    # last path segment.
    name = url.rsplit("/", 1)[-1].split("?", 1)[0]
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = Path(name).name  # belt-and-suspenders: strip anything Path still considers a directory component
    if not name or name in {".", ".."}:
        name = "datasheet"
    if not name.lower().endswith(".pdf"):
        name = name + ".pdf"
    return name


def _table_header_context(page_text: str, table) -> str:
    """A small window of page text above the table's position, used to
    classify what kind of table this is (pin table vs. ratings vs.
    dimensions) by nearby heading text rather than by cell contents alone.
    """
    return page_text[:400]


def _table_contains(table_entry: dict, needle: str) -> bool:
    for row in table_entry["rows"]:
        for cell in row:
            if cell and needle in str(cell).lower():
                return True
    return False


_PIN_COL_RE = re.compile(r"^(pin(\s*(no\.?|number|#))?|no\.?|number|pad)$", re.IGNORECASE)
_NAME_COL_RE = re.compile(r"^(pin\s*)?(name|symbol|terminal)$", re.IGNORECASE)
_FUNC_COL_RE = re.compile(r"^(function|description|type|i/o)$", re.IGNORECASE)
_PIN_ID_RE = re.compile(r"^(\d{1,3}|[A-Z]{1,2}\d{1,2})$")
_MAX_IMAGE_PAGES = 4


# Page images are rendered in a child process (png_render.render_pdf_regions, issue 105):
# PDFium is not thread-safe and a native fault in it would end the server.
_IMAGE_DPI = 150


def _clean(cell: object) -> str:
    return " ".join(str(cell or "").split())


def _package_regex(package: str) -> re.Pattern[str]:
    parts = [re.escape(p) for p in re.split(r"[\s\-_]+", package.strip()) if p]
    body = r"[-\s_]?".join(parts)
    # "SOT-23" must not match the heading of "SOT-23-5" or "SOT-236"
    return re.compile(r"(?<![A-Za-z0-9])" + body + r"(?![A-Za-z0-9]|-\d)", re.IGNORECASE)


_HEADING_WORDS = frozenset(
    "package pin pins configuration configurations description descriptions assignment assignments "
    "function functions diagram table top view pinout definition definitions no".split()
)


def _heading_names_only(line: str, pkg_re: re.Pattern[str]) -> bool:
    """True when the heading line names the requested package and nothing else
    that matters: no second package, and only pin-table vocabulary around it
    ("Not for SOT-23 use:" and "SOT-23, SOT-89 pin configuration" are refused).
    """
    match = pkg_re.search(line)
    if match is None:
        return False
    rest = line[: match.start()] + " " + line[match.end() :]
    # the requested name must not be the tail of a longer package token ("23" in "SOT-23")
    before = line[: match.start()]
    if before and re.search(r"[A-Za-z]{2,}[-\s]?$", before):
        return False
    words = re.findall(r"[A-Za-z]+", rest)
    return all(w.lower() in _HEADING_WORDS for w in words)


def _parse_pin_rows(rows: list[list[Any]]) -> list[dict[str, str]] | None:
    """Pins from a table whose header names a pin column and a name column;
    None when the header is not recognised or any data row is not a clean
    single pin identifier with a name (no row is ever repaired or guessed).
    """
    if len(rows) < 2:
        return None
    header = [_clean(c) for c in rows[0]]
    pin_i = next((i for i, h in enumerate(header) if _PIN_COL_RE.match(h)), None)
    name_i = next((i for i, h in enumerate(header) if _NAME_COL_RE.match(h)), None)
    if pin_i is None or name_i is None or pin_i == name_i:
        return None
    func_i = next((i for i, h in enumerate(header) if _FUNC_COL_RE.match(h)), None)
    pins: list[dict[str, str]] = []
    for row in rows[1:]:
        cells = [_clean(c) for c in row]
        if not any(cells):
            continue
        if max(pin_i, name_i) >= len(cells):
            return None
        pin, name = cells[pin_i], cells[name_i]
        if not _PIN_ID_RE.match(pin) or not name:
            return None
        if not all(str(row[i] or "").isprintable() and "(cid:" not in str(row[i] or "") for i in (pin_i, name_i)):
            return None  # a newline or control character inside a pin or name cell
        entry = {"pin": pin, "name": name}
        if func_i is not None and func_i < len(cells):
            entry["function"] = cells[func_i]
        pins.append(entry)
    seen = [p["pin"] for p in pins]
    if not pins or len(set(seen)) != len(seen):
        return None
    if all(p.isdigit() for p in seen) and sorted(int(p) for p in seen) != list(range(1, len(seen) + 1)):
        return None  # a gap (or a table that does not start at 1) is a truncated or partial list
    return pins


def _large_images(page: Any) -> bool:
    """True when the embedded images together cover at least a quarter of the page;
    a small logo or icon must not make the crop hide the page's real pin drawing."""
    if not page.images:
        return False
    x0 = min(i["x0"] for i in page.images)
    x1 = max(i["x1"] for i in page.images)
    top = min(i["top"] for i in page.images)
    bottom = max(i["bottom"] for i in page.images)
    return (x1 - x0) * (bottom - top) >= 0.25 * page.width * page.height


# Deliberately wider than the parser's _PIN_ID_RE / _PIN_COL_RE: the parser must stay strict (a
# row it accepts becomes a pin), while this predicate only decides whether a later-page table
# looks like pin data, where a false positive costs a "may continue" and a false negative
# lets foreign pins hide behind a verified table. Cells are NFKC-normalised first, so full-width
# digits and letters read as ASCII.
_PIN_LIKE_ID_PART = r"[A-Z]{0,3}\d{1,5}[A-Z]?"
_PIN_LIKE_ID_RE = re.compile(
    rf"^(EP|{_PIN_LIKE_ID_PART}(?:[.,/\-]\s?{_PIN_LIKE_ID_PART})*\.?)$", re.IGNORECASE
)
_PIN_LIKE_HEADER_RE = re.compile(
    r"^(pins?(\s*(no\.?|number|#|name))?|pin\s*/\s*pad|no\.?|number|pad|terminals?)$", re.IGNORECASE
)
_LOOKAHEAD_PAGES = 3  # pages after the table that are searched for a pin-like table


def _is_id(cell: str) -> bool:
    return bool(_PIN_LIKE_ID_RE.match(cell) or _PIN_ID_RE.match(cell))


def _is_header(cell: str) -> bool:
    return bool(_PIN_LIKE_HEADER_RE.match(cell) or _PIN_COL_RE.match(cell))


def _table_is_pin_like(rows: list[list[Any]], rotated: bool = False) -> bool:
    """True when any row of a table has a pin-column header cell or starts with a pin-like
    identifier (the first non-blank cell, so a blank leading cell does not hide it), or when
    one column holds a pin-like identifier in at least two rows (the name-first, headerless
    shape). Every row is examined, so a header on row four is found.

    On a rotated page pdfplumber hands the grid back transposed, with rows and character order
    reversed (checked at 90, 180 and 270 degrees), so none of those shapes can be relied on:
    there any cell, or its reversal, that is a pin-like identifier or pin header counts."""
    grid = [[unicodedata.normalize("NFKC", _clean(c)) for c in row] for row in rows]
    if rotated:
        return any(_is_id(c) or _is_header(c) or _is_id(c[::-1]) or _is_header(c[::-1]) for row in grid for c in row if c)
    for cells in grid:
        if any(_is_header(c) for c in cells):
            return True
        first = next((c for c in cells if c), "")
        if first and _is_id(first):
            return True
    width = max((len(r) for r in grid), default=0)
    return any(sum(1 for r in grid if ci < len(r) and r[ci] and _is_id(r[ci])) >= 2 for ci in range(width))


def _may_continue(pdf: Any, page_index: int) -> bool:
    """True when ANY table on any of the next _LOOKAHEAD_PAGES pages is pin-like, whatever
    heading it sits under.

    Fail closed (issue #39, rounds 4 and 5; issue #46): no attempt is made to tell a
    continuation of the first table from the table of another package or part, because any
    such heading heuristic can fail open. Every pin-like table counts, not only the first one,
    every row of each is examined (see _table_is_pin_like), and a blank or figure page between
    two parts does not hide a following pin table. A table is pin-like when one of its rows has
    a pin-column header cell or starts with a pin-like identifier, or a column holds such
    identifiers in two rows. A rotated page is read with the looser rotated rule. The first
    table stands only when those pages have no table, only tables of empty cells, or only
    tables of other shapes.

    Known limits, not handled (issue #46): a pin table more than _LOOKAHEAD_PAGES pages after the
    first one is not seen; a pin table drawn as an image or as text without ruled cells is not
    seen (the same blindness as the main extraction); on a rotated page a table that
    pdfplumber does not find stays unseen. Landscape pages (wider than tall, no rotation flag)
    are read like portrait ones and are tested."""
    for nxt in range(page_index + 1, min(page_index + 1 + _LOOKAHEAD_PAGES, len(pdf.pages))):
        page = pdf.pages[nxt]
        rotated = bool(page.rotation % 360)
        for table in page.find_tables():
            rows = table.extract()
            if rows and _table_is_pin_like(rows, rotated):
                return True
    return False


def _write_png_without_replacing(out: Path, stem: str, data: bytes) -> Path:
    """Write the PNG as <stem>.png, or <stem>_2.png, <stem>_3.png ... when a file of another
    content already has the name: an existing file is never replaced (issue #46). A file with
    the same bytes is reused, so repeated calls leave no copies."""
    n = 1
    while True:
        dest = out / (f"{stem}.png" if n == 1 else f"{stem}_{n}.png")
        try:
            with dest.open("xb") as fh:
                fh.write(data)
            return dest
        except (FileExistsError, PermissionError, IsADirectoryError):
            if not dest.exists():
                raise  # a real permission problem, not a taken name
            if dest.is_file() and dest.read_bytes() == data:
                return dest
            n += 1


def _package_pin_numbering(pdf_path: Path, package: str, image_dir: str | Path | None) -> dict[str, Any]:
    """The pin table of one package variant, or an explicit not-extracted
    verdict plus page images. Only a table with a recognised Pin/Name header
    whose nearest line above names the package counts; anything else is
    reported as NOT machine-extracted so a gate refuses it (issue #39).
    """
    if not re.search(r"[A-Za-z0-9]", package or ""):
        return {
            "package": package,
            "machine_extracted": False,
            "pins": [],
            "page_images": [],
            "reason": "pin numbering NOT machine-extracted: the package name is blank or has no letters or digits",
        }
    pkg_re = _package_regex(package)
    candidates: list[tuple[int, list[dict[str, str]]]] = []
    continued = False
    mention_pages: list[int] = []
    with pdfplumber.open(pdf_path) as pdf:
        for page_index, page in enumerate(pdf.pages):
            page_text = page.extract_text() or ""
            if pkg_re.search(page_text):
                mention_pages.append(page_index + 1)
            for table in page.find_tables():
                pins = _parse_pin_rows(table.extract())
                if pins is None:
                    continue
                top = table.bbox[1]
                above = page.crop((0, 0, page.width, max(top, 1))).extract_text() or ""
                lines = [ln for ln in above.splitlines() if ln.strip()]
                # only the line directly above the table counts as its heading
                if lines and _heading_names_only(lines[-1], pkg_re):
                    candidates.append((page_index + 1, pins))
                    if _may_continue(pdf, page_index):
                        continued = True

        base: dict[str, Any] = {"package": package}
        distinct = {tuple(tuple(p.items()) for p in pins) for _, pins in candidates}
        if len(distinct) == 1 and not continued:
            page_no, pins = candidates[0]
            return {**base, "machine_extracted": True, "page": page_no, "pins": pins, "page_images": []}

        if continued:
            reason = (
                f"pin numbering for {package} is NOT machine-extracted: the table may continue on the "
                "next page (a pin-like table follows it; no attempt is made to tell a continuation from another package)"
            )
        elif len(distinct) > 1:
            reason = (
                f"pin numbering for {package} is NOT machine-extracted: "
                f"{len(distinct)} different pin tables sit under headings naming it"
            )
        elif mention_pages:
            reason = (
                f"pin numbering for {package} is NOT machine-extracted: the package is named on "
                f"page(s) {mention_pages} but no Pin/Name table sits directly under a heading naming it "
                "(pin diagrams are usually images)"
            )
        else:
            reason = f"pin numbering for {package} is NOT machine-extracted: no page text names the package"
        shown = mention_pages[:_MAX_IMAGE_PAGES] or [1]
        images: list[dict[str, Any]] = []
        if image_dir is not None:
            out = Path(image_dir)
            out.mkdir(parents=True, exist_ok=True)
            regions: list[tuple[int, tuple[float, float, float, float] | None]] = []
            crops: list[str] = []
            for page_no in shown:
                page = pdf.pages[page_no - 1]
                if _large_images(page):
                    bbox = (
                        max(min(i["x0"] for i in page.images), 0),
                        max(min(i["top"] for i in page.images), 0),
                        min(max(i["x1"] for i in page.images), page.width),
                        min(max(i["bottom"] for i in page.images), page.height),
                    )
                    regions.append((page_no, bbox))
                    crops.append("images")
                else:
                    regions.append((page_no, None))
                    crops.append("full_page")
            rendered = render_pdf_regions(pdf_path, regions, _IMAGE_DPI)
            failed_images: list[dict[str, Any]] = []
            for k, page_no in enumerate(shown):
                data = rendered.images[k]
                if data is None:
                    failed_images.append({"page": page_no, "reason": rendered.failures.get(k, "no image")})
                    continue
                dest = _write_png_without_replacing(out, f"{pdf_path.stem}_p{page_no}", data)
                images.append(
                    {
                        "page": page_no,
                        "path": str(dest),
                        "crop": crops[k],
                        "package_named_on_page": page_no in mention_pages,
                    }
                )
            if failed_images:
                base["page_images_failed"] = failed_images
        else:
            reason += "; pass image_dir to get rendered page images"
        return {**base, "machine_extracted": False, "pins": [], "reason": reason, "page_images": images}
