"""Do two schematic Value texts state the same component value? (issue 717)

Three answers: ``equal`` and ``different`` only where the texts prove it, else ``unproven``. The quantities are read by
``sourcing.parts_index.parse_quantity`` (``m`` milli, ``M`` mega). Added here: 4k7 and R47, a value with ratings beside it
(``100nF 16V X7R``), the unit a bare ``100n`` leaves out, and the texts that can mean two values.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from functools import lru_cache
from itertools import combinations
from typing import NamedTuple

from boardproof.sourcing.parts_index import parse_quantity

EQUAL, DIFFERENT, UNPROVEN = "equal", "different", "unproven"

_OHM = chr(0x3A9)
_KIND = re.compile(r"([RCL])[0-9]")  # the reference states the kind of part, and so the unit a bare value leaves out
_KIND_UNIT = {"R": _OHM, "C": "F", "L": "H"}
_CHIP_CODES = frozenset(("01005 0201 0402 0603 0805 1008 1206 1210 1806 1808 1812 2010 2220 2512 "
                         "1005 1608 2012 2520 3216 3225 4516 4520 4532 5025 5750 6332").split())  # imperial, metric
_KNOWN_REMARK = re.compile(r"X[5-8][RSTL]|Y5V|Z5U|C0G|COG|NP0|NPO|[0-9]+/[0-9]+W")
_KNOWN_RATING = re.compile("\u00b1?[0-9.]+[^0-9.]*")
_SPACED_UNIT = re.compile(
    r"(?<=[0-9])\s+(?=(?:[pnu\u00b5\u03bcmkKMG]?(?:F|H|Hz|V|A|W|[Oo]hms?|\u03a9|\u2126)|[pnu\u00b5\u03bcmkKM]|%)(?:$|[\s,;/()_]))")
_SEPARATOR = re.compile(r"[\s;()_]+|(?<![0-9]),|,(?![0-9])|(?<![0-9])/|/(?![0-9])|(?=\u00b1)")  # 4,7k and 1/4W stay whole

# The closed list of written forms, each for the whole word: (regex, unit), with the groups n (number), p (prefix) and d (the
# decimals behind the prefix). Whatever is not listed is not read. A word on the wrong kind of part is left out on purpose:
# F and H are also the tolerance letters for 1 % and 3 % (10mF on a resistor, 100nH on a capacitor), and 4R7 on an inductor is
# a marking in microhenry. One digit stands on each side of the prefix (4k7, 4u7), because behind more
# digits a rating may stand: 100u16 is 16 V, 10k5 is 5 %.
_N = r"(?P<n>(?:0|[1-9][0-9]*)(?:\.[0-9]+)?|\.[0-9]+)"
_SMALL = "[pnu\u00b5\u03bcm]"
_OHMS = "(?:\u03a9|\u2126|[Oo]hms?|(?<!M)OHMS?)"  # 10MOHM: in capitals the M can be milli
_KILO_OHM = "(?![1-9][0-9][1-6][KM])"  # not 103K: 103 kilohm, or the code for 10 kilohm with the tolerance letter K (or M)
_POINT_SMALL = rf"(?:(?P<n>0)(?P<p>{_SMALL})(?P<d>[0-9]{{1,3}})|(?P<n2>[1-9])(?P<p2>{_SMALL})(?P<d2>[0-9]))"  # 0u22, 4u7


def _own(unit: str) -> list[tuple[str, str]]:
    """Farads on C<n>, henries on L<n>."""
    return [(rf"{_N}(?P<p>{_SMALL}){unit}?", unit), (rf"(?![0-9]{{3,4}}[FH]){_N}{unit}", unit),  # 101F is the code for 100 pF 1 %
            (rf"{_N}(?P<p>[NUP]){unit}", unit), (rf"{_POINT_SMALL}{unit}?", unit)]


# with the unit written out and a prefix no resistor has
_FOREIGN = [form for unit in "FH" for form in (
    (rf"{_N}(?P<p>[pnu\u00b5\u03bcNUP]){unit}", unit), (rf"(?P<n>[0-9])(?P<p>[pnu\u00b5\u03bc])(?P<d>[0-9]){unit}", unit))]
_OHM_STATED = [(rf"{_N}(?P<p>[mkKMG]?){_OHMS}", _OHM), (rf"{_N}R", _OHM)]
_FORMS = {kind: [(re.compile(form), unit) for form, unit in forms] for kind, forms in {
    _OHM: [*_OHM_STATED, (rf"{_KILO_OHM}{_N}(?P<p>[mkKMG])", _OHM), (rf"(?P<n>[0-9])(?P<p>[mkKMG])(?P<d>[0-9]){_OHMS}?", _OHM),
           (r"(?P<n>[0-9])R(?P<d>[0-9])", _OHM), (r"(?P<n>0?)R(?P<d>[0-9]{1,3})", _OHM), *_FOREIGN],
    "F": _own("F"),
    "H": _own("H"),
    "": [*_OHM_STATED, *_FOREIGN, (rf"{_N}(?P<p>[kM]?)Hz", "Hz")],
}.items()}


class _Value(NamedTuple):
    readings: frozenset[tuple[float, str]]  # every (number, unit) the text can mean
    beside: Counter  # the ratings and other words beside the value
    clear: bool  # every word beside the value is known to be a rating, a dielectric or a size


def _kind_unit(reference: str) -> str:
    found = _KIND.match(reference)
    return _KIND_UNIT[found[1]] if found else ""


def _bare_ohms(word: str) -> frozenset[tuple[float, str]] | None:
    """A number without a unit on a resistor: ohms; 3 or 4 digits can also be the marking code (last digit = zeros, 8 and 9 = 0.01 and 0.1)."""
    if not re.fullmatch(_N, word) or word in _CHIP_CODES:
        return None
    numbers = {float(word)}
    if re.fullmatch(r"[0-9]{3,4}", word):
        head, zeros = int(word[:-1]), int(word[-1])
        numbers.add(float(head * 10**zeros) if zeros < 8 else round(head * 10.0 ** (zeros - 10), 2))
    return frozenset((n, _OHM) for n in numbers)


def _read_word(word: str, kind: str) -> frozenset[tuple[float, str]] | None:
    """Every value one word can mean, or None when it has none of the listed forms."""
    if kind == _OHM and (bare := _bare_ohms(word)):
        return bare
    for form, unit in _FORMS[kind]:
        if found := form.fullmatch(word):
            part = found.groupdict()
            number, prefix, decimals = (part.get(k) or part.get(k + "2") or "" for k in "npd")
            prefix = prefix.lower() if prefix in ("N", "U", "P") else prefix  # 100NF: no part has petafarads
            quantity = parse_quantity(f"{number or 0}{'.' + decimals if decimals else ''}{prefix}{unit}")
            return frozenset({quantity}) if quantity else None
    return None


@lru_cache(maxsize=4096)
def _read(text: str, kind: str) -> _Value | None:
    """The value a text states, or None when it does not state exactly one."""
    if "{" in text:  # a text variable can differ per part
        return None
    words = [w for w in _SEPARATOR.split(_SPACED_UNIT.sub("", text.strip())) if w]
    read = [_read_word(w, kind) for w in words]
    values = [i for i, r in enumerate(read) if r]
    if len(values) != 1:
        return None
    beside: Counter = Counter()
    clear = True
    for i, word in enumerate(words):
        if i == values[0]:
            continue
        quantity = parse_quantity(word) if _KNOWN_RATING.fullmatch(word) else None  # not +10%, which is another tolerance than 10%
        if quantity is not None and quantity[1] in ("V", "A", "W", "%", _OHM, "Hz"):
            beside[quantity] += 1
        else:
            beside[word] += 1
            clear = clear and (word in _CHIP_CODES or _KNOWN_REMARK.fullmatch(word) is not None)
    if not clear and re.fullmatch(_N, words[values[0]]):  # RES 1 and RES 2 are names, not 1 and 2 ohm
        return None
    return _Value(read[values[0]], beside, clear)


def quantity(reference: str, text: str) -> float | None:
    """The one number a Value text states, in the base unit, or None when it does not state exactly one."""
    value = _read(text.strip(), _kind_unit(reference))
    return next(iter(value.readings))[0] if value is not None and len(value.readings) == 1 else None


def compare(a: tuple[str, str], b: tuple[str, str]) -> str:
    """``equal``, ``different`` or ``unproven`` for two (reference, Value text) pairs."""
    kinds = [_kind_unit(ref) for ref, _ in (a, b)]
    texts = [text.strip() for _, text in (a, b)]
    x, y = (_read(text, kind) for text, kind in zip(texts, kinds, strict=True))
    if x is not None and y is not None:
        units = {unit for v in (x, y) for _, unit in v.readings}
        # 3A and 250V, or 600 ohm and 1uH, can be two properties of one part, unless the references state two kinds of part
        comparable = len(units) == 1 or all(kinds)
        if comparable and not x.readings & y.readings and (x.beside == y.beside or (x.clear and y.clear)):
            return DIFFERENT
        if x.readings == y.readings and x.beside == y.beside and x.clear:  # two readings are the same two only for the same digits
            return EQUAL
    if kinds[0] == kinds[1] and texts[0] == texts[1] and re.search(r"[0-9]", texts[0]) and "{" not in texts[0]:
        return EQUAL  # on two kinds of part one text is not one value
    return UNPROVEN


def unlike(parts: Iterable[tuple[str, str]]) -> dict[str, list[tuple[str, str]]]:
    """The (reference, Value text) pairs that are different from another one, and those not proven equal to another one, sorted.

    Every pair of parts is compared; parts that cannot compare otherwise (same text, same kind) are compared once."""
    alike: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for part in sorted(set(parts)):
        alike.setdefault((part[1].strip(), _kind_unit(part[0])), []).append(part)
    found: dict[str, set[tuple[str, str]]] = {DIFFERENT: set(), UNPROVEN: set()}
    groups = list(alike.values())
    pairs = [(g, g) for g in groups if len(g) > 1] + list(combinations(groups, 2))
    for one, other in pairs:
        verdict = compare(one[0], other[0])
        if verdict != EQUAL:
            found[verdict].update(one, other)
    return {verdict: sorted(rows) for verdict, rows in found.items()}


def named(parts: Iterable[tuple[str, str]]) -> str:
    """``'100nF' on C1, C2; '10uF' on C3`` in an order that does not depend on the order of the parts."""
    by_text: dict[str, list[str]] = {}
    for ref, text in sorted(set(parts)):
        by_text.setdefault(text, []).append(ref)
    return "; ".join(f"{text!r} on {', '.join(refs)}" for text, refs in sorted(by_text.items()))
