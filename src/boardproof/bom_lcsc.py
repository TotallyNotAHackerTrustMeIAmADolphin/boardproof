"""check_bom_against_lcsc: one read-only call that checks the parts of a project against LCSC data (issue 123).

Per placed part (one line per reference; a multi-unit part is one line): the LCSC number as the
schematic holds it, the JLCPCB stage (Basic / Preferred Extended / Extended / unknown) from the vendored
local index, the stock where a registered provider supplies it, and whether the placed footprint fits the
package of the part.

Where the data comes from (measured, see the issue's Answer):

* **Stage and package: the local index only** (``sourcing/data/jlcpcb_basic_index.json``, 889 parts, no
  network). The package of a part is the library footprint the index records for it (``PCM_JLCPCB:C_0402``,
  ``PCM_JLCPCB:SOIC-8_L5.0-...``), reduced to a package token by ``package_token``. A part that is not in the
  index has NO package offline: its fit is ``unknown``, never a pass. No provider in this repository returns a
  package (``PartResult`` has no such field and the LCSC scrape is behind a bot wall), and the placed footprint
  name says nothing about the part, so it is not used as the part's package.
* **Stock: a provider, only when ``include_stock`` is true** (network, one search per distinct LCSC number, at
  most ``max_stock_lookups``). Without it, or when no provider answers, stock is ``unknown`` with the reason;
  it is never guessed and never zero by default.
* **Placed footprint**: the Footprint property of the schematic symbol, or, when ``pcb_path`` is given, the
  footprint of the same reference on the board (read from the raw ``(footprint "<lib_id>" ...)`` token).

Fit rule: both sides must reduce to a known package token (an imperial passive size such as 0402 for R, C, L,
D, LED and FB footprints, or a family with its pin count such as SOIC-8, SOT-23-5, SMA); equal tokens are
``match``, different tokens are ``mismatch`` and an ERROR line, anything else is ``unknown`` with the reason.
Name and link fields (issue 548): a symbol copied from another part keeps that part's number and Datasheet.
``NAME_RULES_NOTE`` states what is compared; the manufacturer part number of the LCSC number comes from the
local index, else (``include_stock`` only) from a provider result for that number.

The check reports. It does not say that a BOM can be built.
"""

from __future__ import annotations

import math
import re
import unicodedata
from typing import Any
from urllib.parse import urlsplit

from boardproof import field_check, sheet_authoring, sheet_tree, value_compare
from boardproof.sheet_authoring import SheetAuthoringError
from boardproof.sourcing import jlcpcb_basic as jlc

LCSC_RE = re.compile(r"^C[0-9]+$")
DEFAULT_MAX_STOCK_LOOKUPS = 50
HARD_MAX_STOCK_LOOKUPS = 200
_STOP_AFTER_FAILURES = 3

TIER_LABELS = {"basic": "Basic", "preferred": "Preferred Extended", "extended": "Extended", None: "unknown"}

_SIZES = "01005|0201|0402|0603|0805|1008|1206|1210|1812|2010|2512"
_PASSIVE = re.compile(rf"^(?:R|C|L|D|LED|FB|F|Fuse|CP|NTC|RV)_(?:SMD_)?({_SIZES})(?![0-9A-Za-z])", re.IGNORECASE)
_SO = re.compile(r"^(SOIC|SSOP|TSSOP|MSOP|SOP)-(\d+)([^_]*)(?:_(.*))?$", re.IGNORECASE)
_WIDTH_INDEX = re.compile(r"(?:^|[-_])W(\d+(?:\.\d+)?)(?![0-9])")
_STANDARD_WIDTHS = (3.0, 4.4, 5.3, 6.1)
_PITCH = re.compile(r"(?:^|[-_])P(\d+(?:\.\d+)?)(?:mm)?(?![0-9])")
_WIDTH_KICAD = re.compile(r"^(\d+(?:\.\d+)?)x\d+(?:\.\d+)?mm")
_SOT23 = re.compile(r"^SOT-23(?:-(\d+)L?)?(?![0-9A-Za-z])", re.IGNORECASE)
_SOT = re.compile(r"^SOT-(323|223|89)(?:-(\d+)L?)?(?![0-9A-Za-z])", re.IGNORECASE)
_SOT363 = re.compile(r"^SOT-363(?![0-9A-Za-z])", re.IGNORECASE)
_SOD = re.compile(r"^SOD-(123|323|523)(?:FL|F)?(?![0-9A-Za-z])", re.IGNORECASE)
_SM = re.compile(r"^(SMA|SMB|SMC)(?![0-9A-Za-z-])|^DO-214(AC|AA|AB)(?![0-9A-Za-z])", re.IGNORECASE)
_DO214 = {"AC": "SMA", "AA": "SMB", "AB": "SMC"}

PACKAGE_RULES_NOTE = (
    "What is compared: a package family with its pin count, or an imperial passive size. Recognised: imperial passive "
    "sizes (01005 to 2512) on R, C, L, D, LED, FB and fuse footprints; SOIC and SOP as one family (narrow 3.9 mm body "
    "only) with a pin count and pitch; SSOP, TSSOP and MSOP with a pin count, body width and pitch; SOT-23 (3 pins when unnumbered), "
    "SOT-323, SOT-363, SOT-223, SOT-89, SOD-123, SOD-323, SOD-523 (the F and FL forms count as the plain one); SMA, "
    "SMB and SMC (DO-214AC, AA and AB) on diode footprints only. Width variants (W suffix, wide bodies), exposed-pad "
    "variants (-nEP), universal footprints for two diode sizes and connector packages such as an SMA coax connector are not compared: their fit is unknown. "
    "SSOP, TSSOP and MSOP are compared only for the body widths 3.0, 4.4, 5.3 and 6.1 mm (within 0.03) and only inside one family: "
    "the same pin count in two of the three families is unknown. Any other package is also unknown, never a match. "
    "Fit compares package size and family only: it does not tell R, C, L, D and LED apart (a resistor part on an LED_0603 footprint is a match)."
)


# Issue 548. The alias group of field_check plus the names a copied symbol of another origin uses; "Part" is a generic
# name (a library may put "R" in it), so a clearly generic value is not judged.
MPN_FIELDS = (*field_check.MPN_ALIASES, "Part")
_GENERIC_MPN_FIELDS = ("part",)
_NO_VALUE = ("", "~", "-", "n/a", "na", "tbd")
# A number with a unit or prefix (10uF, 2.54mm, 1%), a value with the prefix inside it (4k7, 4k75) or a dielectric.
_UNIT_VALUE = re.compile(
    r"\d+(?:\.\d+)?(?:(?:meg|[pnuµμmkg])(?:ohm|hz|[fhwrvaωΩ])?|ohm|ppm|hz|mm|[fhrvawωΩ]|%)"
    r"|\d[pnuµμmr]\d|\d[kr]\d\d?|\d{2,3}[pnuµμkr]\d|x[5678][rst]|c0g|np0|y5v", re.IGNORECASE)
_BARE_NUMBER = re.compile(r"\d{1,4}(?:\.\d+)?")
_GENERIC_SYMBOL = re.compile(r"(?:Conn|R|C|L|D|Q|SW|LED|TestPoint|MountingHole|Screw_Terminal|Jumper|Crystal|Fuse)(?:_[A-Za-z0-9+.]+)+")
_PACKAGE_PREFIX = re.compile(
    r"(?:R|C|L|CAP|RES|IND|LED|CONN|SOT|SOD|SOIC|SOP|QFN|DFN|QFP|LQFP|TSSOP|SSOP|MSOP|TO|DIP|HC|SMD|SMA|SMB|SMC|USB|HDR|XTAL)-?\d", re.IGNORECASE)
_LINK_NUMBER = re.compile(r"(?:^|[/_])(C[1-9][0-9]*)(?:\.(?:pdf|html?))?/?$", re.IGNORECASE)
_LINK_QUERY_NUMBER = re.compile(r"(?:^|&)productCode=(C[1-9][0-9]*)(?:&|$)", re.IGNORECASE)

# Issue 706: footprint names whose package is certain. The whole name must read as family, imperial size, metric size, hand-solder
# ending; the sizes are those of KiCad's own SMD libraries (imperial code -> metric code, whose first half is the length in 0.1 mm).
_CHIP_METRIC = {
    "01005": "0402", "0201": "0603", "0402": "1005", "0603": "1608", "0805": "2012", "1008": "2520", "1206": "3216", "1210": "3225",
    "1806": "4516", "1808": "4520", "1812": "4532", "2010": "5025", "2220": "5750", "2512": "6332",
}
_CHIP = re.compile(
    r"(R|C|L|D|LED|FB|Fuse)_?(\d{4,5})(?:_(\d{4})Metric)?((?:_Pad\d+(?:\.\d+)?x\d+(?:\.\d+)?mm)?_HandSolder(?:ing)?)?", re.ASCII)
_BOTH_SYSTEMS = ("0201", "0402", "0603")  # each is also the metric code of a smaller package (008004, 01005, 0201)
_PITCH_PER_LENGTH = (0.8, 1.4)  # pad distance over body length: 0.86 to 1.36 in KiCad's libraries from 0201 up (01005 to 1.7: stays in doubt)


def _chip_package(name: str, pads: list[Any] | None) -> tuple[tuple[str, str] | None, bool, str]:
    """((family, imperial size), hand-solder variant, why it is not certain) of a footprint name without its library.

    ``pads``: the pads of the footprint on the board (raw geometry), None when the name comes from the schematic."""
    found = _CHIP.fullmatch(name)
    if found is None or found[2] not in _CHIP_METRIC or found[3] not in (None, _CHIP_METRIC[found[2]]):
        return None, False, f"{name} does not state one package size"
    family, size, metric, hand = found.groups()
    if pads is not None:
        copper = [p for p in pads if not p.layers or any(n.endswith(".Cu") for n in p.layers)]
        if len(copper) != 2 or any(p.kind != "smd" for p in copper):
            return None, False, f"{name} does not have exactly two SMD pads on the board"
    if metric is None and pads is None:
        if size in _BOTH_SYSTEMS:
            return None, False, f"{size} in {name} is an imperial and a metric code, and no board footprint shows the size"
    elif metric is None:
        pitch = math.dist(copper[0].at_mm, copper[1].at_mm)
        low, high = (f * int(_CHIP_METRIC[size][:2]) / 10 for f in _PITCH_PER_LENGTH)
        if not low <= pitch <= high:
            return None, False, f"the pads of {name} are {pitch:.2f} mm apart, imperial {size} has {low:.2f} to {high:.2f} mm"
    return (family, size), hand is not None, ""


def _two_names_finding(number: str, placed: list[tuple[str, list[Any] | None, str]], one_value: bool | None = None) -> dict[str, str] | None:
    """The finding for one LCSC number on these placed footprints (name, pads, the part's value), None when all have one name.

    ``one_value``: whether the parts are proven to have one value; None compares the value texts alone, without references."""
    names = sorted({name for name, _, _ in placed})
    if len(names) < 2:
        return None
    read = [(name, *_chip_package(name, pads)) for name, pads, _ in placed]
    text = f"{number} is placed on {len(names)} different footprints: {names}"
    packages = {package for _, package, _, _ in read}
    if one_value is None:
        one_value = not any(value_compare.unlike((str(i), value) for i, (*_, value) in enumerate(placed)).values())
    if len(packages) == 1 and None not in packages and one_value:
        family, size = read[0][1]
        hand = sorted({name for name, _, variant, _ in read if variant})
        return {"severity": "warning", "code": "lcsc_same_package_two_names",
                "message": f"{text}; they are the same package ({family}, imperial {size}) under different names"
                           + (f"; hand-solder variant with larger pads: {hand}" if hand else "")}
    doubts = sorted({why for *_, why in read if why})
    if not one_value:
        doubts.append(f"the parts are not shown to have one value: {sorted({value for *_, value in placed})}")
    return {"severity": "error", "code": "lcsc_on_different_footprints", "message": text + (f" ({'; '.join(doubts)})" if doubts else "")}


VALUE_RULES_NOTE = (
    "All checked parts with one LCSC number are compared by their Value, whatever their footprint. Different values are an ERROR "
    "(lcsc_on_different_values). Two texts are one value only when they read to the same number and unit with the same ratings beside it "
    "(100nF, 0.1uF and, on a reference C<n>, 100n; 4k7 and 4.7k on R<n>), or when they are the same text with a digit and without a text "
    "variable on the same kind of reference (R<n>, C<n>, L<n>, any other). m is milli and M mega. What is proven neither equal nor different is a warning (lcsc_values_not_compared) and not a pass: "
    "for example an empty value or one without a digit, two part names, a form of writing that is not known (100u16), a rating that only one part states or that differs (100nF 16V, 100nF 50V), "
    "a bare 100 against 100R on a resistor (100 is also the code for 10 ohm), a unit nothing states."
)


def _value_findings(parts: dict[str, set[tuple[str, str]]]) -> tuple[list[dict[str, Any]], set[str]]:
    """(findings, numbers whose parts all have one value) for LCSC number -> (reference, Value) of the parts that carry it."""
    findings: list[dict[str, Any]] = []
    proven: set[str] = set()
    for number, rows in sorted(parts.items()):
        unlike = value_compare.unlike(rows)
        if not any(unlike.values()):
            proven.add(number)
        for verdict, severity, code, text in (
            (value_compare.DIFFERENT, "error", "lcsc_on_different_values", "is on parts with different values"),
            (value_compare.UNPROVEN, "warning", "lcsc_values_not_compared",
             "is on parts whose values are not checked, because the texts prove neither one value nor different ones"),
        ):
            if found := unlike[verdict]:
                findings.append({"lcsc": number, "parts": [{"reference": ref, "value": value} for ref, value in found],
                                 "severity": severity, "code": code, "message": f"{number} {text}: {value_compare.named(found)}"})
    return findings, proven


NAME_RULES_NOTE = (
    "Part number fields (MPN, Mfr. Part #, Manufacturer_Part_Number, Manufacturer Part Number, Part; names in any case) are "
    "compared with the manufacturer part number of the line's LCSC number: from the local index, else, only with include_stock=true, "
    "from a provider result for that number. Case, spaces, dash variants and remarks in parentheses are ignored. "
    "An ERROR (part_name_mismatch) needs proof that the field names another part: it is the part number of another index entry, "
    "or it has the strict form of a part number (one token of 8 or more characters, at least two letters and three digits in four "
    "or more groups, not a value, package or description) and is not a shortened or extended form of the catalogue's. "
    "Everything else that differs, and a catalogue name that is a description, is unknown (info part_name_unknown), never ok, as is "
    "a name when no catalogue part number is available. Only a Part value of a clearly generic kind (no digit, a plain component "
    "value, a package name, a generic symbol name such as Conn_01x02) or a name field holding the line's own LCSC number is "
    "not_judged. A lcsc.com Datasheet link whose C-number is not the line's is a warning (datasheet_lcsc_mismatch). With "
    "pcb_path, two LCSC fields or two part number fields of one board footprint that differ are a warning (board_alias_fields_disagree); "
    "there a Part value counts only when it is an index part number or has the strict form."
)


def _norm_name(value: str) -> str:
    """A part number without its formatting: case, spaces, dash variants and remarks in parentheses."""
    text = unicodedata.normalize("NFKC", value).casefold()
    text = re.sub(r"[\u2010-\u2015\u2212]", "-", text)
    bare = re.sub(r"\([^()]*\)", "", text)
    return "".join((bare if bare.strip() else text).split())


def _plain_part_number(value: str) -> bool:
    """False for a catalogue name that is a description ("Connector, USB-TYPE-C-16P"): a difference from it proves nothing."""
    bare = re.sub(r"\([^()]*\)", "", unicodedata.normalize("NFKC", value))
    return bare.isascii() and not re.search(r",\s", bare)


def _is_unit_value(token: str) -> bool:
    return _UNIT_VALUE.fullmatch(token) is not None


def _is_generic(value: str) -> bool:
    """A value of the generic field Part that names a kind, a component value or a package, never a part."""
    text = value.strip()
    if not any(c.isdigit() for c in text) or package_token(text) is not None or _GENERIC_SYMBOL.fullmatch(text):
        return True
    tokens = [t for t in re.split(r"[\s/,;@()±+\-]+", text) if t]
    if not all(_is_unit_value(t) or _BARE_NUMBER.fullmatch(t) for t in tokens):
        return False
    return len(tokens) == 1 or any(_is_unit_value(t) for t in tokens)  # 22-23-2021 is no value


def _is_strict_part_number(value: str) -> bool:
    """The form that can only be a part number: what may prove a different part without the index knowing it."""
    text = re.sub(r"\([^()]*\)", "", unicodedata.normalize("NFKC", value)).strip()
    if len(text) < 8 or not re.fullmatch(r"[A-Za-z0-9\-/#+,]+", text):
        return False
    if sum(c.isalpha() for c in text) < 2 or sum(c.isdigit() for c in text) < 3 or len(re.findall(r"[A-Za-z]+|\d+", text)) < 4:
        return False
    if re.search(r"[A-Z][a-z]{2}|[a-z]{4}|(?<![A-Za-z0-9])\d+[xX]\d", text) or _PACKAGE_PREFIX.match(text) or package_token(text) is not None:
        return False
    return not any(_is_unit_value(t) for t in re.split(r"[-/,+#]", text))


def _index_names(index: Any) -> set[str]:
    """Every plain part number of the index, normalised."""
    return {_norm_name(m) for p in (index.parts if index is not None else []) if (m := (p.get("mpn") or "").strip()) and _plain_part_number(m)}


def _field_values(units: list[dict[str, str]], names: tuple[str, ...]) -> list[tuple[str, str]]:
    """(field, value) of every unit for the fields named in ``names`` in any case, each pair once, without placeholders."""
    wanted = [n.lower() for n in names]
    pairs = [(wanted.index(p.lower()), p, v.strip()) for props in units for p, v in props.items()
             if p.lower() in wanted and v.strip().lower() not in _NO_VALUE]
    return list(dict.fromkeys((p, v) for _, p, v in sorted(pairs)))


def _lookup_gap(stock: dict[str, Any]) -> str:
    """Why the live lookup of one number named no part, from its stock entry."""
    reason = stock.get("reason", "")
    if stock.get("status") == "not_queried" or reason.startswith(("every provider failed", "no sourcing provider")):
        return reason
    return "the providers answered no part number" + (" (some providers failed)" if stock.get("provider_errors") else "")


def _catalogue_name(number: str, entry: dict | None, live: list[tuple[str, str]], include_stock: bool,
                    stock: dict[str, Any]) -> tuple[str | None, str | None, str]:
    """(part number, source, why there is none) for an LCSC number."""
    if entry and (entry.get("mpn") or "").strip():
        return entry["mpn"].strip(), "local_index", ""
    found = [(m.strip(), source) for m, source in live
             if m.strip().lower() not in _NO_VALUE and m.strip().upper() != number.upper()]
    if len({_norm_name(m) for m, _ in found}) == 1:
        return found[0][0], found[0][1], ""
    if found:
        return None, None, f"{number} is not in the local index and the providers name different parts: {sorted({m for m, _ in found})}"
    if not include_stock:
        return None, None, f"{number} is not in the local index; call with include_stock=true for a live lookup"
    return None, None, f"{number} is not in the local index and the live lookup gave no part number: {_lookup_gap(stock)}"


def _name_check(units: list[dict[str, str]], number: str | None, catalogue: tuple[str | None, str | None, str],
                known: set[str]) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Compare the part number fields of a symbol with the catalogue's part number of its LCSC number."""
    mpn, source, why = catalogue
    want = _norm_name(mpn) if mpn else None
    pairs = _field_values(units, MPN_FIELDS)
    same: list[tuple[str, str]] = []
    generic: list[tuple[str, str]] = []
    judged: list[tuple[str, str]] = []
    for field, value in pairs:
        if _norm_name(value) == want:
            same.append((field, value))
        elif (number and value.upper() == number.upper()) or (  # the LCSC number written into a name field claims no other part
                field.lower() in _GENERIC_MPN_FIELDS and _norm_name(value) not in known and _is_generic(value)):
            generic.append((field, value))
        else:
            judged.append((field, value))

    def named(rows: list[tuple[str, str]]) -> str:
        return ", ".join(f"{f}={v}" for f, v in rows)

    fields: dict[str, str] = {}
    for field, value in pairs:
        fields[field] = f"{fields[field]} | {value}" if field in fields else value
    check: dict[str, Any] = {"status": "no_name_field", "fields": fields, "catalogue_mpn": mpn, "catalogue_source": source}
    findings: list[dict[str, str]] = []

    def unknown(reason: str) -> None:
        check.setdefault("reason", reason)
        findings.append({"severity": "info", "code": "part_name_unknown", "message": reason})

    wrong: list[tuple[str, str]] = []
    unproven: list[tuple[str, str]] = []
    if not number:
        if judged or same:
            check["reason"] = "no usable LCSC number on this line, so the part number fields cannot be checked"
            judged = judged or same
            check["status"] = "unknown"
    elif mpn is None:
        if judged:
            unknown(f"{named(judged)} not checked: {why}")
            check["status"] = "unknown"
    else:
        for row in judged:
            value = _norm_name(row[1])
            proven = _plain_part_number(mpn) and (value in known or (
                _is_strict_part_number(row[1]) and want not in value and not want.startswith(value)))
            (wrong if proven else unproven).append(row)
        if wrong:
            findings.append({"severity": "error", "code": "part_name_mismatch",
                             "message": f"{named(wrong)} differs from {mpn!r}, the part behind {number} ({source}); a buy by name may get the wrong part"})
        if unproven:
            unknown(f"{named(unproven)} is not proven to be the same part as {mpn!r}, the part behind {number} ({source}), "
                    "nor a different one")
        if wrong or unproven:
            check["status"] = "mismatch" if wrong else "unknown"
        elif same:
            check["status"] = "match"
    if check["status"] == "no_name_field" and generic:
        check.update(status="not_judged", reason=f"{named(generic)} names no part")
    return check, findings


def _link_number(url: str) -> str | None:
    """The C-number a lcsc.com link names, or None (another site, or a link without one)."""
    text = url.strip()
    if "://" not in text:
        text = "//" + text
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    if host != "lcsc.com" and not host.endswith(".lcsc.com"):
        return None
    found = _LINK_NUMBER.search(parts.path) or _LINK_QUERY_NUMBER.search(parts.query)
    return found.group(1).upper() if found else None


def _datasheet_findings(units: list[dict[str, str]], number: str) -> list[dict[str, str]]:
    out = []
    for field, url in _field_values(units, ("Datasheet",)):
        other = _link_number(url)
        if other and other != number.upper():
            out.append({"severity": "warning", "code": "datasheet_lcsc_mismatch",
                        "message": f"the {field} link names {other}, the line's LCSC number is {number}: {url}"})
    return out


def _board_alias_findings(footprints: list[dict[str, str]], known: set[str], number: str | None) -> list[dict[str, str]]:
    """Two LCSC fields, or two part number fields, of one board footprint with different values."""
    out = []
    for props in footprints:
        lcsc = [(f, v) for f, v in _field_values([props], LCSC_FIELDS) if f.lower() not in _GENERIC_FIELDS or LCSC_RE.match(v)]
        own = {v.upper() for _, v in lcsc} | ({number.upper()} if number else set())
        names = [(f, v) for f, v in _field_values([props], MPN_FIELDS)
                 if v.upper() not in own
                 and (f.lower() not in _GENERIC_MPN_FIELDS or _norm_name(v) in known or _is_strict_part_number(v))]
        for rows, norm in ((lcsc, str.upper), (names, _norm_name)):
            if len({norm(v) for _, v in rows}) > 1:
                out.append({"severity": "warning", "code": "board_alias_fields_disagree",
                            "message": f"the board footprint carries different values: {[f'{f}={v}' for f, v in rows]}"})
    return out


def _body_width(rest: str | None) -> float | None:
    if not rest:
        return None
    if m := _WIDTH_INDEX.search(rest):
        return float(m.group(1))
    if m := _WIDTH_KICAD.match(rest):
        return float(m.group(1))
    return None


def package_token(name: Any) -> str | None:
    """The package token of a footprint name (library prefix ignored), or None when it is not one of the recognised packages."""
    if not isinstance(name, str):
        return None
    bare = name.rpartition(":")[2].strip()
    if not bare:
        return None
    if m := _PASSIVE.match(bare):
        return m.group(1)
    diode = bare[:2].upper() == "D_"
    rest = bare[2:] if bare[:2].upper() in ("D_", "Q_") else bare
    if m := _SO.match(rest):
        family, pins, suffix, tail = m.groups()
        width = _body_width(tail)
        pitch = _PITCH.search(tail or "")
        if suffix or width is None or pitch is None:  # a W suffix, -nEP or anything else after the pin count: not the plain package
            return None
        if family.upper() in ("SOIC", "SOP"):
            return f"SOIC-{pins}-p{float(pitch.group(1)):g}" if 3.8 <= width <= 4.1 else None
        standard = next((w for w in _STANDARD_WIDTHS if abs(width - w) <= 0.03), None)
        if standard is None:  # not a standard body width: never rounded onto one
            return None
        return f"{family.upper()}-{pins}-w{standard:g}-p{float(pitch.group(1)):g}"
    if m := _SOT23.match(rest):
        return f"SOT-23-{m.group(1) or '3'}"
    if m := _SOT.match(rest):
        return f"SOT-{m.group(1)}-{m.group(2) or '3'}"
    if _SOT363.match(rest):
        return "SOT-363"
    if m := _SOD.match(rest):
        return f"SOD-{m.group(1)}"
    if diode and (m := _SM.match(rest)):
        return m.group(1).upper() if m.group(1) else _DO214[m.group(2).upper()]
    return None


_SO_FAMILY = re.compile(r"^(SSOP|TSSOP|MSOP)-(\d+)-")


def _cross_family(a: str, b: str) -> bool:
    """SSOP, TSSOP or MSOP on both sides, different families, the same pin count."""
    ma, mb = _SO_FAMILY.match(a), _SO_FAMILY.match(b)
    return bool(ma and mb and ma.group(1) != mb.group(1) and ma.group(2) == mb.group(2))


def footprint_fit(expected_footprint: str | None, placed_footprint: str | None) -> dict[str, Any]:
    """Compare the package of the part (from its index footprint) with the placed footprint: match, mismatch or unknown, with the reason."""
    expected = package_token(expected_footprint)
    placed = package_token(placed_footprint)
    out: dict[str, Any] = {"part_package": expected, "placed_package": placed}
    if expected is None and placed is None:
        out.update(fit="unknown", reason="neither the part's package nor the placed footprint is a recognised package")
    elif expected is None:
        out.update(fit="unknown", reason="the part's package is not known offline (not in the local index, or not a recognised package)")
    elif placed is None:
        out.update(fit="unknown", reason=f"the placed footprint {placed_footprint!r} is not a recognised package; the part is {expected}")
    elif expected != placed and _cross_family(expected, placed):
        out.update(fit="unknown", reason=f"the part is {expected} and the placed footprint is {placed}: SSOP, TSSOP and MSOP of one pin count "
                                         "can share a land pattern or differ in pads, so the family is not decided")
    elif expected == placed:
        out.update(fit="match", reason=f"part {expected}, placed footprint {placed}")
    else:
        out.update(fit="mismatch", reason=f"the part is {expected} but the placed footprint {placed_footprint!r} is {placed}")
    return out


# Issue 460 item 16, matched case-insensitively: the LCSC alias group of field_check, plus Supplier Part, a generic field
# that may hold another supplier's number, so it is read but never renamed to LCSC and a value of another form is no warning.
LCSC_FIELDS = (*field_check.LCSC_ALIASES, "Supplier Part")
_GENERIC_FIELDS = ("supplier part",)


def _lcsc_state(props: dict[str, str], units: list[dict[str, str]] | None = None) -> tuple[str | None, str, list[str] | None]:
    """(number, status, fields): status is ok, conflict, missing, blank, placeholder or malformed.

    Every LCSC_FIELDS name is read in any case; a value counts only when it is C<digits>. ok names the fields that
    carry the number; fields of one part with different values are a conflict (issue 930; each field=value named, none
    picked; ``units``: the properties of every unit). With no number,
    the LCSC field itself (any case) decides blank, placeholder or malformed; missing names the fields read and ignored."""
    wanted = [n.lower() for n in LCSC_FIELDS]
    present = sorted((p for p in props if p.lower() in wanted), key=lambda p: (wanted.index(p.lower()), p))
    numbers = {p: props[p].strip() for p in present if LCSC_RE.match(props[p].strip())}
    for row in field_check.disagreements(units or [props]):
        if row["group"] == field_check.ORDER_NUMBER:
            return None, "conflict", [f"{p}={v}" for p, v in row["fields"].items()]
    if numbers:
        return next(iter(numbers.values())), "ok", list(numbers)
    own = next((p for p in present if p.lower() == "lcsc"), None)
    if own is None:
        return None, "missing", present or None
    value = props[own].strip()
    if value == "":
        return None, "blank", [own]
    if value == field_check.PLACEHOLDER:
        return None, "placeholder", [own]
    return value, "malformed", [own]


def _ignored_lcsc_values(props: dict[str, str]) -> list[str]:
    """field=value of every LCSC-specific field (not the generic Supplier Part) with a non-blank value not of the form C<digits>."""
    wanted = [n.lower() for n in LCSC_FIELDS]
    present = sorted((p for p in props if p.lower() in wanted), key=lambda p: (wanted.index(p.lower()), p))
    return [f"{p}={props[p].strip()}" for p in present
            if p.lower() not in _GENERIC_FIELDS and props[p].strip() and not LCSC_RE.match(props[p].strip())]


def _pcb_footprints(pcb_path: str, board: Any = None) -> tuple[dict[str, list[str]], dict[str, list[dict[str, str]]], dict[str, list[list[Any]]]]:
    """Footprint library ids, properties and pads of the board by reference, in file order (a reference used twice keeps both).
    ``board``: its raw tree when the caller has read it; it is only read."""
    from boardproof import raw_geometry, write_layer

    root = write_layer.load(pcb_path) if board is None else board
    ids: dict[str, list[str]] = {}
    pads: dict[str, list[list[Any]]] = {}
    for fp in raw_geometry.read_footprints(root):
        if fp.reference:
            ids.setdefault(fp.reference, []).append(fp.lib_id)
            pads.setdefault(fp.reference, []).append(list(fp.pads))
    props: dict[str, list[dict[str, str]]] = {}
    for node in root.find_children("footprint"):
        props.setdefault(raw_geometry.reference_of(node), []).append(field_check._props(node))
    return ids, props, pads


def _stock_for(numbers: list[str], max_lookups: int, registry: Any,
               names: dict[str, list[tuple[str, str]]] | None = None) -> dict[str, dict[str, Any]]:
    """One provider search per distinct LCSC number (the cap and a stop after repeated total failures are reported per number)."""
    out: dict[str, dict[str, Any]] = {}
    providers = registry.providers()
    failures = 0
    for index, number in enumerate(numbers):
        if not providers:
            out[number] = {"status": "unknown", "qty": None, "source": None, "reason": "no sourcing provider is registered"}
            continue
        if index >= max_lookups:
            out[number] = {"status": "not_queried", "qty": None, "source": None,
                           "reason": f"over max_stock_lookups ({max_lookups}); raise it or call again with fewer references"}
            continue
        if failures >= _STOP_AFTER_FAILURES:
            out[number] = {"status": "not_queried", "qty": None, "source": None,
                           "reason": f"stopped after {_STOP_AFTER_FAILURES} searches in a row where every provider failed"}
            continue
        try:
            results, errors = registry.search_all(number, limit=5)
        except Exception as exc:  # noqa: BLE001 -- report the gap, never raise out of a read-only check
            results, errors = [], [{"provider": "?", "error": str(exc)}]
        hits = [r for r in results if (r.lcsc_id or "").strip().upper() == number.upper()]
        if names is not None:  # the same answer names the part (issue 548)
            names[number] = [(r.mpn, r.provider) for r in hits]
        stocked = [r for r in hits if r.stock_qty is not None]
        if stocked:
            best = stocked[0]
            failures = 0
            out[number] = {"status": "known", "qty": int(best.stock_qty), "source": best.provider, "source_kind": best.source}
        elif errors and len(errors) >= len(providers):
            failures += 1
            out[number] = {"status": "unknown", "qty": None, "source": None, "provider_errors": errors,
                           "reason": "every provider failed; this says nothing about the stock"}
        else:
            failures = 0
            out[number] = {"status": "unknown", "qty": None, "source": None,
                           "reason": "no provider returned a stock figure for this number"
                                     + (" (some providers failed)" if errors else ""),
                           **({"provider_errors": errors} if errors else {})}
    return out


def _unresolved_line(line: dict[str, Any]) -> dict[str, Any]:
    """A multi-unit part whose units disagree on LCSC or Footprint: an error line with no part, stage, stock or fit guessed."""
    msg = (f"the units of this part carry different LCSC or Footprint values: {line['units_disagree']}; the netlist may read any of them, "
           "so no LCSC number or footprint is used for this line until every unit carries the same values")
    out: dict[str, Any] = {k: line[k] for k in ("reference", "uuid", "sheet", "lib_id", "value", "units")}
    out.update({
        "lcsc": "", "lcsc_status": "unresolved", "unread_lcsc_values": [], "stage": TIER_LABELS[None], "tier": None, "stage_source": None,
        "stock": {"status": "unknown", "qty": None, "source": None, "reason": "units disagree: no LCSC number is used"},
        "placed_footprint": "", "placed_footprint_source": "unresolved", "units_disagree": line["units_disagree"],
        "footprint_fit": {**footprint_fit(None, ""), "part_package_source": None},
        "findings": [{"severity": "error", "code": "units_disagree", "message": msg}], "severity": "error",
    })
    return out


def _line_gaps(line: dict[str, Any], include_stock: bool, index_reason: str | None) -> list[str]:
    """Why a line that exists does not count as checked."""
    status, why = line["lcsc_status"], []
    if line["reference"].endswith("?"):
        why.append("not annotated: which symbols are one part is not known, so the order fields were not compared")
    if status == "unresolved":
        why.append("the units disagree: no LCSC number or footprint is used")
    elif status == "conflict":
        why.append("the LCSC fields of the part disagree or hold a brace: no number is used")
    elif status != "ok" and line["unread_lcsc_values"]:
        why.append("an LCSC field holds a value that is not one C<digits> number: nothing was looked up")
    elif status == "ok" and index_reason:
        why.append(f"stage and package: {index_reason}")
    if include_stock and line["stock"]["status"] != "known":
        why.append(f"stock: {line['stock']['reason']}")
    return why


def _not_checked(asked: set[str] | None, lines: list[dict[str, Any]], skipped: dict[str, list[dict[str, Any]]], include_stock: bool,
                 index_reason: str | None) -> list[dict[str, str]]:
    """Issue 799: every part that was asked for and not checked, with the reason. It starts from what was asked (``asked``: the
    references, None for the whole project), not from the lines, so a part without a line is seen. Only a whole-project call
    leaves power, off-board and DNP symbols out on purpose."""
    checked = {line["reference"] for line in lines}
    gaps: dict[str, list[str]] = {}

    def add(reference: str, *reasons: str) -> None:
        if reasons:
            gaps.setdefault(reference, []).extend(r for r in reasons if r not in gaps.get(reference, []))

    for why, rows in skipped.items():
        for row in rows:
            if why == "no_lib_id":
                add(row["reference"], "the symbol has no library id")
            elif asked is not None and row["reference"] not in checked:
                add(row["reference"], f"named, but left out as a {why} symbol")
    for reference in sorted((asked or set()) - checked - {r["reference"] for rows in skipped.values() for r in rows}):
        add(reference, "no symbol with this reference in the project")
    for line in lines:
        add(line["reference"], *_line_gaps(line, include_stock, index_reason))
    return [{"reference": ref, "reason": "; ".join(why)} for ref, why in sorted(gaps.items())]


def _top(missed: list[dict[str, str]], general: list[str]) -> dict[str, Any]:
    """The top of the answer. ``general``: why it is incomplete beside single parts."""
    if not missed and not general:
        return {"status": "ok", "ok": True}
    counts: dict[str, int] = {}
    for row in missed:
        counts[row["reason"]] = counts.get(row["reason"], 0) + 1
    parts = [f"{len(missed)} part(s) not checked: " + "; ".join(f"{why} ({n})" for why, n in counts.items())] if missed else []
    return {"status": "incomplete", "ok": False, "parts_not_checked": missed, "reason": "; ".join(parts + general)}


def check_bom(
    sch_path: str, references: Any = None, root_sch: str | None = None, pcb_path: str | None = None,
    include_stock: bool = False, max_stock_lookups: int = DEFAULT_MAX_STOCK_LOOKUPS,
    *, index: Any = None, registry: Any = None, board_root: Any = None,
) -> dict[str, Any]:
    """Read-only: one line per placed part of the project (or of ``references``) checked against LCSC data. ``board_root``: the raw
    tree of ``pcb_path`` when the caller has read it."""
    try:
        wanted = field_check._names(references, "references")
        if not isinstance(include_stock, bool):
            raise SheetAuthoringError("invalid_spec", "include_stock must be true or false")
        if isinstance(max_stock_lookups, bool) or not isinstance(max_stock_lookups, int) or not 0 <= max_stock_lookups <= HARD_MAX_STOCK_LOOKUPS:
            raise SheetAuthoringError("invalid_spec", f"max_stock_lookups must be an integer from 0 to {HARD_MAX_STOCK_LOOKUPS}")
        board: dict[str, list[str]] | None = None
        board_props: dict[str, list[dict[str, str]]] = {}
        board_pads: dict[str, list[list[Any]]] = {}
        if pcb_path is not None:
            try:
                board, board_props, board_pads = _pcb_footprints(pcb_path, board_root)
            except Exception as exc:  # noqa: BLE001 -- an unreadable board is a refusal, not a silent fall back to the schematic
                raise SheetAuthoringError("pcb_unreadable", f"could not read the footprints of {pcb_path}: {exc}") from exc
        root_file, project = field_check._resolve_project(sch_path, root_sch)
        tree = project.tree

        want = set(wanted or ())
        found: set[str] = set()
        skipped: dict[str, list[dict[str, Any]]] = {reason: [] for reason in field_check._SKIP_ORDER}
        by_ref: dict[str, dict[str, Any]] = {}
        placed = 0
        for rel, rows in field_check._walk(tree):
            for sym in rows:
                placed += 1
                if not sym.lib_id:
                    for ref in sym.refs:
                        if wanted is None or ref in want:
                            found.add(ref)
                            skipped["no_lib_id"].append({"reference": ref, "uuid": sym.uuid, "unit": sym.unit, "lib_id": "", "sheet": rel})
                    continue
                why = field_check._skip_reason(sym.parsed, sym.node, [*sym.refs, sym.own])
                props = field_check._props(sym.node)
                for ref in sym.refs:  # a sheet file used more than once: one line per instance reference
                    if wanted is not None and ref not in want:
                        continue
                    found.add(ref)
                    head = {"reference": ref, "uuid": sym.uuid, "unit": sym.unit, "lib_id": sym.lib_id, "sheet": rel}
                    if why is not None:
                        skipped[why].append(head)
                        continue
                    row = {**head, "value": props.get("Value", ""), "props": props}
                    fields = {"unit": sym.unit, "uuid": sym.uuid, "LCSC": _lcsc_state(props)[0], "Footprint": props.get("Footprint")}
                    row["in_bom"] = not any(sheet_tree._atom(n, 0) == "no" for n in sym.node.find_children("in_bom"))
                    if ref in by_ref:  # another unit of a multi-unit part: one line, the units' fields compared
                        first = by_ref[ref]
                        first["units"].append(sym.unit)
                        first["unit_fields"].append(fields)
                        first["unit_props"].append(props)
                    else:
                        row["units"] = [sym.unit]
                        row["unit_fields"] = [fields]
                        row["unit_props"] = [props]
                        by_ref[ref] = row

        for line in by_ref.values():  # an empty field counts as different from a filled one
            if len({tuple(f[n] or "" for n in ("LCSC", "Footprint")) for f in line["unit_fields"]}) > 1:
                line["units_disagree"] = line["unit_fields"]

        lines = [by_ref[k] for k in sorted(by_ref, key=lambda r: (by_ref[r]["sheet"], r))]
        numbers = sorted({n for line in lines if "units_disagree" not in line and (n := _lcsc_state(line["props"])[0]) and LCSC_RE.match(n)})
        tiers = jlc.classify_parts(numbers, index=index) if numbers else {"status": "ok", "results": []}
        index_unavailable = tiers.get("status") == "unavailable"
        entry_by_number: dict[str, dict] = {}
        for r in tiers.get("results", []):
            if r.get("matched"):
                entry_by_number[r["identifier"].upper()] = r
        stock: dict[str, dict[str, Any]] = {}
        live_names: dict[str, list[tuple[str, str]]] = {}
        loaded = index if index is not None else jlc.load_index()
        known = _index_names(loaded)
        if include_stock and numbers:
            from boardproof.sourcing import PROVIDER_REGISTRY

            stock = _stock_for(numbers, max_stock_lookups, registry if registry is not None else PROVIDER_REGISTRY, live_names)
        needed: dict[str, int] = {}
        for line in lines:
            n = _lcsc_state(line["props"])[0] if "units_disagree" not in line else ""
            if n:
                needed[n] = needed.get(n, 0) + 1

        out_lines: list[dict[str, Any]] = []
        values: dict[str, list[str]] = {}  # reference -> the Value of every checked symbol that carries it
        for line in lines:
            props = line.pop("props")
            unit_props = line.pop("unit_props", [props])
            values[line["reference"]] = sorted({p.get("Value", "") for p in unit_props})
            if "units_disagree" in line:  # fail closed: the netlist may read another unit, so no unit's value is used
                unresolved = _unresolved_line(line)
                unresolved["name_check"] = {"status": "unknown", "reason": "units disagree: no LCSC number is used"}
                if board is not None:
                    unresolved["findings"] += _board_alias_findings(board_props.get(line["reference"], []), known, None)
                out_lines.append(unresolved)
                continue
            # issue 930: which unannotated symbols are one part is not known, so nothing is compared across them (_line_gaps)
            unannotated = line["reference"].endswith("?")
            number, state, fields_read = _lcsc_state(props, [props] if unannotated else unit_props)
            findings: list[dict[str, str]] = []
            sch_fp = props.get("Footprint", "")
            copies = board.get(line["reference"]) if board is not None else None
            ambiguous = bool(copies) and len(set(copies)) > 1
            pcb_fp = copies[0] if copies and not ambiguous else None
            if copies and len(copies) > 1:
                findings.append({"severity": "warning", "code": "duplicate_board_reference",
                                 "message": f"the board has {len(copies)} footprints with this reference ({sorted(set(copies))})"
                                            + ("; they differ, so the fit is not decided" if ambiguous else "")})
            placed_fp = "" if ambiguous else pcb_fp if pcb_fp is not None else sch_fp.strip()
            out: dict[str, Any] = {k: line[k] for k in ("reference", "uuid", "sheet", "lib_id", "value", "units")}
            out["lcsc"] = number
            out["lcsc_status"] = state
            out["lcsc_fields"] = fields_read if state == "ok" else None
            out["unread_lcsc_values"] = [] if state == "ok" else list(dict.fromkeys(
                v for p in unit_props for v in _ignored_lcsc_values(p) if v.partition("=")[2] != field_check.PLACEHOLDER))
            # beside one C<digits> order number the part is ordered by that, and two spellings of a maker number are common
            # a part kept out of the BOM is not refused for a variable
            held = "error" if line.get("in_bom", True) else "warning"
            findings += [{"severity": held if row.get("variable_not_resolved") else "warning" if state == "ok" else "error",
                          "code": "mpn_variable" if row.get("variable_not_resolved") else "mpn_conflict",
                          "message": "the manufacturer part number fields "
                          + ("hold a brace" if row.get("variable_not_resolved") else "name different parts")
                          + f": {[f'{n}={v}' for n, v in row['fields'].items()]}"
                          + (f"; {field_check.VARIABLE_NOTE}" if row.get("variable_not_resolved") else "")}
                         for row in field_check.disagreements([] if unannotated else unit_props) if row["group"] == field_check.MAKER_NUMBER]
            if state == "conflict":
                variable = any("{" in f for f in fields_read or [])
                findings.append({"severity": "error" if line.get("in_bom", True) or not variable else "warning", "code": "lcsc_conflict",
                                 "message": f"a brace in the order number fields: {fields_read}; no number is used; {field_check.VARIABLE_NOTE}"
                                 if variable else f"two different LCSC numbers or values: {fields_read}; none is used until the fields agree"})
            elif state != "ok":
                msg = {"missing": "the symbol has no LCSC number", "blank": "the LCSC property is blank",
                       "placeholder": "the LCSC property is the placeholder ~",
                       "malformed": f"the LCSC property {number!r} is not of the form C<digits>"}[state]
                if state == "missing" and fields_read:
                    msg += f" (read and ignored, not of the form C<digits>: {fields_read})"
                findings.append({"severity": "warning", "code": f"lcsc_{state}", "message": msg})
            entry = entry_by_number.get(number.upper()) if number and state == "ok" else None
            tier = entry["jlcpcb_class"] if entry else None
            out["stage"] = TIER_LABELS[tier]
            out["tier"] = tier
            out["stage_source"] = "local_index" if entry else None
            if state == "ok" and entry is None:
                out["stage_reason"] = (tiers.get("reason") if index_unavailable else
                                       "not in the local JLCPCB index (Basic and Preferred parts plus a few Extended): the stage is unknown, not Extended")
                findings.append({"severity": "info", "code": "stage_unknown", "message": out["stage_reason"]})
            if number and state == "ok":
                s = stock.get(number) or {
                    "status": "not_queried" if not include_stock else "unknown", "qty": None, "source": None,
                    "reason": "include_stock is false: no network call was made" if not include_stock else "not looked up"}
                out["stock"] = s
                if s["status"] == "known" and s["qty"] == 0:
                    findings.append({"severity": "warning", "code": "out_of_stock", "message": f"{number} has stock 0 at {s['source']}"})
                elif s["status"] == "known" and s["qty"] < needed.get(number, 1):
                    findings.append({"severity": "warning", "code": "stock_below_one_board",
                                     "message": f"{number} has stock {s['qty']} at {s['source']}, {needed[number]} are placed on one board"})
            else:
                out["stock"] = {"status": "unknown", "qty": None, "source": None, "reason": "no usable LCSC number on this line"}
            out["placed_footprint"] = placed_fp
            out["placed_footprint_source"] = "pcb" if board is not None and copies else "schematic"
            if board is not None and not copies:
                findings.append({"severity": "warning", "code": "not_on_board", "message": "no footprint with this reference on the board; the schematic Footprint property was used"})
            if board is not None and pcb_fp is not None and sch_fp.strip() and pcb_fp.split(":", 1)[-1] != sch_fp.strip().split(":", 1)[-1]:
                findings.append({"severity": "warning", "code": "schematic_pcb_footprint_differs",
                                 "message": f"the schematic Footprint is {sch_fp.strip()!r} but the board has {pcb_fp!r}; the board's is checked"})
            usable = number if state == "ok" else None
            catalogue = (_catalogue_name(usable, entry, live_names.get(usable, []), include_stock, stock.get(usable, {}))
                         if usable else (None, None, ""))
            out["name_check"], name_findings = _name_check(unit_props, usable, catalogue, known)
            findings += name_findings
            if usable:
                findings += _datasheet_findings(unit_props, usable)
            if board is not None:
                findings += _board_alias_findings(board_props.get(line["reference"], []), known, usable)
            if not placed_fp and not ambiguous:
                findings.append({"severity": "warning", "code": "footprint_missing", "message": "no footprint is assigned"})
            fit = footprint_fit(entry.get("footprint") if entry else None, placed_fp)
            if not entry:
                fit["part_package_source"] = None
            else:
                fit["part_package_source"] = "local_index"
                fit["index_footprint"] = entry.get("footprint")
            out["footprint_fit"] = fit
            if fit["fit"] == "mismatch":
                findings.append({"severity": "error", "code": "package_footprint_mismatch", "message": fit["reason"]})
            out["findings"] = findings
            out["severity"] = "error" if any(f["severity"] == "error" for f in findings) else \
                "warning" if any(f["severity"] == "warning" for f in findings) else "info" if findings else "ok"
            out_lines.append(out)

        # Issue 475: one LCSC number on two different footprints is a stale number after a part swap or a wrong package;
        # issue 706: the same package under two names is only a warning.
        # issue 717: one number on two values is an error whatever the footprints are.
        by_value: dict[str, set[tuple[str, str]]] = {}
        for ln in out_lines:
            if ln["lcsc_status"] == "ok":
                by_value.setdefault(ln["lcsc"].upper(), set()).update((ln["reference"], value) for value in values[ln["reference"]])
        value_findings, one_value = _value_findings(by_value)
        by_number: dict[str, list[tuple[str, list[Any] | None, str]]] = {}
        for ln in out_lines:
            if ln["lcsc_status"] == "ok" and ln["placed_footprint"]:
                on_board = board_pads.get(ln["reference"], []) if ln["placed_footprint_source"] == "pcb" else [None]
                by_number.setdefault(ln["lcsc"].upper(), []).extend(
                    (ln["placed_footprint"].split(":", 1)[-1], pads, value) for pads in on_board for value in values[ln["reference"]])
        for ln in out_lines:
            if ln["lcsc_status"] != "ok":
                continue
            number = ln["lcsc"].upper()
            placed_on = by_number.get(number)
            new = [_two_names_finding(ln["lcsc"], placed_on, number in one_value)] if placed_on else []
            new += [{k: f[k] for k in ("severity", "code", "message")} for f in value_findings
                    if f["lcsc"] == number and any(part["reference"] == ln["reference"] for part in f["parts"])]
            for finding in new:
                if finding is None:
                    continue
                ln["findings"].append(finding)
                if finding["severity"] == "error" or ln["severity"] != "error":
                    ln["severity"] = finding["severity"]

        for rows in skipped.values():
            rows.sort(key=lambda s: (s["sheet"], s["reference"], s["unit"], s["uuid"]))
        errors = [ln["reference"] for ln in out_lines if ln["severity"] == "error"]
        def count(sev: str) -> int:
            return sum(1 for ln in out_lines for f in ln["findings"] if f["severity"] == sev)
        info = jlc.index_info(loaded) if loaded is not None else None
        index_reason = None if loaded is not None else jlc._index_or_reason(None)[1]
        missed = _not_checked(want if wanted is not None else None, out_lines, skipped, include_stock, index_reason)
        general = [f"the sheet tree was not read in full: {why}" for why in tree.problems]
        if index_reason and not any(index_reason in row["reason"] for row in missed):
            general.append(index_reason)
        if project.not_read:
            general.append(project.unread_reason)
        if not out_lines:
            general.append("no part was checked")
        return {
            **_top(missed, general),
            # beside ok, which does not mean that every part has an order number
            "lines_without_lcsc_number": sum(1 for ln in out_lines if ln["lcsc_status"] != "ok"), "written": False, "root": tree.rel(root_file),
            "selected_by": "references" if wanted is not None else "all",
            "placed_symbols": placed, "lines": out_lines, "line_count": len(out_lines),
            "has_errors": bool(errors), "error_count": count("error"), "error_references": errors,
            "warning_count": count("warning"),
            "value_findings": [{k: f[k] for k in ("code", "lcsc", "parts", "message")} for f in value_findings],
            "stage_summary": {label: sum(1 for ln in out_lines if ln["stage"] == label) for label in TIER_LABELS.values()},
            "fit_summary": {k: sum(1 for ln in out_lines if ln["footprint_fit"]["fit"] == k) for k in ("match", "mismatch", "unknown")},
            "not_found": sorted(want - found), "all_found": want <= found and not project.not_read,
            "skipped": skipped, "skipped_counts": {reason: len(rows) for reason, rows in skipped.items()},
            "data": {
                "stage_and_package": "local index only, no network" + ("" if info else " (the index could not be loaded: every stage is unknown)"),
                "index": info,
                "stock": ("looked up through the registered sourcing providers (network), at most max_stock_lookups distinct LCSC numbers"
                          if include_stock else "not queried: include_stock is false, so no network call was made and every stock is unknown"),
                "without_network": "stage and package fit still work; stock is unknown; nothing is cached on disk, so a failed provider is not answered from an older result",
                "placed_footprint": "the board's footprint of the reference" if board is not None else "the Footprint property of the schematic symbol (pass pcb_path to check the board's footprint)",
                "package_rules": PACKAGE_RULES_NOTE,
                "name_rules": NAME_RULES_NOTE,
                "value_rules": VALUE_RULES_NOTE,
            },
            "note": "This reports. A line with no error is not a statement that the part is right or that the BOM can be built; unknown means no data, not a pass.",
            **{k: v for k, v in tree.report().items() if k != "sheets"},
            **project.keys(),
        }
    except SheetAuthoringError as exc:
        return sheet_authoring.refusal(exc)

