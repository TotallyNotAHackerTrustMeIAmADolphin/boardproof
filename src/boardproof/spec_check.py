"""The one check of an object a tool takes: unknown keys, missing keys and values of the wrong type (issue 638).

A tool whose parameter is an object, or a list of objects, used to read the keys it knew and drop the others
without a word: ``add_traces`` given ``width`` instead of ``width_mm`` wrote 0.25 mm tracks and answered
``complete``. Two ways to use this module, both before anything is written:

* a tool without a check of its own describes the object as a *shape* (``{key: need(kind) | may(kind)}``) and calls
  ``problem`` or ``problems``; the answer names every fault at once, or is None;
* a tool that already refuses a bad object in its own words adds ``unknown`` (or ``hint``, where its sentence
  already lists the known keys) to that sentence, so that every refusal names the key and a close match.

A *kind* is a function ``value -> None | what it must be``. A number never comes from a text or a boolean:
``"0.4"`` for a width is refused, not converted, and the reason says that the number came as text.
``tests/test_object_keys.py`` calls every registered tool that takes an object with one unknown key and turns red on
one that does not refuse it by name.
"""

from __future__ import annotations

import difflib
import math
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

Kind = Callable[[Any], "str | None"]
_MAX_LISTED = 10  # problems named in one reason; the rest are counted


@dataclass(frozen=True)
class Field:
    kind: Kind
    required: bool
    null: bool = False  # null means "not given" (only where the tool reads it so)


def need(kind: Kind) -> Field:
    return Field(kind, True)


def may(kind: Kind, *, null: bool = False) -> Field:
    return Field(kind, False, null)


Shape = Mapping[str, Field]
# What a shape cannot say (a key that depends on another, a name the board must have): object -> the end of a sentence
# that starts with where the object is, one per fault. It also sees objects with other faults, so it checks types itself.
Extra = Callable[[Mapping], "list[str]"]


# ------------------------------------------------------------------- kinds


def _is_number(value: Any) -> bool:
    try:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    except OverflowError:  # an int no float can hold
        return False


def number(value: Any) -> str | None:
    return None if _is_number(value) else "a finite number"


def positive(value: Any) -> str | None:
    return None if _is_number(value) and value > 0 else "a finite number above 0"


def whole(value: Any) -> str | None:
    """A count: an int from 0, or a float without a fraction (JSON has one number type)."""
    return None if _is_number(value) and value >= 0 and value == int(value) else "a whole number from 0"


def text(value: Any) -> str | None:
    return None if isinstance(value, str) and value else "a non-empty text"


def string(value: Any) -> str | None:
    """A text that may be empty, for example the net "" of a track on no net."""
    return None if isinstance(value, str) else "a text"


def flag(value: Any) -> str | None:
    return None if isinstance(value, bool) else "true or false"


def point(value: Any) -> str | None:
    return None if isinstance(value, (list, tuple)) and len(value) == 2 and all(map(_is_number, value)) else "[x, y], two finite numbers in mm"


def texts(value: Any) -> str | None:
    return None if isinstance(value, (list, tuple)) and value and all(isinstance(v, str) and v for v in value) else "a non-empty list of texts"


def right_angle(value: Any) -> str | None:
    return None if type(value) is int and value in (0, 90, 180, 270) else "the integer 0, 90, 180 or 270"


_NUMERIC = (number, positive, whole, point, right_angle)


def sent_as_text(*values: Any) -> str:
    """The note for a refused number that a client sent as text (``"0.4"``), or ""."""
    for value in values:
        if isinstance(value, str):
            try:
                if math.isfinite(float(value)):
                    return " (a number sent as text; send it without quotes)"
            except ValueError:
                pass
    return ""


def anything(value: Any) -> None:
    """For a value the tool checks itself, in its own words."""
    return None


def one_of(*options: str) -> Kind:
    return lambda value: None if isinstance(value, str) and value in options else "one of " + ", ".join(map(repr, options))


# ------------------------------------------------------------------- the check


def close_match(name: Any, known: Iterable[str]) -> str | None:
    """The known name a misspelt one most likely means, or None."""
    given, names = str(name).lower(), sorted(map(str, known))
    lower: dict[str, str] = {}
    for candidate in names:
        lower.setdefault(candidate.lower(), candidate)
    if hits := difflib.get_close_matches(given, list(lower), n=1, cutoff=0.6):
        return lower[hits[0]]
    starts = [n for n in names if len(given) > 1 and (n.lower().startswith(given) or given.startswith(n.lower() + "_"))]
    return starts[0] if len(starts) == 1 else None


def did_you_mean(name: Any, known: Iterable[str]) -> str:
    match = close_match(name, known)
    return f" (did you mean {match!r}?)" if match is not None else ""


def _named(given: Any, known: Iterable[str], noun: str = "key", inside: Mapping[str, str] | None = None) -> str:
    known, inside = set(known), inside or {}
    extra = sorted(str(k) for k in set(given) - known) if isinstance(given, (Mapping, set, frozenset)) else []
    if not extra:
        return ""
    return f"unknown {noun}{'s' if len(extra) > 1 else ''} " + ", ".join(
        f"{k!r}" + (f" (it belongs inside {inside[k]!r})" if k in inside else did_you_mean(k, known)) for k in extra)


def unknown(given: Any, known: Iterable[str]) -> str:
    """``unknown key 'width' (did you mean 'width_mm'?); the keys are [...]``; "" when every key is known."""
    known = set(known)
    named = _named(given, known)
    return f"{named}; the keys are {sorted(known)}" if named else ""


def unknown_arguments(given: Any, known: Iterable[str], inside: Mapping[str, str]) -> str:
    """The same for the arguments of a call (issue 645). ``inside``: a key of an object argument -> that argument, for
    a key that was sent beside the object it belongs in."""
    known = set(known)
    named = _named(given, known, "argument", inside)
    if not named:
        return ""
    return f"{named}; the arguments are {sorted(known)}" if known else f"{named}; the tool takes no arguments"


def hint(given: Any, known: Iterable[str]) -> str:
    """The same without the list, with a leading "; ": for a sentence that lists the known keys itself."""
    named = _named(given, known)
    return f"; {named}" if named else ""


def problem(value: Any, shape: Shape, where: str, extra: Extra | None = None) -> str | None:
    """Everything wrong with one object, or None: unknown keys, missing keys, values of the wrong type."""
    if not isinstance(value, Mapping):
        return f"{where} must be an object with keys from {sorted(shape)}, got {value!r}"
    found = [f"{where} has {bad}"] if (bad := unknown(value, shape)) else []
    if missing := [k for k, f in shape.items() if f.required and k not in value]:
        found.append(f"{where} lacks the required key{'s' if len(missing) > 1 else ''} {', '.join(map(repr, missing))}")
    for key, field in shape.items():
        if key not in value or (value[key] is None and field.null):
            continue
        if (wanted := field.kind(value[key])) is not None:
            given = value[key] if isinstance(value[key], (list, tuple)) else [value[key]]
            note = sent_as_text(*given) if field.kind in _NUMERIC else ""
            found.append(f"{where}.{key} must be {wanted}, got {value[key]!r}{note}")
    found += [f"{where}{rest}" for rest in (extra(value) if extra else ())]
    return "; ".join(found) or None


def problems(values: Any, shape: Shape, where: str, *, empty: bool = False, extra: Extra | None = None) -> str | None:
    """``problem`` over a list of objects: one reason that names every bad one (the first ones, with the count)."""
    if not isinstance(values, (list, tuple)) or not (values or empty):
        return f"{where} must be a {'' if empty else 'non-empty '}list of objects with keys from {sorted(shape)}"
    found = [p for i, v in enumerate(values) if (p := problem(v, shape, f"{where}[{i}]", extra)) is not None]
    if not found:
        return None
    more = f"; and {len(found) - _MAX_LISTED} more" if len(found) > _MAX_LISTED else ""
    return "; ".join(found[:_MAX_LISTED]) + more
