"""Local parts index: a read-only reader for a jlcparts-format SQLite cache (issue 199, decision ticket 53).

The index is the ``cache.sqlite3`` of the community project jlcparts (yaqwsx/jlcparts), downloaded locally
by the user; nothing is vendored and this module never touches the network. It is opened read-only and
immutable, never written, and every SQL value is a bound parameter (the only text put into SQL is a fixed
column list chosen by this module, never a caller's string).

Two layouts are read (primary-source check of the jlcparts code, docs/ARCHITECTURE.md "Known facts and gotchas",
"jlcparts cache format"), each behind its own small class, with the same answer for the same part:

* ``components`` (caches built before late 2026): tables ``components`` (lcsc INTEGER without the C, category_id, mfr,
  package, manufacturer_id, basic, preferred, description, datasheet, stock, price JSON text, last_update, extra
  JSON text, jlc_extra JSON text), ``categories`` (id, category, subcategory) and ``manufacturers`` (id, name).
  ``preferred``, ``extra`` and ``jlc_extra`` are optional (older caches lack some); a part without them is read as
  not preferred / no attributes.
* ``source-db-v2`` (``jlcparts/sourceDb.py``, named in the ``meta`` table): ``jlc_components`` holds a part whole,
  names included, with ``price`` as the text ``qFrom-qTo:price,...``, ``attributes`` as a flat JSON object and
  ``library_type`` ``base`` or ``expand``; ``lcsc_components`` holds the LCSC side of some parts. Only a row with
  ``present = 1`` is a part JLCPCB still lists; every other row is left out of every answer and counted.

The required columns are checked on open, and a file of any other layout is refused. The currency of ``price`` is
not recorded in either layout. The update times are unix seconds; one part can be months older than the newest.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path, PureWindowsPath
from typing import Any

from pydantic import ValidationError

from boardproof.sourcing.models import PartResult, PriceBreak

ENV_VAR = "BOARDPROOF_PARTS_INDEX"
STALE_AFTER_DAYS = 7
# The largest subcategory of the published file of 2026-12-22 (chip resistors) has 867,615 parts and cannot be narrowed
# further when its attributes are listed; reading it takes 7 to 10 s (docs/ARCHITECTURE.md, "jlcparts cache format").
MAX_CANDIDATES = 1_500_000
DEFAULT_LIMIT = 20
MAX_LIMIT = 40
CHARACTER_LIMIT = 25_000
PROVIDER_NAME = "jlcparts_index"

TIERS = ("basic", "preferred", "extended")
SORT_FIELDS = ("stock", "price", "lcsc")
SORT_ORDERS = ("asc", "desc")
ATTRIBUTE_OPS = ("eq", "ne", "lt", "le", "gt", "ge", "contains")
FILTER_NAMES = (
    "category", "subcategory", "attributes", "package", "manufacturer", "min_stock", "max_price",
    "price_quantity", "tiers", "text", "sort_by", "sort_order", "limit", "offset", "index_path",
)

HOW_TO_GET = (
    "Ask the user whether to download the jlcparts cache with refresh_parts_index (a dry run first: it names the size, "
    "which is large); its default place is then read without any setting. Or let them download it themselves (the "
    "jlcparts project publishes it as cache.zip with split parts cache.z01, cache.z02, ...; extract cache.sqlite3 with "
    "7-Zip) and point BOARDPROOF_PARTS_INDEX at the file, or pass index_path. Nothing is shipped with this server."
)
INDEX_NAME = "cache.sqlite3"
DEFAULT_PLACE = "default place"

_REQUIRED = {
    "components": ("lcsc", "category_id", "mfr", "package", "manufacturer_id", "basic", "description",
                   "datasheet", "stock", "price", "last_update"),
    "categories": ("id", "category", "subcategory"),
    "manufacturers": ("id", "name"),
}
V2_FORMAT = "source-db-v2"
_REQUIRED_V2 = {
    "meta": ("key", "value"),
    "jlc_components": ("lcsc", "fetched_at", "present", "category", "subcategory", "mfr", "package", "manufacturer",
                       "library_type", "preferred", "description", "datasheet", "stock", "price", "attributes"),
    "lcsc_components": ("lcsc", "manufacturer", "attributes"),
}


class IndexRefusal(Exception):
    """A refusal with a stable code; becomes ``{"ok": False, "status": "refused", "reason": code, ...}``."""

    def __init__(self, code: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra

    def as_result(self) -> dict:
        return {"ok": False, "status": "refused", "reason": self.code, "message": self.message, **self.extra}


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------- quantities with SI prefixes and units

_PREFIX = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "m": 1e-3, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9}
_OHM = chr(0x3A9)  # Greek capital omega
_UNITS = frozenset({_OHM, "F", "V", "A", "H", "W", "Hz", "s", "%"})
_NUMBER = re.compile(r"^\s*([+\-\u00b1]?)\s*((?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+\-]?\d+)?)\s*(.*?)\s*$")


def _normalise_suffix(rest: str) -> str:
    rest = re.sub(r"\s+", "", rest)
    rest = rest.replace(chr(0xB5), "u").replace(chr(0x3BC), "u").replace(chr(0x2126), _OHM)
    return re.sub(r"(?i)ohms?", _OHM, rest)


def parse_quantity(text: Any) -> tuple[float, str] | None:
    """``"10k<ohm>"`` -> ``(10000.0, "<ohm>")``, ``"100nF"`` -> ``(1e-07, "F")``, ``"+-1%"`` -> ``(1.0, "%")``.

    A bare number has unit ``""``. Anything else (``"X7R"``, ``"-55~125"``) is ``None``: not a quantity.
    A leading plus-minus sign is dropped (a tolerance is read as its size). A lone ``m`` or ``M`` is a prefix,
    ``m`` milli and ``M`` mega (SI is case sensitive); a lone unit letter (``F``, ``V``, ``A``, ``H``,
    ``W``) is a unit, never a prefix.
    """
    if isinstance(text, bool):
        return None
    if isinstance(text, (int, float)):
        number = _finite(text)
        return None if number is None else (number, "")
    if not isinstance(text, str):
        return None
    match = _NUMBER.match(text)
    if not match:
        return None
    sign, number, rest = match.groups()
    rest = _normalise_suffix(rest)
    if rest == "":
        multiplier, unit = 1.0, ""
    elif rest in _UNITS:
        multiplier, unit = 1.0, rest
    elif rest[0] in _PREFIX and (len(rest) == 1 or rest[1:] in _UNITS):
        multiplier, unit = _PREFIX[rest[0]], rest[1:]
    else:
        return None
    try:
        base = Decimal(number)
        if base != 0 and abs(base.adjusted()) > 300:
            return None
        exact = base * Decimal(repr(multiplier))
        value = float(exact)
    except (InvalidOperation, ValueError, OverflowError, ArithmeticError):
        return None
    if sign == "-":
        value = -value
    return (value, unit) if math.isfinite(value) else None


def _finite(value: Any) -> float | None:
    """``value`` as a finite float, or ``None`` (an int too large for a float, infinity and NaN included)."""
    try:
        number = float(value)
    except (OverflowError, ValueError, TypeError):
        return None
    return number if math.isfinite(number) else None


def _units_compatible(filter_unit: str, value_unit: str) -> bool:
    return filter_unit == "" or filter_unit == value_unit


def match_attribute(value: str, op: str, wanted: Any) -> bool:
    """Does one attribute value (text from the index) satisfy ``op wanted``? Numeric where both sides read as
    quantities with compatible units (a wanted value without unit accepts any unit), else text."""
    have_q = parse_quantity(value)
    want_q = parse_quantity(wanted)
    if op in ("lt", "le", "gt", "ge"):
        if have_q is None or want_q is None or not _units_compatible(want_q[1], have_q[1]):
            return False
        a, b = have_q[0], want_q[0]
        close = math.isclose(a, b, rel_tol=1e-9)
        if op == "lt":
            return a < b and not close
        if op == "gt":
            return a > b and not close
        if op == "le":
            return a < b or close
        return a > b or close
    if op == "contains":
        return str(wanted).strip().casefold() in value.casefold()
    if have_q is not None and want_q is not None:
        equal = _units_compatible(want_q[1], have_q[1]) and math.isclose(have_q[0], want_q[0], rel_tol=1e-9, abs_tol=0.0)
    else:
        equal = value.strip().casefold() == str(wanted).strip().casefold()
    return equal if op == "eq" else not equal


# ---------------------------------------------------------------- opening the index

def _network_by_text(given: str) -> bool:
    """UNC and NT device forms by their text, whatever mix of ``/`` and backslash the caller used.

    Windows treats forward and back slashes alike, so a path that starts with one of each is UNC too.
    """
    unified = given.replace("/", "\\")
    return unified.startswith("\\\\") or unified.startswith("\\??\\")


def _network_by_drive(given: str) -> bool:
    """The same by what pathlib calls the drive (a second, independent reading); no file-system call."""
    return PureWindowsPath(given).drive.startswith("\\\\") or Path(given).drive.startswith("\\\\")


def _is_network_path(given: str) -> bool:
    return _network_by_text(given) or _network_by_drive(given)


def default_target_dir() -> Path:
    """The platform's per-user data directory, ``boardproof/parts-index`` below it (never in a project): where
    ``refresh_parts_index`` puts the index unless told otherwise, and where the readers look last."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    elif os.uname().sysname == "Darwin":  # type: ignore[attr-defined]
        base = str(Path.home() / "Library" / "Application Support")
    else:
        base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "boardproof" / "parts-index"


def _default_index() -> Path | None:
    """The index file at the default place, ``None`` when the user has no home folder to look in."""
    try:
        return default_target_dir() / INDEX_NAME
    except RuntimeError:
        return None


def _path_source(index_path: str | None) -> str:
    """Which of the three settings names the index: the argument, then the variable, then the default place."""
    if index_path not in (None, ""):
        return "index_path"
    return ENV_VAR if os.environ.get(ENV_VAR) else DEFAULT_PLACE


def resolve_index_path(index_path: str | None) -> Path:
    source = _path_source(index_path)
    default = _default_index()
    given = str(index_path) if source == "index_path" else os.environ.get(ENV_VAR, "") if source == ENV_VAR else str(default or "")
    if given and _is_network_path(given):
        raise IndexRefusal(
            "index_path_refused",
            "A network (UNC) path is refused: the index must be a local file, and the server does not touch "
            "a network share on a caller's say-so. Copy the file to a local disk.",
            env_var=ENV_VAR,
        )
    if source == DEFAULT_PLACE and (default is None or not default.is_file()):
        looked = f"there is no file at the default place {given!r}" if given else "this system has no default place"
        raise IndexRefusal(
            "index_not_configured",
            f"There is no parts index: index_path is not given, {ENV_VAR} is not set and {looked}. {HOW_TO_GET}",
            how_to_get=HOW_TO_GET, env_var=ENV_VAR, default_path=given or None,
        )
    path = Path(given)
    if not path.is_file():
        other = ""
        if source == ENV_VAR and default is not None and not _is_network_path(str(default)) and default.is_file():
            other = f" An index does exist at the default place {str(default)!r}; it is read when {ENV_VAR} is not set."
        raise IndexRefusal(
            "index_not_found",
            f"The parts index file {given!r} (from {source}) does not exist (or is not a file).{other} {HOW_TO_GET}",
            how_to_get=HOW_TO_GET, env_var=ENV_VAR,
        )
    return path


def _missing(columns: dict[str, set], required: dict[str, tuple]) -> dict[str, list[str]]:
    missing = {t: [c for c in need if c not in columns[t]] for t, need in required.items()}
    return {t: cols for t, cols in missing.items() if cols}


def detect_layout(conn: sqlite3.Connection, name: str) -> Layout:
    """The layout of an opened index; refuses with ``index_schema_unsupported`` whatever is not one of the two."""
    columns = {table: {row[1] for row in conn.execute(f"PRAGMA table_info({table})")} for table in (*_REQUIRED, *_REQUIRED_V2)}
    v2 = bool(columns["jlc_components"])
    missing = _missing(columns, _REQUIRED_V2 if v2 else _REQUIRED)
    if missing:
        listed = "; ".join(f"{t}: {', '.join(c)}" for t, c in missing.items())
        raise IndexRefusal(
            "index_schema_unsupported",
            f"{name} does not have the tables and columns of a jlcparts cache layout this reader knows (components with "
            f"categories and manufacturers, or jlc_components with lcsc_components and meta); missing: {listed}",
            missing=missing,
        )
    if not v2:
        return _ComponentsLayout(columns["components"])
    row = conn.execute("SELECT value FROM meta WHERE key = 'format'").fetchone()
    if row is None or row[0] != V2_FORMAT:
        raise IndexRefusal(
            "index_schema_unsupported",
            f"{name} records the format {None if row is None else row[0]!r} in its meta table; this reader knows {V2_FORMAT!r} only.",
        )
    return _SourceDbV2Layout()


def open_index(index_path: str | None) -> tuple[sqlite3.Connection, Layout]:
    """Open the index read-only and immutable; returns ``(connection, layout)``. Never writes."""
    path = resolve_index_path(index_path)
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    conn = None
    key = _file_key(path)
    try:
        conn = sqlite3.connect(uri, uri=True)
        conn.execute("PRAGMA query_only = ON")
        conn.row_factory = sqlite3.Row
        layout = detect_layout(conn, path.name)
        if key == _file_key(path):  # else a refresh replaced the file meanwhile: which one was opened is not known
            layout.file_key = key
        return conn, layout
    except (sqlite3.Error, IndexRefusal) as exc:
        if conn is not None:
            conn.close()  # an open handle would keep the file locked on Windows
        if isinstance(exc, IndexRefusal):
            raise
        raise IndexRefusal("index_unreadable", f"{path.name} is not a readable SQLite database: {exc}") from exc


@dataclass(frozen=True)
class _Group:
    """One category row with its part count; ``key`` is what the layout's ``scope`` selects it by."""

    category: Any
    subcategory: Any
    key: Any
    parts: int

    @property
    def named(self) -> bool:
        return isinstance(self.category, str) and isinstance(self.subcategory, str)


@dataclass(frozen=True)
class _Summary:
    groups: tuple[_Group, ...]
    parts: int
    newest: Any
    oldest: Any
    withdrawn: int = 0


_SUMMARIES: dict[tuple, _Summary] = {}  # counting millions of parts takes about 1 s (10 s without an index): once per file


def _file_key(path: Path) -> tuple | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (str(path), stat.st_mtime_ns, stat.st_size, stat.st_ino)


def summarise(conn: sqlite3.Connection, layout: Layout) -> _Summary:
    """Categories, part counts and dates of the whole file, kept until the file changes (it is opened immutable). Not
    kept when ``open_index`` could not say which file it opened (``layout.file_key`` is ``None``)."""
    key = layout.file_key
    found = _SUMMARIES.get(key) if key is not None else None
    if found is None:
        found = layout.summary(conn)
        if key is None:
            return found
        if len(_SUMMARIES) >= 4:
            _SUMMARIES.clear()
        _SUMMARIES[key] = found
    return found


def _stamp(value: Any) -> datetime | None:
    """A unix time of the index as a date, ``None`` for zero, a negative number, text or anything out of range."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _date(value: Any) -> str | None:
    stamp = _stamp(value)
    return None if stamp is None else stamp.date().isoformat()


def index_info(summary: _Summary, layout: Layout, path: Path) -> dict:
    info: dict[str, Any] = {"file": path.name, "path": str(path), "layout": layout.name, "part_count": summary.parts,
                            "stale_after_days": STALE_AFTER_DAYS}
    if summary.withdrawn:
        info["withdrawn_parts"] = summary.withdrawn
        info["withdrawn_note"] = "Rows the index marks as no longer listed by JLCPCB; they are left out of every answer and count."
    stamp = _stamp(summary.newest)
    if stamp is None:
        info.update(index_date=None, oldest_part_date=None, index_age_days=None, index_stale=True,
                    date_note="The index records no update time for any part, so its age is unknown; treat it as old.")
        return info
    age_days = (_now() - stamp).total_seconds() / 86400
    info.update(
        index_date=stamp.date().isoformat(),
        oldest_part_date=_date(summary.oldest),
        index_age_days=round(age_days, 1),
        index_stale=age_days > STALE_AFTER_DAYS,
        date_note="index_date is the newest per-part update time in the file and oldest_part_date the oldest (null: not "
                  "recorded for every part); stock and price of one part are as old as its own data_date.",
    )
    if info["index_stale"]:
        info["stale_note"] = (
            f"The index is {round(age_days)} days old (more than {STALE_AFTER_DAYS}); stock and price may have "
            "changed. Download a newer cache before relying on them."
        )
    return info


# ---------------------------------------------------------------- reading parts

def _json(text: Any) -> Any:
    if not isinstance(text, str) or not text:
        return None
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def _attribute_dict(blob: Any) -> dict[str, str]:
    parsed = _json(blob)
    return _clean_attributes(parsed.get("attributes") if isinstance(parsed, dict) else None)


_NO_VALUE = frozenset({"", "-"})


def _clean_attributes(attrs: Any) -> dict[str, str]:
    """Name to trimmed text; an empty or ``-`` value, a null, a list and an object are no value."""
    if not isinstance(attrs, dict):
        return {}
    out: dict[str, str] = {}
    for name, value in attrs.items():  # runs for each of up to a million parts of one call
        if not isinstance(value, str):
            if value is None or isinstance(value, (dict, list)):
                continue
            value = str(value)
        text = value.strip()
        if text not in _NO_VALUE:
            out[name] = text
    return out


def merged_attributes(extra: Any, jlc_extra: Any) -> dict[str, str]:
    """Attribute name -> text from ``extra.attributes``, overlaid by ``jlc_extra.attributes`` (the jlcparts
    rule: the JLCPCB value wins; an empty or ``-`` value never overwrites). A part with neither: ``{}``."""
    attrs = _attribute_dict(extra)
    attrs.update(_attribute_dict(jlc_extra))
    return attrs


def merged_attributes_v2(lcsc: Any, jlc: Any) -> dict[str, str]:
    """The same rule for source-db-v2, where each side is a flat object of name and text.

    For a part without parameters the project stores LCSC's whole product record there instead (``number``, ``title``,
    ``prices`` and more; 11,877 of 76,304 rows in the file of 2026-12-22): that is no attribute data."""
    attrs = {}
    if lcsc:
        parsed = _json(lcsc)
        if not (isinstance(parsed, dict) and "number" in parsed and "title" in parsed):
            attrs = _clean_attributes(parsed)
    ours = _clean_attributes(_json(jlc))
    if not attrs:
        return ours
    attrs.update(ours)
    return attrs


def _tiers_of(price: Any) -> list[tuple[int, float]]:
    parsed = _json(price)
    tiers: list[tuple[int, float]] = []
    if isinstance(parsed, list):
        for entry in parsed:
            if isinstance(entry, dict):
                q, p = entry.get("qFrom"), entry.get("price")
                if isinstance(q, (int, float)) and not isinstance(q, bool) and isinstance(p, (int, float)) \
                        and not isinstance(p, bool):
                    q_ok, p_ok = _finite(q), _finite(p)
                    if q_ok is not None and p_ok is not None and q_ok > 0 and p_ok >= 0:
                        tiers.append((int(q_ok), p_ok))
    return sorted(tiers)


_PRICE_ENTRY = re.compile(r"([0-9]{1,15})-(?:[0-9]{1,15})?:([0-9.eE+\-]{1,40})")


def _price_text_tiers(price: Any) -> list[tuple[int, float]]:
    """The tiers of a source-db-v2 price text, ``qFrom-qTo:price`` joined by commas (the last qTo is empty). An entry
    that does not read makes the whole text unreadable: a dropped tier would give a wrong price without a word."""
    tiers: list[tuple[int, float]] = []
    for entry in price.split(",") if isinstance(price, str) else ():
        if not entry:
            continue
        match = _PRICE_ENTRY.fullmatch(entry)
        value = _finite(match.group(2)) if match else None
        if match is None or value is None or value < 0 or int(match.group(1)) < 1:
            return []
        tiers.append((int(match.group(1)), value))
    return sorted(tiers)


def unit_price(price: Any, quantity: int, read: Any = _tiers_of) -> float | None:
    """Unit price at ``quantity`` (the tier with the largest qFrom not above it; below the first tier, the
    first tier). ``None`` when the part has no readable price. ``read`` turns the index's price value into tiers."""
    tiers = read(price)
    if not tiers:
        return None
    chosen = tiers[0]
    for tier in tiers:
        if tier[0] <= quantity:
            chosen = tier
    return chosen[1]


def tier_name(basic: Any, preferred: Any) -> str | None:
    """jlcparts' own rule: preferred wins over basic; neither is Extended. ``None`` for a library type that is neither
    basic nor extended (``basic`` is null then): no tier is claimed."""
    if preferred:
        return "preferred"
    if basic is None:
        return None
    return "basic" if basic else "extended"


def _like(token: str) -> str:
    return "%" + token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


# The rows come in whatever order SQLite finds them; the Python sort below does not rely on it (a test reverses it).
_SCAN_ORDER = ""


class _ComponentsLayout:
    """The older layout: ``components`` with the names in ``categories`` and ``manufacturers``."""

    name = "components"
    file_key: tuple | None = None
    parts_from = " FROM components c"
    from_sql = (" FROM components c JOIN categories k ON k.id = c.category_id "
                "LEFT JOIN manufacturers m ON m.id = c.manufacturer_id")
    where: tuple[str, ...] = ()
    manufacturer = "m.name"
    basic = "c.basic"
    price_tiers = staticmethod(_tiers_of)
    attributes = staticmethod(merged_attributes)

    def __init__(self, columns: set) -> None:
        self.preferred = "c.preferred" if "preferred" in columns else "0"
        self.attribute_sql = tuple(f"c.{name}" if name in columns else "NULL" for name in ("extra", "jlc_extra"))
        self.scan_from = self.parts_from
        self.names_sql = "k.category AS category, k.subcategory AS subcategory, c.last_update AS updated"

    def summary(self, conn: sqlite3.Connection) -> _Summary:
        groups = tuple(_Group(r["category"], r["subcategory"], r["id"], r["parts"]) for r in conn.execute(
            "SELECT k.id AS id, k.category AS category, k.subcategory AS subcategory, COUNT(c.lcsc) AS parts "
            "FROM categories k LEFT JOIN components c ON c.category_id = k.id GROUP BY k.id"))
        row = conn.execute("SELECT COUNT(*) AS n, MAX(last_update) AS newest, MIN(last_update) AS oldest FROM components").fetchone()
        return _Summary(groups, row["n"], row["newest"], row["oldest"])

    def scope(self, groups: list[_Group]) -> tuple[str, list]:
        return f"c.category_id IN {_marks(groups)}", [g.key for g in groups]

    def packages_like(self, conn: sqlite3.Connection, pattern: str) -> list[str]:
        return [r[0] for r in conn.execute(
            "SELECT DISTINCT package FROM components WHERE package LIKE ? ESCAPE '\\' ORDER BY package LIMIT 10", [pattern])]

    def manufacturers_like(self, conn: sqlite3.Connection, pattern: str) -> list[str]:
        return [r[0] for r in conn.execute(
            "SELECT name FROM manufacturers WHERE name LIKE ? ESCAPE '\\' ORDER BY name LIMIT 10", [pattern])]


class _SourceDbV2Layout:
    """``source-db-v2``: one row per part with its names, the LCSC side of some parts beside it."""

    name = V2_FORMAT
    file_key: tuple | None = None
    from_sql = " FROM jlc_components c LEFT JOIN lcsc_components l ON l.lcsc = c.lcsc"
    scan_from = from_sql
    where = ("c.present = 1",)
    manufacturer = "CASE WHEN c.manufacturer != '' THEN c.manufacturer ELSE COALESCE(l.manufacturer, '') END"
    basic = "CASE c.library_type WHEN 'base' THEN 1 WHEN 'expand' THEN 0 END"
    preferred = "c.preferred"
    attribute_sql = ("l.attributes", "c.attributes")
    names_sql = "c.category AS category, c.subcategory AS subcategory, c.fetched_at AS updated"
    price_tiers = staticmethod(_price_text_tiers)
    attributes = staticmethod(merged_attributes_v2)

    def summary(self, conn: sqlite3.Connection) -> _Summary:
        rows = conn.execute(
            "SELECT category, subcategory, SUM(present IS 1) AS parts, SUM(present IS NOT 1) AS gone, "
            "MAX(CASE WHEN present = 1 THEN fetched_at END) AS newest, MIN(CASE WHEN present = 1 THEN fetched_at END) AS oldest "
            "FROM jlc_components GROUP BY category, subcategory").fetchall()
        listed = [r for r in rows if r["parts"]]
        stamps = [r[name] for r in listed for name in ("newest", "oldest")]
        readable = bool(stamps) and all(isinstance(s, int) for s in stamps)
        return _Summary(
            tuple(_Group(r["category"], r["subcategory"], (r["category"], r["subcategory"]), r["parts"]) for r in listed),
            sum(r["parts"] for r in listed), max(stamps) if readable else None, min(stamps) if readable else None,
            sum(r["gone"] for r in rows))

    def scope(self, groups: list[_Group]) -> tuple[str, list]:
        """Both name lists are INs, so that the search index of a refreshed copy serves them. The product of the two
        lists is the chosen groups: they are all subcategories of one category, or the spellings of one pair."""
        names = [list(dict.fromkeys(g.key[i] for g in groups)) for i in (0, 1)]
        return f"c.category IN {_marks(names[0])} AND c.subcategory IN {_marks(names[1])}", [*names[0], *names[1]]

    def packages_like(self, conn: sqlite3.Connection, pattern: str) -> list[str]:
        return [r[0] for r in conn.execute(
            "SELECT DISTINCT package FROM jlc_components WHERE present = 1 AND package LIKE ? ESCAPE '\\' ORDER BY package LIMIT 10",
            [pattern])]

    def manufacturers_like(self, conn: sqlite3.Connection, pattern: str) -> list[str]:
        return [r[0] for r in conn.execute(
            f"SELECT DISTINCT {self.manufacturer} AS name{self.from_sql} WHERE c.present = 1 AND name LIKE ? ESCAPE '\\' "
            "ORDER BY name LIMIT 10", [pattern])]


Layout = _ComponentsLayout | _SourceDbV2Layout


def _marks(values: Any) -> str:
    return "(" + ",".join("?" * len(values)) + ")"


def _where(layout: Layout, clauses: list[str]) -> str:
    every = [*layout.where, *clauses]
    return " WHERE " + " AND ".join(every) if every else ""


def _select_columns(layout: Layout) -> str:
    return (f"c.lcsc AS lcsc, c.mfr AS mfr, c.package AS package, {layout.basic} AS basic, {layout.preferred} AS preferred, "
            "c.description AS description, c.datasheet AS datasheet, c.stock AS stock, c.price AS price, "
            f"{layout.attribute_sql[0]} AS attrs_a, {layout.attribute_sql[1]} AS attrs_b, {layout.names_sql}, "
            f"{layout.manufacturer} AS manufacturer")


def _resolve_categories(summary: _Summary, category: str | None, subcategory: str | None) -> list[_Group] | None:
    if category in (None, ""):
        if subcategory not in (None, ""):
            raise IndexRefusal("category_required", "subcategory needs category as well (subcategory names repeat across categories).")
        return None
    rows = [g for g in summary.groups if g.named]
    in_category = [g for g in rows if g.category.casefold() == category.strip().casefold()]
    if not in_category:
        raise IndexRefusal(
            "unknown_category", f"category {category!r} is not in the index.",
            valid_categories=sorted({g.category for g in rows if g.category}),
        )
    if subcategory in (None, ""):
        return in_category
    chosen = [g for g in in_category if g.subcategory.casefold() == subcategory.strip().casefold()]
    if not chosen:
        raise IndexRefusal(
            "unknown_subcategory", f"subcategory {subcategory!r} is not in category {in_category[0].category!r}.",
            valid_subcategories=sorted({g.subcategory for g in in_category if g.subcategory}),
        )
    return chosen


def _subcategories(groups: list[_Group]) -> list[dict]:
    return [{"name": g.subcategory, "parts": g.parts} for g in sorted(groups, key=lambda g: g.subcategory)]


def _scan_attributes(conn: sqlite3.Connection, layout: Layout, groups: list[_Group]) -> Iterator[dict[str, str]]:
    """The attributes of every part of the chosen categories, one at a time (a list of a million would fill the memory)."""
    count = sum(g.parts for g in groups)
    if count > MAX_CANDIDATES:
        raise IndexRefusal(
            "too_many_candidates",
            f"{count} parts are in that scope (limit {MAX_CANDIDATES}); name one of the subcategories.", candidates=count,
            subcategories=_subcategories(groups),
        )
    clause, params = layout.scope(groups)
    cursor = conn.execute(f"SELECT {', '.join(layout.attribute_sql)}{layout.scan_from}{_where(layout, [clause])}", params)
    return (layout.attributes(row[0], row[1]) for row in cursor)


def _unit_of(values: list[str]) -> tuple[str | None, list[float], str | None]:
    """(unit or None, the numbers read, why the unit is None)."""
    parsed = [q for q in (parse_quantity(v) for v in values) if q is not None]
    units = {u for _, u in parsed}
    numbers = [n for n, _ in parsed]
    if not parsed:
        return None, numbers, "no value reads as a quantity (a number with an optional SI prefix and unit)"
    if len(units) > 1:
        return None, numbers, f"the numeric values carry different units: {sorted(u or '(none)' for u in units)}"
    unit = next(iter(units))
    if not unit:
        return None, numbers, "the numeric values have no unit"
    return unit, numbers, None


def _index_block(summary: _Summary, layout: Layout, path: Path, index_path: str | None) -> dict:
    return {**index_info(summary, layout, path), "path_source": _path_source(index_path)}


def _list_categories(result: dict, summary: _Summary) -> None:
    named = [g for g in summary.groups if g.named]
    by_name: dict[str, list[_Group]] = {}
    for group in named:
        by_name.setdefault(group.category, []).append(group)
    unnamed = by_name.pop("", [])
    result["categories"] = [{"category": name, "subcategories": len(groups), "parts": sum(g.parts for g in groups)}
                            for name, groups in sorted(by_name.items())]
    skipped = [g for g in summary.groups if not g.named]
    if skipped:
        result["skipped_categories"] = {
            "categories": len(skipped), "parts": sum(g.parts for g in skipped),
            "note": "Category rows whose name is not text cannot be listed or selected; their parts are in no list here.",
        }
    if unnamed:
        result["parts_without_category"] = {
            "parts": sum(g.parts for g in unnamed),
            "note": "These parts have no category name in the index; no category filter finds them, text, package or manufacturer does.",
        }
    result["next_step"] = "Call again with category (and subcategory) to list that scope's attribute names and values."


def list_filters(index_path: str | None, category: str | None = None, subcategory: str | None = None,
                 attributes: list[str] | None = None, max_values: int = 10) -> dict:
    if not isinstance(max_values, int) or isinstance(max_values, bool) or not 1 <= max_values <= 200:
        raise IndexRefusal("invalid_argument", "max_values must be an integer from 1 to 200.")
    if attributes is not None and (not isinstance(attributes, list) or not all(isinstance(a, str) for a in attributes)):
        raise IndexRefusal("invalid_argument", "attributes must be a list of attribute names.")
    conn, layout = open_index(index_path)
    try:
        path = resolve_index_path(index_path)
        summary = summarise(conn, layout)
        result: dict[str, Any] = {"ok": True, "status": "ok", "index": _index_block(summary, layout, path, index_path),
                                  "filter_names": list(FILTER_NAMES), "tiers": list(TIERS),
                                  "attribute_ops": list(ATTRIBUTE_OPS), "sort_fields": list(SORT_FIELDS)}
        groups = _resolve_categories(summary, category, subcategory)
        if groups is None:
            _list_categories(result, summary)
            return result
        result["category"] = groups[0].category
        result["subcategories"] = _subcategories(groups)
        counters: dict[str, Counter] = {}
        scanned = without = 0
        for attrs in _scan_attributes(conn, layout, groups):
            scanned += 1
            if not attrs:
                without += 1
            for name, value in attrs.items():
                counter = counters.get(name)
                if counter is None:
                    counter = counters[name] = Counter()
                counter[value] += 1
        result["parts_in_scope"] = scanned
        result["parts_without_attributes"] = without
        if attributes:
            unknown = [a for a in attributes if a not in counters]
            if unknown:
                raise IndexRefusal("unknown_attribute", f"attribute name(s) not in this scope: {unknown}.",
                                   unknown=unknown, valid_attributes=sorted(counters))
            names = list(attributes)
        else:
            names = sorted(counters, key=lambda n: (-sum(counters[n].values()), n))[:60]
            if len(counters) > 60:
                result["attribute_names_truncated"] = {"shown": 60, "total": len(counters),
                                                       "note": "Pass attributes=[names] for the others."}
        entries = []
        for name in names:
            counter = counters[name]
            unit, numbers, unit_note = _unit_of(list(counter))
            non_numeric = [v for v in counter if parse_quantity(v) is None]
            entry: dict[str, Any] = {
                "name": name, "parts_with_value": sum(counter.values()), "distinct_values": len(counter),
                "unit": unit, "numeric_values": len(counter) - len(non_numeric),
                "non_numeric_values": len(non_numeric), "non_numeric_parts": sum(counter[v] for v in non_numeric),
            }
            if unit_note:
                entry["unit_note"] = unit_note
            if numbers:
                entry["numeric_range"] = [min(numbers), max(numbers)]
                if non_numeric:
                    entry["range_note"] = "numeric_range is taken from the numeric values only; the non-numeric ones are not in it."
            entry["_all"] = counter.most_common()
            entries.append(entry)
        shown = max_values
        while True:
            out = []
            for entry in entries:
                item = {k: v for k, v in entry.items() if k != "_all"}
                item["values"] = [{"value": v, "count": c} for v, c in entry["_all"][:shown]]
                item["values_truncated"] = entry["distinct_values"] > shown
                out.append(item)
            result["attributes"] = out
            if len(json.dumps(result, ensure_ascii=False)) <= CHARACTER_LIMIT or shown <= 1:
                break
            shown = max(1, shown // 2)
        if shown < max_values:
            result["values_cut_to"] = shown
            result["note"] = "Values were cut to stay under the response budget; pass attributes=[names] for full lists."
        return result
    finally:
        conn.close()


def _not_a_usable_number(value: Any) -> bool:
    """True for a number (or a text that starts with one) that does not fit a float: 10**400, 1e9999999, a float inf or NaN.

    A text such as "inf" or "NaN" does not start with a number and stays a text value."""
    if isinstance(value, str):
        match = _NUMBER.match(value)
        if not match:
            return False  # text such as "inf" or "NaN" is only text
        try:
            return not math.isfinite(float(match.group(2)))
        except ValueError:
            return False
    return _finite(value) is None


def _validate_attribute_filters(raw: Any) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise IndexRefusal("invalid_filter", "attributes must be a list of {name, op, value} objects.")
    filters = []
    for entry in raw:
        if not isinstance(entry, dict) or set(entry) - {"name", "op", "value"} or "name" not in entry or "value" not in entry:
            raise IndexRefusal("invalid_filter", f"each attribute filter is {{name, op (optional), value}}; got {entry!r}.")
        op = entry.get("op", "eq")
        if op not in ATTRIBUTE_OPS:
            raise IndexRefusal("invalid_filter", f"op {op!r} is not valid.", valid_ops=list(ATTRIBUTE_OPS))
        value = entry["value"]
        if isinstance(value, bool) or not isinstance(value, (str, int, float)) or (isinstance(value, str) and not value.strip()):
            raise IndexRefusal("invalid_filter", f"value of attribute filter {entry['name']!r} must be a number or non-empty text.")
        if _not_a_usable_number(value):
            raise IndexRefusal("invalid_filter", f"value of attribute filter {entry['name']!r} is a number too large to compare "
                                                 "(or infinity or NaN).")
        if op in ("lt", "le", "gt", "ge") and parse_quantity(value) is None:
            raise IndexRefusal("invalid_filter", f"op {op!r} needs a number with an optional SI prefix and unit (10k, 100nF, 50V); got {value!r}.")
        filters.append({"name": str(entry["name"]), "op": op, "value": value})
    return filters


def _int_arg(name: str, value: Any, low: int, high: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < low or (high is not None and value > high):
        bound = f" from {low} to {high}" if high is not None else f" of at least {low}"
        raise IndexRefusal("invalid_argument", f"{name} must be an integer{bound}.")
    return value


def _refuse_too_many(count: int, groups: list[_Group] | None) -> None:
    if count > MAX_CANDIDATES:
        choose = {"subcategories": _subcategories(groups)} if groups is not None and len(groups) > 1 else {}
        raise IndexRefusal("too_many_candidates",
                           f"{count} parts pass the index-side filters (limit {MAX_CANDIDATES}); narrow category, "
                           "subcategory, package, manufacturer, min_stock, tiers or text.", candidates=count, **choose)


def filter_parts(
    index_path: str | None, *, category: str | None = None, subcategory: str | None = None,
    attributes: list[dict] | None = None, package: str | None = None, manufacturer: str | None = None,
    min_stock: int | None = None, max_price: float | None = None, price_quantity: int = 1,
    tiers: list[str] | None = None, text: str | None = None, sort_by: str = "stock",
    sort_order: str | None = None, limit: int = DEFAULT_LIMIT, offset: int = 0,
) -> dict:
    limit = _int_arg("limit", limit, 1, MAX_LIMIT)
    offset = _int_arg("offset", offset, 0)
    price_quantity = _int_arg("price_quantity", price_quantity, 1)
    if min_stock is not None:
        min_stock = _int_arg("min_stock", min_stock, 0)
    if max_price is not None and (isinstance(max_price, bool) or not isinstance(max_price, (int, float)) or max_price < 0
                                  or not math.isfinite(max_price)):
        raise IndexRefusal("invalid_argument", "max_price must be a number of at least 0.")
    if sort_by not in SORT_FIELDS:
        raise IndexRefusal("invalid_argument", f"sort_by {sort_by!r} is not valid.", valid_sort_fields=list(SORT_FIELDS))
    if sort_order is None:
        sort_order = "asc" if sort_by in ("price", "lcsc") else "desc"
    if sort_order not in SORT_ORDERS:
        raise IndexRefusal("invalid_argument", f"sort_order {sort_order!r} is not valid.", valid_sort_orders=list(SORT_ORDERS))
    if tiers is not None:
        bad = [t for t in tiers if t not in TIERS] if isinstance(tiers, list) else [tiers]
        if bad or not tiers:
            raise IndexRefusal("invalid_argument", f"tiers must be a non-empty list drawn from {list(TIERS)}.", valid_tiers=list(TIERS))
    attr_filters = _validate_attribute_filters(attributes)
    tokens = text.split() if isinstance(text, str) else []
    if text is not None and (not isinstance(text, str) or not tokens):
        raise IndexRefusal("invalid_argument", "text must be non-empty text.")
    if len(tokens) > 8:
        raise IndexRefusal("invalid_argument", "text takes at most 8 words.")
    for label, value in (("package", package), ("manufacturer", manufacturer)):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise IndexRefusal("invalid_argument", f"{label} must be non-empty text.")

    conn, layout = open_index(index_path)
    try:
        path = resolve_index_path(index_path)
        summary = summarise(conn, layout)
        info = _index_block(summary, layout, path, index_path)
        groups = _resolve_categories(summary, category, subcategory)
        if attr_filters and groups is None:
            raise IndexRefusal("category_required",
                               "attribute filters need category (attribute names differ per category; call list_part_filters first).")
        where, params = [], []
        if groups is not None:
            clause, params = layout.scope(groups)
            where.append(clause)
        if package is not None:
            where.append("lower(c.package) = lower(?)")
            params.append(package.strip())
        if manufacturer is not None:
            where.append(f"lower({layout.manufacturer}) = lower(?)")
            params.append(manufacturer.strip())
        if min_stock is not None:
            where.append("c.stock >= ?")
            params.append(min_stock)
        if tiers is not None:
            clauses = {"preferred": f"{layout.preferred} = 1", "basic": f"({layout.preferred} = 0 AND {layout.basic} = 1)",
                       "extended": f"({layout.preferred} = 0 AND {layout.basic} = 0)"}
            where.append("(" + " OR ".join(clauses[t] for t in dict.fromkeys(tiers)) + ")")
        for token in tokens:
            where.append(f"(c.mfr LIKE ? ESCAPE '\\' OR c.description LIKE ? ESCAPE '\\' OR {layout.manufacturer} LIKE ? ESCAPE '\\' "
                         "OR ('C' || c.lcsc) LIKE ? ESCAPE '\\')")
            params += [_like(token)] * 4
        where_sql = _where(layout, where)
        if len(where) == (groups is not None):  # nothing but the category narrows: the count is known without a read
            _refuse_too_many(sum(g.parts for g in groups) if groups is not None else summary.parts, groups)
        need_attrs = bool(attr_filters)
        attrs_a, attrs_b = layout.attribute_sql if need_attrs else ("NULL", "NULL")
        cursor = conn.execute(f"SELECT c.lcsc AS lcsc, c.stock AS stock, c.price AS price, {attrs_a} AS attrs_a, {attrs_b} AS attrs_b"
                              + layout.from_sql + where_sql + _SCAN_ORDER, params)
        seen: set[str] = set()
        verdicts: list[dict[str, bool]] = [{} for _ in attr_filters]  # values repeat a lot: each is compared once
        matches: list[tuple[Any, int]] = []
        excluded_no_price = 0
        skipped_unreadable = 0
        missing_attribute: Counter = Counter()
        for number, row in enumerate(cursor, 1):
            if number > MAX_CANDIDATES:
                count = conn.execute("SELECT COUNT(*)" + layout.from_sql + where_sql, params).fetchone()[0]
                _refuse_too_many(count, groups)
            stock = row["stock"]
            if stock is not None and (isinstance(stock, bool) or not isinstance(stock, int)):
                skipped_unreadable += 1
                continue
            price_now = unit_price(row["price"], price_quantity, layout.price_tiers) if (max_price is not None or sort_by == "price") else None
            if max_price is not None:
                if price_now is None:
                    excluded_no_price += 1
                    continue
                if price_now > max_price:
                    continue
            if need_attrs:
                attrs = layout.attributes(row["attrs_a"], row["attrs_b"])
                seen.update(attrs)
                ok = True
                for f, known in zip(attr_filters, verdicts, strict=True):
                    value = attrs.get(f["name"])
                    if value is None:
                        missing_attribute[f["name"]] += 1
                        ok = False
                        break
                    if value not in known:
                        known[value] = match_attribute(value, f["op"], f["value"])
                    if not known[value]:
                        ok = False
                        break
                if not ok:
                    continue
            if sort_by == "price":
                key = price_now
            elif sort_by == "stock":
                key = row["stock"]
            else:
                key = row["lcsc"]
            matches.append((key, row["lcsc"]))
        unseen = {f["name"] for f in attr_filters} - seen
        if unseen and groups is not None:
            # Not among the parts read: a name of this scope that the other filters left out, or a wrong name?
            for attrs in _scan_attributes(conn, layout, groups):
                seen.update(attrs)
            unknown = sorted(unseen - seen)
            if unknown:
                raise IndexRefusal("unknown_attribute", f"attribute name(s) not in this scope: {unknown}.",
                                   unknown=unknown, valid_attributes=sorted(seen))
        # Parts without a price sort last in either order; ties break by LCSC number ascending.
        has_key = [m for m in matches if m[0] is not None]
        no_key = sorted(m[1] for m in matches if m[0] is None)
        has_key.sort(key=lambda m: m[1])
        has_key.sort(key=lambda m: m[0], reverse=(sort_order == "desc"))
        ordered = [m[1] for m in has_key] + no_key
        total = len(ordered)
        page_ids = ordered[offset: offset + limit]
        items = _fetch_items(conn, layout, page_ids)
        result: dict[str, Any] = {
            "ok": True, "status": "ok" if items else "no_results", "index": info,
            "total_count": total, "count": len(items), "offset": offset, "limit": limit,
            "sort_by": sort_by, "sort_order": sort_order, "items": items,
        }
        end = offset + len(items)
        while len(json.dumps(result, ensure_ascii=False)) > CHARACTER_LIMIT and len(result["items"]) > 1:
            result["items"].pop()
            result["truncated"] = True
            end -= 1
        result["count"] = len(result["items"])
        result["has_more"] = end < total
        result["next_offset"] = end if end < total else None
        if result.get("truncated"):
            result["truncation_message"] = (f"Items were cut to stay under {CHARACTER_LIMIT} characters; "
                                            "continue at next_offset, or lower limit.")
        if skipped_unreadable:
            result["skipped_unreadable_rows"] = skipped_unreadable
        unreadable_items = sum(1 for i in items if "unreadable" in i)
        if unreadable_items:
            result["unreadable_rows"] = unreadable_items
        if excluded_no_price:
            result["excluded_without_price"] = excluded_no_price
        if missing_attribute:
            result["excluded_without_attribute"] = dict(missing_attribute)
        notes = ["Prices are the index's own price tiers; the currency is not recorded in the index (assumed USD)."]
        if any("part" in i and i["attributes"] is None for i in items):
            notes.append("Parts with attributes null have no parameter data in the index: attribute filters cannot match them.")
        result["notes"] = notes
        if not items and total == 0:
            result["hints"] = _value_hints(conn, layout, package, manufacturer)
        return result
    finally:
        conn.close()


def _value_hints(conn: sqlite3.Connection, layout: Layout, package: str | None, manufacturer: str | None) -> dict:
    hints: dict[str, Any] = {}
    if package:
        hints["packages_containing"] = layout.packages_like(conn, _like(package.strip()))
    if manufacturer:
        hints["manufacturers_containing"] = layout.manufacturers_like(conn, _like(manufacturer.strip()))
    return hints


def _fetch_items(conn: sqlite3.Connection, layout: Layout, lcsc_ids: list[int]) -> list[dict]:
    if not lcsc_ids:
        return []
    where_sql = _where(layout, [f"c.lcsc IN {_marks(lcsc_ids)}"])
    rows = {r["lcsc"]: r for r in conn.execute(f"SELECT {_select_columns(layout)}{layout.from_sql}{where_sql}", lcsc_ids)}
    items = []
    for lcsc in lcsc_ids:
        row = rows.get(lcsc)
        if row is None:
            continue
        tier = tier_name(row["basic"], row["preferred"])
        tiers = layout.price_tiers(row["price"])
        attrs = layout.attributes(row["attrs_a"], row["attrs_b"])
        try:
            part = PartResult(
                manufacturer=row["manufacturer"] or "", mpn=row["mfr"], provider=PROVIDER_NAME, source="scrape",
                distributor="LCSC", stock_qty=row["stock"],
                price_breaks=[PriceBreak(quantity=q, price_usd=p) for q, p in tiers],
                datasheet_url=row["datasheet"] or None, lcsc_id=f"C{lcsc}",
                jlcpcb_basic=None if tier is None else tier == "basic", jlcpcb_class=tier,
            )
        except (ValidationError, TypeError, ValueError) as exc:
            items.append({"lcsc_id": f"C{lcsc}", "unreadable": "this row of the index does not hold a readable part "
                                                              f"({type(exc).__name__}); it is listed so the page keeps its place"})
            continue
        item: dict[str, Any] = {
            "part": part.model_dump(mode="json"), "package": row["package"], "category": row["category"],
            "subcategory": row["subcategory"], "description": row["description"],
            "attributes": attrs or None, "data_date": _date(row["updated"]),
        }
        if not attrs:
            item["attributes_note"] = "No parameter data for this part in the index."
        items.append(item)
    return items
